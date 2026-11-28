#!/usr/bin/env python3
"""Generate deterministic state exports containing synthetic tones, never RF data.

The count field is synthetic; these are block-decoder fixtures, not a complete
header/preamble encoder or a model of transmitter behavior.
"""
import argparse
from pathlib import Path
import numpy as np
from samsung_wireless_audio import decode_speaker_blocks as blocks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    count, length = 9, 91 + 9 * 228
    mask = blocks.whitening(count * 228)
    inverse = np.argsort(blocks.BODY_MAP)
    for channel in (0, 1):
        slots = np.arange(channel, 8, 2)
        starts = np.rint(1234 + 90400.6 * slots).astype("i8")
        for branch, label in enumerate(("low", "high")):
            states = np.ones((len(slots), length), dtype="u1")
            if branch == 0:
                states[:, 74], states[:, 75] = 1, 3
            else:
                states[:, 74], states[:, 75] = 0, 0
            ids = list(range(branch * 16, branch * 16 + 4)) + list(range(branch * 16 + 8, branch * 16 + 12)) + [252 + branch]
            for frame, slot in enumerate(slots):
                for index, row_id in enumerate(ids):
                    phase = row_id % 8
                    stream = row_id // 8
                    if phase < 4 and row_id < 32:
                        position = slot * 192 + np.arange(48) * 4 + blocks.ROW_ORDER.index(phase)
                        data = np.rint(70 * np.sin(2 * np.pi * (220 + stream * 110) * position / 42478)).astype("i1").tobytes()
                    else:
                        data = bytes(48)
                    word = blocks.encode_word(data, row_id, 8)
                    dibits = np.array([(word >> shift) & 3 for shift in range(454, -1, -2)])
                    start = 91 + index * 228
                    states[frame, start:start + 228] = inverse[dibits ^ mask[index * 228:(index + 1) * 228]]
            # Exercise independent whole-frame quarter-turn ambiguities.
            states = (states + branch + 1) % 4
            np.savez_compressed(args.out_dir / f"channel-{channel}-{label}.npz", states=states, lengths=np.full(len(slots), length), start_samples=starts)
    print(f"Synthetic block-decoder inputs written to {args.out_dir}")


if __name__ == "__main__":
    main()
