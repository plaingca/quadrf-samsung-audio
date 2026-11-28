#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Progressive residual-bit reconstruction and explicit packet-loss concealment.

Reads CRC-gated private JSONL rows; never hardware. Preserves an unconcealed
reference, actual-sample and precision masks, and a separate listening copy.
The format is still under investigation: no bit-exact source-audio claim.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.interpolate import PchipInterpolator
from scipy.linalg import solve_toeplitz

from .decode_speaker_blocks import ROW_ORDER, write_wav


def row_slot_delay(row):
    """Observed audio age in alternating RF slots, before interpreting payload.

    Addresses 6/7 within each eight-address group are delayed refinements, not
    refinements of the packet carrying them. The special 0x70 continuation has
    only been established for group 16 and modes 14/15.
    """
    rid = row['row_id']
    if rid >> 5 == 1:
        return 1
    if (rid >> 5 in (0, 3) and rid & 7 in (6, 7)) or (
            rid == 0x70 and row['scale'] in (14, 15)):
        return 2
    return 0


def rows_for_slot(packets, slot, stats=None, *, erase_disputed=False):
    """Assign checked RF rows to audio time; never join across input segments.

    ``packets`` contains source RF slots, each a list or a block-keyed dict.
    Keep original row IDs except the established preceding-slot primary repeat.
    A caller must retain two future RF slots before finalizing an audio slot.
    """
    stats = Counter() if stats is None else stats
    rows = []
    disputed = set()
    for source in range(slot, slot + 3):
        packet = packets.get(source, [])
        for row in packet.values() if isinstance(packet, dict) else packet:
            if row is None or source - row_slot_delay(row) != slot:
                continue
            if row['row_id'] >> 5 == 1:
                row = {**row, 'row_id': row['row_id'] & 31}
                previous = [r for r in rows if r['row_id'] == row['row_id']]
                if previous:
                    if any((r['data_hex'], r['scale']) != (row['data_hex'], row['scale'])
                           for r in previous):
                        if erase_disputed:
                            disputed.add(row['row_id'])
                            continue
                        raise ValueError('Repeated row conflicts with the previous packet')
                    stats['repeat_agreements'] += 1
                    continue
                stats['repeated_rows_recovered'] += 1
            elif source != slot:
                stats['delayed_residual_rows_assigned'] += 1
            rows.append(row)
    return [r for r in rows if r['row_id'] not in disputed] if disputed else rows


def assemble(paths, center, *, assign_audio_time=True):
    records = []
    for path in paths:
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if row['center'] == center:
                records.append(row)
    if not records:
        raise ValueError('No checked rows for requested center')
    starts = np.unique([r['start_sample'] for r in records])
    clusters = [[starts[0]]]
    for value in starts[1:]:
        if value-clusters[-1][-1] < 9040:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    times = np.array([np.median(c) for c in clusters])
    slots = np.rint((times-times[0])/90400).astype(int)
    if len(slots) < 3 or len(np.unique(slots)) != len(slots):
        raise ValueError('Insufficient or conflicting packet timing anchors')
    period, origin = np.polyfit(slots, times, 1)
    residual = times-(origin+period*slots)
    if np.max(abs(residual)) > period*.02:
        raise ValueError('Packet times fail the alternating slot grid')
    packets = defaultdict(dict)
    stats = Counter()
    for row in records:
        slot = round((row['start_sample']-origin)/period)
        key = row['branch'], row['block']
        value = row['row_id'], row['scale'], row['data_hex']
        if key in packets[slot]:
            prev = packets[slot][key]
            if value != (prev['row_id'], prev['scale'], prev['data_hex']):
                raise ValueError('CRC-gated demodulation variants disagree on a block')
            stats['duplicate_agreements'] += 1
        else:
            packets[slot][key] = row
    # RF-block deduplication above precedes logical audio-time assignment. A
    # delayed refinement is a distinct received block, not an extra RF reception.
    timing = {'frame_period_samples': float(period), 'origin_samples': float(origin),
              'maximum_timing_residual_samples': float(np.max(abs(residual))),
              'total_slots': int(slots[-1])+1}
    if not assign_audio_time:
        return {slot: list(packet.values()) for slot, packet in packets.items()}, {
            **dict(stats), **timing}
    stats['rows_before_audio_origin'] = sum(
        slot < row_slot_delay(row) for slot, packet in packets.items()
        for row in packet.values())
    total_slots = int(slots[-1]) + 1
    assigned = {slot: rows_for_slot(packets, slot, stats) for slot in range(total_slots)}
    return {slot: rows for slot, rows in assigned.items() if rows}, {
        **dict(stats), **timing}


