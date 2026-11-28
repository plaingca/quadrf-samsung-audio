# SPDX-License-Identifier: GPL-2.0-only
"""Same-channel power before and during checked master headers at 20 MS/s."""
import math
import numpy as np


class LinkPower:
    size = 512
    lead = 1400

    def __init__(self, offset):
        self.window = np.hanning(self.size)
        self.normalization = self.size * np.dot(self.window, self.window) * 128**2
        freq = np.fft.fftfreq(self.size, 1/20)  # MHz
        self.bins = [abs(freq - (offset + center)) < 2 for center in (-2, 2)]
        self.reset()

    def reset(self):
        self.on = self.off = 0.
        self.clean_on = self.clean_off = 0.
        self.count = self.clipped = 0

    def observe(self, raw, masters):
        valid = [(t, ch) for t, ch in masters if self.lead <= t and t+128+self.size <= len(raw)]
        # Spread work across the read and bound live FFT cost.
        for index in np.linspace(0, len(valid)-1, min(8, len(valid)), dtype=int):
            t, channel = valid[index]
            pair = np.stack((raw[t+128:t+128+self.size], raw[t-self.lead:t-self.lead+self.size]))
            clipped = np.any((pair == -128) | (pair == 127))
            iq = pair.astype('f4').view('c8').reshape(2, self.size)
            iq -= iq.mean(axis=1, keepdims=True)
            spectrum = np.fft.fft(iq * self.window, axis=1)[:, self.bins[channel]]
            on, off = np.sum(abs(spectrum)**2, axis=1) / self.normalization
            self.on += on
            self.off += off
            if clipped:
                self.clipped += 1
            else:
                self.clean_on += on
                self.clean_off += off
            self.count += 1

    def snapshot(self):
        def level(total):
            return round(10 * math.log10(total / self.count), 1) if self.count and total > 0 else None
        snr = None
        if self.clean_on > self.clean_off > 0:
            snr = round(10 * math.log10((self.clean_on - self.clean_off) / self.clean_off), 1)
        return dict(rssi_dbfs=level(self.on), floor_dbfs=level(self.off), snr_db=snr,
                    bursts=self.count, clipped=self.clipped)
