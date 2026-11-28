# SPDX-License-Identifier: GPL-2.0-only
"""Pulse shaping and preamble detection for the speaker link."""
import numpy as np
from scipy.ndimage import binary_closing

RATE_MSYM = 1.5


def rrc(alpha):
    t = np.arange(-100, 101) * RATE_MSYM / 20
    h = np.empty(len(t))
    for i, u in enumerate(t):
        if abs(u) < 1e-8:
            h[i] = 1 + alpha * (4 / np.pi - 1)
        elif abs(abs(4 * alpha * u) - 1) < 1e-8:
            h[i] = alpha / np.sqrt(2) * (
                (1 + 2 / np.pi) * np.sin(np.pi / (4 * alpha))
                + (1 - 2 / np.pi) * np.cos(np.pi / (4 * alpha)))
        else:
            h[i] = (np.sin(np.pi * u * (1 - alpha))
                    + 4 * alpha * u * np.cos(np.pi * u * (1 + alpha))) / (
                        np.pi * u * (1 - (4 * alpha * u) ** 2))
    return h / np.sqrt(np.sum(h * h))


def unit(d):
    return d / np.maximum(abs(d), 1e-12)


def rolling(values, count):
    sums = np.r_[np.zeros(1, dtype=values.dtype), np.cumsum(values)]
    return sums[count:] - sums[:-count]


def preambles(iq, *, suffix_samples=66000):
    # Cheap lag detector at 5 MS/s. Aliasing is confined to candidate detection;
    # actual demodulation retains the filtered 20-MS/s complex input.
    x = iq[::4]
    lag, window = 20, 50
    if len(x) < lag + window:
        return []
    power = abs(x) ** 2
    cross = rolling((x[:-lag].conj() * x[lag:]).astype("complex128"), window)
    a, b = (
        rolling(power[:-lag].astype(float), window),
        rolling(power[lag:].astype(float), window),
    )
    coherence = abs(cross) / np.sqrt(np.maximum(a * b, 1e-30))
    floor = max(float(np.quantile(power, 0.1)), 1e-12)
    mask = binary_closing(
        (coherence > 0.66) & (a / window > floor * 4), structure=np.ones(6)
    )
    edges = np.diff(np.r_[False, mask, False].astype("i1"))
    candidates = []
    for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
        if end - start < 8:
            continue
        point = (int(start) + window // 2) * 4
        if point >= 700 and point + suffix_samples < len(iq):
            candidates.append(point)
    return candidates