def residual_fields(row, width):
    data = np.frombuffer(bytes.fromhex(row['data_hex']), dtype='u1').astype(np.int32)
    if len(data) != 48 or width not in (1, 2):
        raise ValueError('Requires a 48-byte residual and width 1 or 2')
    shifts = (4, 0, 6, 2) if width == 2 else (5, 1, 7, 3)
    return np.stack([(data >> shift) & ((1 << width)-1) for shift in shifts], axis=1)


def reconstruct_group(rows, base):
    """Progressively append only rows whose address AND exponent match the cursor.

    Returns values in the same 24-bit amplitude convention as the first preview,
    actual primary-sample mask, and unresolved fractional-bit step sizes. The
    input rows must already be assigned to audio time with ``rows_for_slot``.
    The one-bit terminal row has additional sign/padding invariants, checked here.
    """
    primary = {}
    for row in rows:
        if base <= row['row_id'] < base+4:
            previous = primary.get(row['row_id'])
            if previous and (previous['scale'], previous['data_hex']) != (row['scale'], row['data_hex']):
                raise ValueError('Conflicting primary rows')
            primary[row['row_id']] = row
    values = np.zeros((48, 4), dtype=np.int32)
    present = np.zeros((48, 4), dtype=bool)
    steps = np.zeros((48, 4), dtype=np.int32)
    precision = np.zeros((48, 4), dtype=np.uint8)
    stats = Counter()
    if not primary:
        return values.ravel(), present.ravel(), steps.ravel(), precision.ravel(), stats
    scales = {r['scale'] for r in primary.values()}
    if len(scales) != 1:
        raise ValueError('Primary phases disagree on their amplitude exponent')
    scale = scales.pop()
    if not 0 <= scale <= 15:
        raise ValueError('Invalid primary exponent')
    for j in range(4):
        if base+j in primary:
            data = np.frombuffer(bytes.fromhex(primary[base+j]['data_hex']), dtype='i1')
            if len(data) != 48:
                raise ValueError('Primary rows must contain 48 bytes')
            values[:, j], present[:, j], precision[:, j] = data, True, 8
    depth, cursor = 0, scale+8
    for stage in range(5):
        if cursor >= 20:
            break
        if stage == 4:
            # Observed only for group 16 at e=2/3. This descriptor is not the
            # usual cursor modulo 16; do not extrapolate to other groups/modes.
            if base != 16 or scale not in (2, 3):
                break
            row_id, footer = 0x70, scale + 12
        else:
            address = base+4+stage
            row_id = address if cursor < 16 else 0x60 | address
            footer = cursor if cursor < 16 else cursor-16
        matches = [r for r in rows if r['row_id'] == row_id and r['scale'] == footer]
        if not matches:
            break
        if any(r['data_hex'] != matches[0]['data_hex'] for r in matches):
            raise ValueError('Conflicting residual rows')
        row = matches[0]
        width = min(2, 20-cursor)
        if width == 1:
            packed = np.frombuffer(bytes.fromhex(row['data_hex']), dtype='u1')
            # Checked after audio-time assignment on both saved RF pairs: two
            # zeros and primary phase-0/1 signs in otherwise unused positions.
            if (base not in primary or base+1 not in primary or np.any(packed & 0x11)
                    or not np.array_equal((packed >> 6) & 1,
                       np.frombuffer(bytes.fromhex(primary[base]['data_hex']), dtype='u1') >> 7)
                    or not np.array_equal((packed >> 2) & 1,
                       np.frombuffer(bytes.fromhex(primary[base+1]['data_hex']), dtype='u1') >> 7)):
                stats['terminal_padding_rejected'] += 1
                break
        values = (values << width) + residual_fields(row, width)
        depth += width
        cursor += width
        precision[present] += width
        stats['residual_rows_used'] += 1
    values <<= 16-scale-depth
    steps[present] = 1 << (16-scale-depth)
    values[~present] = 0
    order = list(ROW_ORDER)
    return tuple(a[:, order].ravel() for a in (values, present, steps, precision)) + (stats,)


def _runs(mask):
    changes = np.diff(np.r_[False, mask, False].astype(int))
    return zip(np.flatnonzero(changes == 1), np.flatnonzero(changes == -1))


