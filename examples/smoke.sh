#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python3 examples/synthetic.py --out-dir "$work"
for channel in 0 1; do
  python3 -m samsung_wireless_audio.decode_speaker_blocks decode \
    --low "$work/channel-$channel-low.npz" \
    --high "$work/channel-$channel-high.npz" \
    --center 5180 --channel "$channel" \
    --records "$work/rows-$channel.jsonl" --report "$work/checks-$channel.json"
done
python3 -m samsung_wireless_audio.reconstruct_speaker_audio --records "$work/rows-0.jsonl" --records "$work/rows-1.jsonl" \
  --center 5180 --out-dir "$work/audio"
python3 - "$work" <<'PY'
import json, sys, wave
from pathlib import Path
import numpy as np
root = Path(sys.argv[1])
for channel in (0, 1):
    counts = json.loads((root / f"checks-{channel}.json").read_text())["counts"]
    assert counts["accepted"] == 72, counts
report = json.loads((root / "audio/reconstructed-5180-report.json").read_text())
assert report["sample_count_per_stream"] == 1536, report
assert not any(report["erased_samples"].values()), report
with np.load(root / "audio/reconstructed-5180-sample-provenance.npz") as masks:
    assert masks["present"].all()
with wave.open(str(root / "audio/reconstructed-5180-raw-four-streams.wav")) as wav:
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getnframes()) == (4, 3, 1536)
print("Synthetic CLI pipeline: 144 checked blocks; 1536 samples per stream; no erasures.")
PY
