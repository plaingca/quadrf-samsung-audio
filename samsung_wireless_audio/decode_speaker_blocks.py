#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Offline descrambler, BCH/CRC gate and coarse PCM preview for saved speaker bursts.

Consumes aligned differential-state NPZ exports, never hardware. The equivalent
payload whitening and block integrity are verified; audio LSB packing, absolute
sample rate and speaker assignments remain unresolved. Private outputs belong
outside the repository. See docs/protocol.md.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
from itertools import combinations
import json
from pathlib import Path
import wave

import numpy as np

BCH = 0x1CC2B989A1  # degree 36; shortened BCH(456, 420), t=4
CRC = 0x15D6DCB  # degree 24, includes leading coefficient
PRIMITIVE = 0x211  # GF(2^9): x^9 + x^4 + 1
LAGS = (2, 11, 12, 15, 18, 32)
SEEDS = (0xDEE9771A, 0xDC02193B)  # first 32 OUTPUT bits, MSB first
BODY_MAP = np.array([3, 2, 0, 1], dtype=np.uint8)
HEADER_MAP = np.array([0, 1, 3, 2], dtype=np.uint8)
ROW_ORDER = (0, 2, 1, 3)


def remainder(word, polynomial):
    if word < 0 or polynomial < 2:
        raise ValueError('Nonnegative word and positive-degree polynomial required')
    degree = polynomial.bit_length() - 1
    while word.bit_length() > degree:
        word ^= polynomial << (word.bit_length() - degree - 1)
    return word


def systematic(message, polynomial):
    shifted = message << (polynomial.bit_length() - 1)
    return shifted | remainder(shifted, polynomial)


def whitening(count):
    """One dibit mask per symbol, reset at the first payload state (index 91)."""
    if count < 0:
        raise ValueError('Negative symbol count')
    lanes = []
    for seed in SEEDS:
        bits = [(seed >> i) & 1 for i in range(31, -1, -1)]
        while len(bits) < count:
            bits.append(sum(bits[-lag] for lag in LAGS) & 1)
        lanes.append(np.array(bits[:count], dtype=np.uint8))
    return (lanes[0] << 1) | lanes[1]


def _field_tables():
    exp, log, value = [0]*1022, [-1]*512, 1
    for i in range(511):
        if log[value] != -1:
            raise RuntimeError('Field polynomial is not primitive')
        exp[i], log[value] = value, i
        value <<= 1
        if value & 512:
            value ^= PRIMITIVE
    if value != 1:
        raise RuntimeError('Incorrect field order')
    exp[511:] = exp[:511]
    return exp, log


EXP, LOG = _field_tables()


def multiply(a, b):
    return EXP[LOG[a]+LOG[b]] if a and b else 0


def syndromes(word):
    result = []
    for root in range(1, 9):
        total, remaining = 0, word
        while remaining:
            bit = (remaining & -remaining).bit_length()-1
            total ^= EXP[(bit*root) % 511]
            remaining &= remaining-1
        result.append(total)
    return result


def correct_bch(word):
    """Return (corrected word, flipped LSB-based positions), or (None, None).

    Berlekamp-Massey plus a Chien search restricted to the shortened 456 bits.
    As with any bounded-distance decoder, >4 errors may miscorrect; CRC is a
    separate mandatory acceptance gate in decode_word().
    """
    if not isinstance(word, int) or word < 0 or word.bit_length() > 456:
        raise ValueError('Exactly one nonnegative 456-bit codeword required')
    if not remainder(word, BCH):
        return word, []
    syn = syndromes(word)
    locator = [1]+[0]*8
    previous_locator = locator.copy()
    degree, distance, previous_delta = 0, 1, 1
    for n in range(8):
        delta = syn[n]
        for i in range(1, degree+1):
            delta ^= multiply(locator[i], syn[n-i])
        if not delta:
            distance += 1
            continue
        saved = locator.copy()
        factor = EXP[(LOG[delta]-LOG[previous_delta]) % 511]
        for j in range(9-distance):
            locator[j+distance] ^= multiply(factor, previous_locator[j])
        if 2*degree <= n:
            degree, previous_locator = n+1-degree, saved
            previous_delta, distance = delta, 1
        else:
            distance += 1
    if not 1 <= degree <= 4:
        return None, None
    errors = []
    for bit in range(456):
        value, root = 0, EXP[(-bit) % 511]
        for coefficient in reversed(locator[:degree+1]):
            value = multiply(value, root) ^ coefficient
        if not value:
            errors.append(bit)
    if len(errors) != degree:
        return None, None
    fixed = word
    for bit in errors:
        fixed ^= 1 << bit
    return (None, None) if remainder(fixed, BCH) else (fixed, errors)


