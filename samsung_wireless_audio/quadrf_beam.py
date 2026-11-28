# SPDX-License-Identifier: GPL-2.0-only
"""Steer the FPGA sum using checked master frames from the selected speaker pair."""
import itertools
import time

import numpy as np

from .demodulator import RATE, Demodulator

PHASES = ('p1', 'p2', 'p3', 'p4')
PROBE = round(.036 * RATE)
# Periodically sample the FPGA's own auto-steered solution as well as fixed beams.
SEARCH = (None, (0, 0, 0, 0), (0, 180, 0, 180), (0, 0, 180, 180), (0, 180, 180, 0),
          (0, 90, 90, 180), (0, 270, 90, 0), (0, 90, 270, 0), (0, 270, 270, 180))


class BeamTracker:
    def __init__(self, device, offset):
        self.device = device
        self.demod = Demodulator(channel_offsets=(-2 + offset, 2 + offset), headers_only=True, fast=True)
        self.search = itertools.cycle(SEARCH)
        self.neighbors = itertools.cycle(itertools.product((1, 2, 3), (45, -45)))
        self.current = self.best = None
        self.misses = 0
        self.state = 'Searching'
        self.checked = 0

    def apply(self, phases):
        if phases is None:
            self.device.write_setting('autosteer', 'true')
            time.sleep(.05)
            self.device.write_setting('autosteer', 'false')
            phases = tuple(float(self.device.read_setting(key)) % 360 for key in PHASES)
            self.current = None
        # Setting all four from the same frozen solution avoids phase jitter.
        if self.current != phases:
            for key, phase in zip(PHASES, phases):
                self.device.write_setting(key, str(phase))
            self.device.flush_rx()
            self.current = phases
        return phases

    def measure(self):
        read = self.device.read(PROBE, timeout_us=400_000)
        if read.error:
            raise RuntimeError(f'QuadRF beam probe failed (RX status {read.error}).')
        iq = read.samples.astype('f4').view('c8').reshape(-1) / 128
        if len(iq) != PROBE:
            return 0.
        iq -= iq.mean()
        masters = [p for p in self.demod.decode(iq) if p['header']['kind'] == 'master']
        count = len(masters)
        self.checked += count
        # Count and preamble quality are measured over equally long dwell windows.
        if count < 2:
            return 0.
        return count + float(np.mean([p['preamble_match'] for p in masters]))

    def step(self):
        if self.best is None:
            phases = self.apply(next(self.search))
            # Confirm a candidate against an independent read before declaring lock.
            if self.measure() and self.measure():
                self.best = phases
                self.misses = 0
                self.state = 'Locked'
        else:
            self.apply(self.best)
            baseline = self.measure()
            axis, delta = next(self.neighbors)
            trial = list(self.best)
            trial[axis] = (trial[axis] + delta) % 360
            self.apply(tuple(trial))
            score = self.measure()
            if score > baseline + .02 and self.measure():
                self.best = tuple(trial)
            else:
                self.apply(self.best)
                score = baseline
            self.misses = 0 if score else self.misses + 1
            self.state = 'Tracking' if not self.misses else 'Holding last beam'
            if self.misses >= 2:
                self.best = None
                self.state = 'Reacquiring'
        return dict(state=self.state, checked=self.checked, phases=list(self.current))