def _predict(context, count):
    if len(context) < 64:
        return None
    context = np.asarray(context[-512:], dtype=float)
    order = min(32, len(context)//8)
    mean = context.mean()
    centered = context-mean
    correlation = np.correlate(centered, centered, mode='full')[len(centered)-1:]
    if correlation[0] < 1e-12:
        return np.full(count, mean)
    correlation[0] *= 1.001  # diagonal loading; stabilize noisy/short contexts
    coefficients = solve_toeplitz(correlation[:order], correlation[1:order+1], check_finite=True)
    history = list(centered)
    predicted = []
    bound = max(float(np.max(abs(centered)))*2, 1)
    for _ in range(count):
        value = float(np.dot(coefficients, history[-order:][::-1]))
        value = float(np.clip(value, -bound, bound))
        history.append(value)
        predicted.append(value+mean)
    return np.array(predicted)


def interpolate_isolated(values, present, output):
    """Fill isolated erasures using cubic interpolation between four received neighbors."""
    missing = np.flatnonzero(~present)
    inside = missing[(missing >= 2) & (missing+2 < len(values))]
    inside = inside[present[inside-1] & present[inside+1]]
    # An absent primary phase repeats once per four samples. For alternating
    # erasures, the next pair of received neighbors is three samples away.
    near = present[inside-2] & present[inside+2]
    for i, distance, weight, divisor in ((inside[near], 2, 4, 6), (inside[~near], 3, 9, 16)):
        if distance == 3:
            i = i[(i >= 3) & (i+3 < len(values))]
            i = i[present[i-3] & present[i+3]]
        center = values[i-1].astype(np.float64) + values[i+1]
        outer = values[i-distance].astype(np.float64) + values[i+distance]
        output[i] = (weight*center - outer)/divisor


def conceal(values, present):
    """Separate synthetic listening layer; never alter a received sample."""
    values, present = np.asarray(values, dtype=float), np.asarray(present, dtype=bool)
    if values.ndim != 1 or values.shape != present.shape:
        raise ValueError('Matching one-dimensional sample and validity arrays required')
    output = values.copy()
    for start, end in _runs(~present):
        count = end-start
        if start == 0 or end == len(values):
            # No edge beyond the recording: fade rather than invent a continuation.
            if end < len(values):
                output[start:end] = np.linspace(0, values[end], count+1)[:-1]
            elif start:
                output[start:end] = np.linspace(values[start-1], 0, count+1)[1:]
            continue
        if count <= 8:
            indices = np.r_[np.arange(max(0, start-12), start),
                            np.arange(end, min(len(values), end+12))]
            indices = indices[present[indices]]
            output[start:end] = PchipInterpolator(indices, values[indices])(np.arange(start, end))
            continue
        left = start
        while left > max(0, start-512) and present[left-1]:
            left -= 1
        right = end
        while right < min(len(values), end+512) and present[right]:
            right += 1
        forward = _predict(values[left:start], count)
        backward = _predict(values[end:right][::-1], count)
        if forward is None or backward is None:
            output[start:end] = np.linspace(values[start-1], values[end], count+2)[1:-1]
        else:
            mix = .5-.5*np.cos(np.pi*np.arange(1, count+1)/(count+1))
            output[start:end] = forward*(1-mix)+backward[::-1]*mix
    interpolate_isolated(values, present, output)
    return output


def live_conceal(values, present):
    # Vectorized interpolation for isolated missing phase samples. Keep LPC for
    # longer losses, with one RF-slot of right context; received samples survive.
    if not np.any(present):
        return np.zeros_like(values)
    output = values.copy()
    missing = np.flatnonzero(~present)
    known = np.flatnonzero(present)
    output[missing] = np.interp(missing, known, values[known])
    interpolate_isolated(values, present, output)
    long_mask = np.ones(len(present), dtype=bool)
    for start, end in _runs(~present):
        if end - start > 8:
            long_mask[start:end] = False
    return conceal(output, long_mask) if not long_mask.all() else output


def render(paths, center, out_dir, *, playback_rate=None):
    if playback_rate is not None and (not isinstance(playback_rate, int)
                                      or not 8000 <= playback_rate <= 192000):
        raise ValueError('Candidate playback rate must be an integer from 8000 to 192000 Hz')
    packets, timing = assemble(paths, center)
    samples = timing['total_slots']*192
    raw = np.zeros((samples, 4), dtype=np.int32)
    present = np.zeros(raw.shape, dtype=bool)
    steps = np.zeros(raw.shape, dtype=np.int32)
    precision = np.zeros(raw.shape, dtype='u1')
    stats = Counter()
    for slot, rows in packets.items():
        for stream, base in enumerate((0, 8, 16, 24)):
            values, valid, quantum, depth, counts = reconstruct_group(rows, base)
            section = slice(slot*192, (slot+1)*192)
            raw[section, stream], present[section, stream] = values, valid
            steps[section, stream], precision[section, stream] = quantum, depth
            stats.update(counts)
    # Midpoint fill for unresolved low bits only in the listening copy. The raw
    # reference and bit-depth mask retain exactly which data was actually read.
    listening = raw.astype(float)+np.where(present & (steps > 16), (steps-16)/2, 0)
    before = listening.copy()
    edge_metrics = {}
    for stream, base in enumerate((0, 8, 16, 24)):
        listening[:, stream] = conceal(listening[:, stream], present[:, stream])
        edges = present[1:, stream] != present[:-1, stream]
        edge_metrics[str(base)] = {
            'before_rms': float(np.sqrt(np.mean(np.diff(before[:, stream])[edges]**2))) if edges.any() else 0,
            'after_rms': float(np.sqrt(np.mean(np.diff(listening[:, stream])[edges]**2))) if edges.any() else 0}
    # Keep inferred amplitude integers, without independent normalization of streams.
    inferred_rate = round(192*20_000_000/timing['frame_period_samples'])
    # Candidate-rate audition changes pitch/duration by tagging identical PCM;
    # resampling would preserve the old pitch and would not test this hypothesis.
    rate = inferred_rate if playback_rate is None else playback_rate
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f'reconstructed-{center}'
    write_wav(out_dir/f'{prefix}-raw-four-streams.wav', raw, rate, width=3)
    write_wav(out_dir/f'{prefix}-concealed-four-streams.wav',
              np.rint(np.clip(listening, -8388608, 8388607)).astype(np.int32), rate, width=3)
    # One shared gain for both raw and concealed stereo comparison files.
    gain = 30000/max(float(np.max(abs(raw[:, :2]))), float(np.max(abs(listening[:, :2]))), 1)
    for label, audio in (('raw', raw), ('listening', listening)):
        write_wav(out_dir/f'{prefix}-{label}.wav', np.rint(audio[:, :2]*gain).astype('i2'), rate)
    np.savez_compressed(out_dir/f'{prefix}-sample-provenance.npz', present=present,
                        mantissa_bits=precision, unresolved_step=steps)
    report = {'center_mhz': center, 'timing': timing, 'wav_rate_timing_derived_hz': inferred_rate,
              'wav_rate_hz': rate, 'playback_rate_override_hz': playback_rate,
              'playback_rate_operation': 'Identical sample sequence tagged at candidate rate; no resampling' if playback_rate is not None else 'RF-cadence-derived playback convention',
              'source_sample_clock_independently_verified': False,
              'source_audio_bit_exactness_verified': False,
              'audio_row_assignment': 'Primary and residual addresses 4/5: current RF slot; addresses 6/7 and supported 0x70 continuation: two slots earlier; 0x20 primary repeat: one slot earlier.',
              'observed_amplitude_positions': 20,
              'source_word_length_verified': False,
              'sample_phase_order': ROW_ORDER, 'stereo_comparison_shared_gain': gain,
              'sample_count_per_stream': samples, 'duration_seconds': samples/rate,
              'additional_residual_counts': dict(stats), 'gap_edge_jump': edge_metrics,
              'erased_samples': {str(base): int((~present[:, j]).sum())
                                 for j, base in enumerate((0, 8, 16, 24))},
              'mantissa_bit_histogram': {str(base): dict(Counter(map(int, precision[present[:, j], j])))
                                        for j, base in enumerate((0, 8, 16, 24))},
              'listening_processing': 'Unresolved low bits at bin midpoint; isolated gaps four-point cubic where supported; other short gaps PCHIP; long gaps bidirectional LPC crossfade or linear fallback. All concealment synthetic.',
              'raw_reference': 'Only received/repaired/CRC-accepted primary and matching progressive residual rows; erasures zero; unresolved bits zero.',
              'input_sha256': {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}}
    (out_dir/f'{prefix}-report.json').write_text(json.dumps(report, indent=2)+'\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--records', type=Path, action='append', required=True)
    parser.add_argument('--center', type=int, required=True)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--playback-rate', type=int,
                        help='Candidate WAV rate in Hz; changes pitch/duration without resampling. Source clock remains unverified.')
    args = parser.parse_args()
    print(json.dumps(render(args.records, args.center, args.out_dir, playback_rate=args.playback_rate)))


if __name__ == '__main__':
    main()