def encode_word(data, row_id, scale):
    """Synthetic control encoder, in the empirically verified representation."""
    if len(data) != 48 or not 0 <= row_id < 256 or not 0 <= scale < 16:
        raise ValueError('Requires 48 bytes, an 8-bit row ID and a 4-bit scale')
    message = (int.from_bytes(data, 'big') << 12) | (row_id << 4) | scale
    return systematic(systematic(message, CRC), BCH)


def decode_word(word):
    fixed, errors = correct_bch(word)
    if fixed is None:
        return None, 'bch_failed'
    if remainder(fixed >> 36, CRC):
        return None, 'crc_failed'
    metadata = (fixed >> 60) & 4095
    return {'row_id': metadata >> 4, 'scale': metadata & 15,
            'corrected': len(errors),
            'data_hex': (fixed >> 72).to_bytes(48, 'big').hex()}, None


def decode_soft_word(word, confidence):
    """Bounded Chase search; every candidate still needs both BCH and CRC.

    Confidence is one finite nonnegative value per MSB-first transmitted bit.
    Try single/pair flips among the ten least reliable bits and triples among
    the first eight. These are candidate repairs beyond the hard decoder's
    guaranteed radius, not a stronger BCH distance guarantee.
    """
    confidence = np.asarray(confidence)
    if (confidence.shape != (456,) or not np.all(np.isfinite(confidence))
            or np.any(confidence < 0)):
        raise ValueError('Requires 456 finite nonnegative bit confidences')
    result, failure = decode_word(word)
    if result is not None:
        return result, failure
    least = np.argsort(confidence, kind='stable')[:10]
    trials = 0
    for weight in (1, 2, 3):
        for indices in combinations(least[:8] if weight == 3 else least, weight):
            candidate = word
            for bit in indices:
                candidate ^= 1 << (455-int(bit))
            result, _ = decode_word(candidate)
            trials += 1
            if result is not None:
                # Count changes against the original received word, not the trial.
                fixed = encode_word(bytes.fromhex(result['data_hex']),
                                    result['row_id'], result['scale'])
                result.update(corrected=(fixed ^ word).bit_count(),
                              soft_trials=trials, soft_chase=True)
                return result, None
    return None, failure


