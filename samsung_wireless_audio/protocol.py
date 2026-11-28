# SPDX-License-Identifier: GPL-2.0-only
"""Public framing constants and reference-independent protected header decoding.

Cosets contain only 60 check bits after eliminating all information bits from
an empirical reference. They are protocol-equivalent affine constants, not a
transmitter scrambler/register specification or captured device identifiers.
"""
from dataclasses import dataclass
import numpy as np
from . import decode_speaker_blocks as blocks

MASTER_BITS, REPLY_BITS = 184, 224
HEADER_COSETS = {MASTER_BITS: 0x9368A45BF96CED6, REPLY_BITS: 0x0AB26AE4B3CC7D1}
# Normalized physical differential states 1..44; index 0 is a ramp-up edge.
ACQUISITION_STATES = np.array([int(c) for c in '102020202020202020202020202020230123012301230'[1:]], dtype='u1')


@dataclass(frozen=True)
class Header:
    bits: int
    word: int
    information: int
    corrected_bits: tuple

    @property
    def kind(self):
        return 'master' if self.bits == MASTER_BITS else 'reply'

    @property
    def block_count(self):
        return (self.word >> 61) & 63 if self.bits == MASTER_BITS else None

    def field(self, start, stop):
        """MSB-first information-bit interval [start:stop), without invented semantics."""
        if not 0 <= start < stop <= self.bits - 60:
            raise ValueError('Field must be inside header information bits')
        return (self.word >> (self.bits - stop)) & ((1 << (stop - start)) - 1)

    def record(self):
        return dict(kind=self.kind, bits=self.bits, information_hex=f'{self.information:0{(self.bits-60+3)//4}x}',
                    block_count=self.block_count, corrected=len(self.corrected_bits),
                    information_bits_29_34=self.field(29, 34))


def encode_header(information, bits=MASTER_BITS):
    """Synthetic encoder in the recovered affine representation; no RF transmission."""
    if bits not in HEADER_COSETS or not isinstance(information, int) or not 0 <= information < 1 << (bits - 60):
        raise ValueError('Invalid header information width')
    return blocks.systematic(blocks.systematic(information, blocks.CRC), blocks.BCH) ^ HEADER_COSETS[bits]


def decode_header(word, bits=MASTER_BITS, *, repair=True):
    if bits not in HEADER_COSETS or not isinstance(word, int) or not 0 <= word < 1 << bits:
        raise ValueError('Invalid protected header width')
    delta = word ^ HEADER_COSETS[bits]
    if not repair and blocks.remainder(delta, blocks.BCH):
        return None
    fixed, errors = blocks.correct_bch(delta)
    if fixed is None or fixed.bit_length() > bits or any(bit >= bits for bit in errors):
        return None
    if blocks.remainder(fixed >> 36, blocks.CRC):
        return None
    actual = fixed ^ HEADER_COSETS[bits]
    return Header(bits, actual, actual >> 60, tuple(errors))


def header_from_states(low, high, bits=MASTER_BITS, *, repair=True):
    end = 45 + bits // 4
    arrays = [np.asarray(a) for a in (low, high)]
    if any(a.ndim != 1 or a.dtype.kind not in 'iu' or len(a) < end or np.any(a[:end] > 3) or np.any(a[:end] < 0) for a in arrays):
        raise ValueError('Aligned integer physical states 0..3 required for both header branches')
    a, b = [blocks.HEADER_MAP[x[45:end]] for x in arrays]
    word = 0
    for bit in np.stack([b >> 1, b & 1, a >> 1, a & 1], axis=1).ravel():
        word = (word << 1) | int(bit)
    return decode_header(word, bits, repair=repair)


def inspect_exports(low_path, high_path):
    """Aggregate header classes/variation without exporting received information bits."""
    from collections import Counter
    from pathlib import Path
    import hashlib
    exports = []
    for path in (low_path, high_path):
        with np.load(path, allow_pickle=False) as z:
            states = z['states'].copy()
            lengths = z['lengths'].copy() if 'lengths' in z else np.full(len(states), states.shape[1])
        if (states.ndim != 2 or states.dtype.kind not in 'iu' or states.shape[1] < 91
                or lengths.shape != (len(states),) or np.any(lengths < 91)
                or np.any(lengths > states.shape[1])):
            raise ValueError('Invalid complete-state header export')
        exports.append((states, lengths))
    if len(exports[0][0]) != len(exports[1][0]):
        raise ValueError('Paired exports must have matching frame counts')
    counts, classes = Counter(), {184: [], 224: []}
    for frame in range(len(exports[0][0])):
        arrays = [states[frame, :int(lengths[frame])].astype(int) for states, lengths in exports]
        if any(np.any((a < 0) | (a > 3)) for a in arrays):
            raise ValueError('Physical states must be 0..3 inside the valid length')
        arrays = [(a - (a[45] - 1)) % 4 for a in arrays]
        found = None
        for bits in (184, 224):
            if min(map(len, arrays)) < 45 + bits // 4:
                continue
            found = header_from_states(*arrays, bits)
            if found:
                counts[found.kind] += 1
                counts['corrected_bits'] += len(found.corrected_bits)
                classes[bits].append(found.information)
                break
        if found is None:
            counts['unaccepted'] += 1
    variation = {}
    for bits, words in classes.items():
        if words:
            vectors = np.array([[(w >> i) & 1 for i in range(bits - 61, -1, -1)] for w in words])
            variation[str(bits)] = dict(unique_information_words=len(set(words)),
                variable_information_bit_indices=np.flatnonzero(vectors.min(0) != vectors.max(0)).tolist())
    return dict(counts=dict(counts), variation=variation,
                inputs_sha256={Path(path).name: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in (low_path, high_path)},
                hardware_access=False, semantics_inferred=False)


def main():
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(description='Classify and audit protected master/reply headers in aligned paired state exports')
    parser.add_argument('--low', type=Path, required=True)
    parser.add_argument('--high', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    result = inspect_exports(args.low, args.high)
    args.report.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
