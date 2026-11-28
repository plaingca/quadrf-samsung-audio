# SPDX-License-Identifier: GPL-2.0-only
"""Direction estimates relative to the array face, from checked master bursts."""
import math
import numpy as np

# Geometry and example boresight correction supplied with QuadRF's csi_sweep.c
# and delay_cal.h. This is a nominal correction, not a survey of this unit.
XY = .0455 * np.array([[0, 0], [-math.sqrt(3)/2, .5], [0, 1], [math.sqrt(3)/2, .5]])
BORESIGHT = np.array([0., .497804, -.910468, -1.408272])
PAIR = np.triu_indices(4, 1)


class SpatialTracker:
    def __init__(self, center_hz):
        az, el = np.meshgrid(np.arange(-90, 91, 2), np.arange(-80, 81, 2))
        a, e = np.radians(az.ravel()), np.radians(el.ravel())
        self.angles = np.stack((az.ravel(), el.ravel()), axis=1)
        self.directions = np.stack((np.sin(a)*np.cos(e), np.sin(e), np.cos(a)*np.cos(e)), axis=1)
        phase = self.directions[:, :2] @ XY.T * (2*np.pi*center_hz/299_792_458)
        self.manifold = np.exp(-1j*(phase[:, PAIR[0]]-phase[:, PAIR[1]])).astype('c8')
        self.weights = None
        self.cov = None
        self.misses = self.hits = self.checked = self.lane = 0
        self.window = np.hanning(1024)
        self.freq = np.fft.fftfreq(1024, 1/20e6)

    def direction(self, covariance):
        calibration = np.exp(-1j * BORESIGHT)
        calibrated = covariance * calibration[:, None] * calibration.conj()[None, :]
        pairs = calibrated[PAIR]
        norm = float(np.abs(pairs).sum())
        if norm <= 0:
            return None
        scores = (self.manifold @ pairs.astype('c8')).real / norm
        index = int(np.argmax(scores))
        score = float(scores[index])
        if score < .65:
            return None
        far = self.directions @ self.directions[index] < math.cos(math.radians(32))
        alternate = int(np.argmax(np.where(far, scores, -np.inf)))
        def point(i):
            return dict(azimuth=int(self.angles[i, 0]), elevation=int(self.angles[i, 1]))
        ambiguous = scores[alternate] >= score - .055
        return dict(**point(index), fit=round(score, 3), alternate=point(alternate) if ambiguous else None)

    def update(self, lanes, frames, offset):
        masters = [f for f in frames if f.master and f.sample >= 0 and f.sample+1152 <= lanes.shape[1]]
        self.checked += len(masters)
        cov = np.zeros((4, 4), 'c16')
        for f in masters[::max(1, len(masters)//10)]:
            raw = lanes[:, f.sample+96:f.sample+1120].astype('f4')
            iq = raw[..., 0] + 1j*raw[..., 1]
            spectrum = np.fft.fft(iq*self.window, axis=1)
            carrier = (offset + (-2 if f.channel == 0 else 2))*1e6
            use = abs(abs(self.freq-carrier)-1e6) < .75e6
            x = spectrum[:, use]
            cov += x @ x.conj().T
        power = cov.diagonal().real
        if len(masters) < 2 or power.min() <= 0:
            self.hits = 0
            self.misses += 1
            if self.misses >= 3:
                self.weights = self.cov = None
                self.lane = (self.lane+1) % 4
            return dict(state='Searching' if self.weights is None else 'Holding last beam',
                        checked=self.checked, masters=len(masters), measured=False)
        cov /= power.sum()
        self.cov = cov if self.cov is None else .65*self.cov + .35*cov
        power = self.cov.diagonal().real
        corr = self.cov / np.sqrt(power[:, None]*power[None, :])
        coherence = float(np.mean(np.abs(corr[PAIR])))
        self.misses = 0
        self.hits += 1
        _, vectors = np.linalg.eigh(self.cov)
        mode = vectors[:, -1]
        candidate = np.exp(-1j*np.angle(mode * mode[0].conj()))
        if coherence < .4:
            self.weights = None
            self.hits = 0
        if self.hits >= 2 and coherence >= .4:
            self.weights = candidate
        weight = self.weights
        gain = None if weight is None else 10*math.log10(max(1e-8, (weight @ self.cov @ weight.conj()).real))
        # RMS of each unclipped input, independent of the estimated combining gain.
        samples = lanes[:, ::257].astype('f4')/128
        levels = 10*np.log10(np.maximum(1e-12, np.mean(np.sum(samples**2, axis=2), axis=1)))
        return dict(state='Tracking' if weight is not None else 'Acquiring', measured=True,
                    checked=self.checked, masters=len(masters), coherence=round(coherence, 3),
                    gain_db=None if gain is None else round(gain, 2),
                    phases=None if weight is None else np.round(np.degrees(np.angle(weight)) % 360, 1).tolist(),
                    levels=[round(float(v), 1) for v in levels],
                    direction=self.direction(self.cov) if coherence >= .4 else None)