def decode_exports(low_path, high_path, center, channel, soft=False):
    """Decode paired complete-state exports. Padding beyond lengths is ignored."""
    with np.load(low_path, allow_pickle=False) as low, np.load(high_path, allow_pickle=False) as high:
        exports = [{key: z[key] for key in ('states', 'lengths', 'start_samples')}
                   for z in (low, high)]
        if soft:
            for exported, z in zip(exports, (low, high)):
                exported['confidence'] = z['confidence']
        header_counts = low['header_counts'] if 'header_counts' in low.files else None
        header_checked = low['header_checked'] if 'header_checked' in low.files else None
    for z in exports:
        a, lengths = z['states'], z['lengths']
        if (a.ndim != 2 or a.dtype.kind not in 'iu' or a.shape[1] < 91
                or lengths.shape != (len(a),) or lengths.dtype.kind not in 'iu'
                or np.any(lengths < 91) or np.any(lengths > a.shape[1])
                or z['start_samples'].shape != (len(a),)):
            raise ValueError('Invalid complete-state export geometry')
        for row, length in zip(a, lengths):
            if np.any(row[:length] > 3) or np.any(row[:length] < 0):
                raise ValueError('Physical states must be integers 0..3')
        if soft and z['confidence'].shape != (*a.shape, 2):
            raise ValueError('Confidence must match state geometry, with two bit lanes')
    if (exports[0]['states'].shape[0] != exports[1]['states'].shape[0]
            or not np.array_equal(exports[0]['start_samples'], exports[1]['start_samples'])):
        raise ValueError('Branch exports must refer to the same bursts')
    states = [z['states'] for z in exports]
    rotations = [(a[:, 45].astype(int)-1) % 4 for a in states]
    heads = [HEADER_MAP[(a[:, :76].astype(int)-rot[:, None]) % 4]
             for a, rot in zip(states, rotations)]
    lo, hi = heads
    bits = np.stack([hi >> 1, hi & 1, lo >> 1, lo & 1], axis=2).reshape(len(lo), -1)
    counts = bits[:, 297:303] @ (1 << np.arange(5, -1, -1))
    if header_counts is not None:
        if (header_counts.shape != counts.shape or header_counts.dtype.kind not in 'iu'
                or header_checked is None or header_checked.shape != counts.shape
                or header_checked.dtype.kind != 'b'):
            raise ValueError('Invalid checked header count export')
        counts = np.where(header_checked, header_counts, counts)
    mask = whitening(20*228)
    stats, records = Counter(), []
    for frame, count in enumerate(counts):
        stats['frames'] += 1
        # Qualification range is 9..17. Bound corrupt counts; CRC still gates all rows.
        if not 1 <= count <= 20:
            stats['bad_count'] += 1
            continue
        for branch, src, rotation in zip(('low', 'high'), exports, rotations):
            for block in range(int(count)):
                start, end = 91+228*block, 91+228*(block+1)
                stats['blocks_requested'] += 1
                if end > src['lengths'][frame]:
                    stats['truncated_blocks'] += 1
                    continue
                raw = (src['states'][frame, start:end].astype(int)-rotation[frame]) % 4
                dibits = BODY_MAP[raw] ^ mask[start-91:end-91]
                packed = (dibits.reshape(57, 4) @ np.array([64, 16, 4, 1])).astype('u1')
                word = int.from_bytes(packed.tobytes(), 'big')
                stats['blocks_observed'] += 1
                confidence = src['confidence'][frame, start:end].reshape(-1) if soft else None
                result, failure = (decode_soft_word(word, confidence) if soft
                                   else decode_word(word))
                if failure:
                    stats[failure] += 1
                    continue
                stats['accepted'] += 1
                stats['raw_bch_valid'] += int(not remainder(word, BCH))
                stats[f"corrected_{result['corrected']}"] += 1
                stats['soft_chase_accepted'] += int(result.get('soft_chase', False))
                records.append({'center': center, 'channel': channel, 'frame': frame,
                                'start_sample': int(src['start_samples'][frame]),
                                'blocks': int(count), 'branch': branch, 'block': block, **result})
    return records, dict(stats)


def coarse_samples(rows, base):
    """192 coarse signed PCM samples, or None. Unknown LSBs are filled with zero.

    Scale 12-e and row permutation are empirical audio hypotheses, not a fully
    decoded codec. Only complete primary rows with a shared scale are rendered.
    """
    primary = {r['row_id']: r for r in rows if base <= r['row_id'] < base+4}
    if len(primary) != 4 or len({r['scale'] for r in primary.values()}) != 1:
        return None
    scale = primary[base]['scale']
    if not 0 <= scale <= 15:
        return None
    vectors = [np.frombuffer(bytes.fromhex(primary[base+j]['data_hex']), dtype='i1')
               for j in ROW_ORDER]
    if any(len(v) != 48 for v in vectors):
        raise ValueError('Audio rows must contain 48 bytes')
    values = np.stack(vectors, axis=1).astype(np.int32).ravel()
    return values << (12-scale) if scale <= 12 else values >> (scale-12)


def write_wav(path, samples, rate, width=2):
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(1 if samples.ndim == 1 else samples.shape[1])
        output.setsampwidth(width)
        output.setframerate(rate)
        if width == 3:
            # Pack signed 24-bit little-endian integers without wrapping at 16 bits.
            unsigned = samples.astype(np.int32).ravel().view(np.uint32)
            packed = np.stack([unsigned & 255, (unsigned >> 8) & 255,
                               (unsigned >> 16) & 255], axis=1).astype('u1')
            output.writeframes(packed.tobytes())
        else:
            output.writeframes(samples.astype('<i2').tobytes())


def normalized_preview(path, samples, rate):
    peak = int(np.max(np.abs(samples)))
    gain = 30000/max(peak, 1)
    write_wav(path, np.rint(samples*gain).astype(np.int16), rate)
    return gain


