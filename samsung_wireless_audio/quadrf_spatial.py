# SPDX-License-Identifier: GPL-2.0-only
"""Direction estimates from checked master and scheduled reply bursts."""
import math
import numpy as np
from .quadrf_protocol import REPLY_OFFSETS_US, REPLY_TOLERANCE_US, SAMPLES_PER_US, field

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
        self.source_history = {}
        self.fft_scale = 1024 * np.dot(self.window, self.window) * 128**2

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

    def covariance(self, lanes, frames, offset):
        cov = np.zeros((4, 4), 'c16')
        sampled = frames[::max(1, (len(frames)+7)//8)]
        for f in sampled:
            raw = lanes[:, f.sample+96:f.sample+1120].astype('f4')
            iq = raw[..., 0] + 1j*raw[..., 1]
            spectrum = np.fft.fft(iq*self.window, axis=1)
            carrier = (offset + (-2 if f.channel == 0 else 2))*1e6
            use = abs(abs(self.freq-carrier)-1e6) < .75e6
            x = spectrum[:, use]
            cov += x @ x.conj().T
        return cov / (self.fft_scale * max(1, len(sampled)))

    def observe_sources(self, lanes, frames, offset):
        # Only associate frames in the same driver read. No interpolation across gaps.
        groups = {'master': [], 'early': [], 'late': []}
        last = {}
        for f in frames:
            if f.sample < 0 or f.sample+1152 > lanes.shape[1]:
                continue
            if f.master:
                groups['master'].append(f)
                last[f.channel] = f.sample
            elif f.channel in last:
                delay = (f.sample-last[f.channel]) / SAMPLES_PER_US
                for name, center in zip(('early', 'late'), REPLY_OFFSETS_US):
                    if abs(delay-center) <= REPLY_TOLERANCE_US:
                        groups[name].append(f)
                        break
        master_cov = np.zeros((4, 4), 'c16')
        for name, group in groups.items():
            old = self.source_history.get(name)
            if not group:
                if old:
                    old['misses'] += 1
                continue
            cov = self.covariance(lanes, group, offset)
            if name == 'master':
                master_cov = cov
            if cov.diagonal().real.min() <= 0:
                if old:
                    old['misses'] += 1
                continue
            continuous = old is not None and old['misses'] < 5
            if continuous:
                cov = .65*old['cov'] + .35*cov
            tags = dict(old['tags']) if continuous else {}
            if name != 'master':
                for f in group:
                    tag = f'{field(f.information, 164, 110, 112):02b}'
                    tags[tag] = tags.get(tag, 0) + 1
            self.source_history[name] = dict(cov=cov, count=len(group)+(old['count'] if old else 0),
                                             misses=0, tags=tags,
                                             observations=len(group)+(old['observations'] if continuous else 0))
        return groups['master'], master_cov

    def source_readings(self, survey=False):
        sources = []
        for name in ('master', 'early', 'late'):
            s = self.source_history.get(name)
            if not s or s['observations'] < 2 or (s['misses'] >= 5 and not survey):
                continue
            cov = s['cov']
            power = cov.diagonal().real
            coherence = float(np.mean(np.abs((cov / np.sqrt(power[:, None]*power[None, :]))[PAIR])))
            sources.append(dict(kind=name, checked=s['count'], fresh=s['misses']==0, tags=dict(s['tags']),
                                direction=self.direction(cov) if coherence >= .4 else None,
                                coherence=round(coherence, 2),
                                levels=np.round(10*np.log10(power), 1).tolist()))
        return sources

    def update(self, lanes, frames, offset):
        masters, cov = self.observe_sources(lanes, frames, offset)
        self.checked += len(masters)
        sources = self.source_readings()
        power = cov.diagonal().real
        if len(masters) < 2 or power.min() <= 0:
            self.hits = 0
            self.misses += 1
            if self.misses >= 3:
                self.weights = self.cov = None
                self.lane = (self.lane+1) % 4
            return dict(state='Searching' if self.weights is None else 'Holding last beam',
                        checked=self.checked, masters=len(masters), measured=False, sources=sources)
        cov = cov / power.sum()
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
        return dict(state='Tracking' if weight is not None else 'Acquiring', measured=True, sources=sources,
                    checked=self.checked, masters=len(masters), coherence=round(coherence, 3),
                    gain_db=None if gain is None else round(gain, 2),
                    phases=None if weight is None else np.round(np.degrees(np.angle(weight)) % 360, 1).tolist(),
                    levels=[round(float(v), 1) for v in levels],
                    direction=self.direction(self.cov) if coherence >= .4 else None)