def preview(records, center, out_dir):
    groups = defaultdict(list)
    for row in records:
        if row['center'] == center:
            groups[(row['channel'], row['frame'])].append(row)
    frames = sorted(groups.values(), key=lambda rows: rows[0]['start_sample'])
    if len(frames) < 3:
        raise ValueError('Insufficient checked frames for a timing-derived preview')
    starts = np.array([rows[0]['start_sample'] for rows in frames], dtype=np.int64)
    origin = int(starts[0])
    # Each channel alternates; median adjacent detected interval is one half-cycle.
    period = float(np.median(np.diff(starts)))
    slots = np.rint((starts-origin)/period).astype(int)
    residuals = starts-origin-slots*period
    if np.max(np.abs(residuals)) > period*.02 or len(np.unique(slots)) != len(slots):
        raise ValueError('Frame timing does not fit the alternating slot grid')
    rate = round(192*20_000_000/period)
    audio = np.zeros(((int(slots[-1])+1)*192, 4), dtype=np.int32)
    present = np.zeros((int(slots[-1])+1, 4), dtype=bool)
    for slot, rows in zip(slots, frames):
        for stream, base in enumerate((0, 8, 16, 24)):
            values = coarse_samples(rows, base)
            if values is not None:
                audio[slot*192:(slot+1)*192, stream] = values
                present[slot, stream] = True
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f'coarse-{center}'
    # Preserve the inferred amplitude integers independently of listening gain.
    write_wav(out_dir/f'{prefix}-four-streams.wav', audio << 4, rate, width=3)
    gains = {'streams-0-8': normalized_preview(out_dir/f'{prefix}-streams-0-8.wav',
                                             audio[:, :2], rate)}
    for stream, base in enumerate((0, 8, 16, 24)):
        gains[str(base)] = normalized_preview(out_dir/f'{prefix}-stream-{base}.wav',
                                             audio[:, stream], rate)
    result = {'center_mhz': center, 'row_order': ROW_ORDER, 'scale_shift': '12 - scale',
              'representation': 'coarse signed 8-bit mantissa; unknown LSBs zero-filled',
              'nominal_channel_sample_rate': 20_000_000, 'frame_period_samples': period,
              'maximum_grid_residual_samples': float(np.max(np.abs(residuals))),
              'source_sample_rate_unresolved': True, 'wav_rate_timing_derived_hz': rate,
              'preview_constant_gains': gains,
              'master_container': '24-bit PCM; coarse inferred amplitude integers times 16',
              'sample_frames': len(audio), 'duration_seconds': len(audio)/rate,
              'total_packet_slots': len(present), 'missing_stream_slots': {
                  str(base): np.flatnonzero(~present[:, j]).tolist()
                  for j, base in enumerate((0, 8, 16, 24))},
              'gaps': 'Explicit silence, no interpolation or concealment',
              'speakers_assigned': False, 'full_resolution_audio': False}
    (out_dir/f'{prefix}-preview.json').write_text(json.dumps(result, indent=2)+'\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    decode = commands.add_parser('decode')
    decode.add_argument('--low', type=Path, required=True)
    decode.add_argument('--high', type=Path, required=True)
    decode.add_argument('--center', type=int, required=True)
    decode.add_argument('--channel', type=int, choices=(0, 1), required=True)
    decode.add_argument('--records', type=Path, required=True)
    decode.add_argument('--report', type=Path, required=True)
    decode.add_argument('--soft', action='store_true',
                        help='Use saved bit confidence for a bounded CRC-gated Chase search')
    render = commands.add_parser('preview')
    render.add_argument('--records', type=Path, required=True)
    render.add_argument('--center', type=int, required=True)
    render.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'decode':
        records, stats = decode_exports(args.low, args.high, args.center, args.channel,
                                        soft=args.soft)
        args.records.write_text(''.join(json.dumps(r)+'\n' for r in records))
        report = {'center': args.center, 'channel': args.channel, 'counts': stats,
                  'inputs_sha256': {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                                    for path in (args.low, args.high)}}
        args.report.write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(report))
    else:
        records = [json.loads(line) for line in args.records.read_text().splitlines()]
        print(json.dumps(preview(records, args.center, args.out_dir)))


if __name__ == '__main__':
    main()
