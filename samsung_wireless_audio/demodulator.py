# SPDX-License-Identifier: GPL-2.0-only
"""Preamble-driven DQPSK acquisition without private waveform/header calibration."""
from collections import Counter
from itertools import product
import numpy as np
from scipy.signal import fftconvolve, oaconvolve
from . import modem
from . import decode_speaker_blocks as blocks
from . import protocol
from .modem import preambles

RATE = 20_000_000
SPS = RATE / 1_500_000


def interpolate(values, times):
    index = times.astype(int)
    fraction = times - index
    return values[index] * (1 - fraction) + values[index + 1] * fraction


def observations(filtered, origin, count, phase):
    sampled = interpolate(filtered, origin + np.arange(count + 1) * SPS)
    differential = sampled[1:] * sampled[:-1].conj() * np.exp(-1j * phase)
    states = np.floor((np.angle(differential) + np.pi) / (np.pi / 2)).astype(int) % 4
    return states.astype('u1'), differential


def acquire_branch(filtered, rough_origin, candidates=8, fast=False):
    origins = np.arange(max(1, rough_origin - 260), rough_origin + 260, 0.5)
    origins = origins[origins + 45 * SPS + 1 < len(filtered)]
    if not len(origins):
        return []
    expected = np.exp(1j * (-3 * np.pi / 4 + protocol.ACQUISITION_STATES * np.pi / 2))
    if fast:
        # At 40/3 samples/symbol, symbols three apart reuse the same
        # fractional sampling grid 80 half-samples later.
        cross = np.zeros(len(origins), dtype='c16')
        for lane in range(3):
            taps = expected[lane::3].conj()
            n = len(origins) + (len(taps) - 1) * 80
            times = origins[0] + .5 * np.arange(n) + (lane + 1) * SPS
            differential = modem.unit(interpolate(filtered, times + SPS) * interpolate(filtered, times).conj())
            for j, tap in enumerate(taps):
                cross += tap * differential[j*80:j*80+len(origins)]
        cross /= len(expected)
    else:
        times = origins[:, None] + np.arange(1, 46)[None, :] * SPS
        sampled = interpolate(filtered, times)
        dd = sampled[:, 1:] * sampled[:, :-1].conj()
        cross = np.mean(modem.unit(dd) * expected.conj(), axis=1)
    scores = abs(cross)
    options = []
    for i in np.argsort(scores)[::-1]:
        if scores[i] < 0.70:
            break
        if any(abs(origins[i] - old[1]) < 1.0 for old in options):
            continue
        # dd above corresponds to states 1..44, while observations starts at 0.
        origin, phase = float(origins[i]), float(np.angle(cross[i]))
        if origin + 102 * SPS + 1 >= len(filtered):
            continue
        states, _ = observations(filtered, origin, 102, phase)
        options.append((float(scores[i]), origin, phase, states))
        if len(options) >= candidates:
            break
    return options


def mix_down(iq, frequency):
    # Small oscillator tiles avoid an expensive complex exponential per ADC sample.
    stride = 256
    tile = np.exp(-1j * frequency * np.arange(stride))
    starts = np.exp(-1j * frequency * np.arange(0, len(iq), stride))
    phase = (starts[:, None] * tile).ravel()[:len(iq)].astype('c8')
    return iq * phase


class Demodulator:
    """20-MS/s pair-centered I/Q -> checked master/reply headers and audio rows.

    channel_offsets are MHz relative to the supplied I/Q center. No device access.
    """
    def __init__(self, channel_offsets=(-2, 2), soft=False, *, headers_only=False, fast=False):
        self.channel_offsets = tuple(channel_offsets)
        self.soft = soft
        self.headers_only = headers_only
        self.fast = fast
        self.kernel = modem.rrc(.35).astype('f4')
        self.mask = blocks.whitening(20 * 228)
        self.stats = Counter()

    def candidate(self, iq, point, channel):
        source_start = max(0, point - 600)
        x = iq[source_start:min(point + 65_000, len(iq))]
        rough = point - source_start
        if len(x) < 2300:
            return None
        offset = self.channel_offsets[channel]
        t = np.arange(min(2400, len(x)))
        base = x[:len(t)] * np.exp(-2j * np.pi * offset * t / 20)
        # 4-us repeated acquisition, evaluated before the changing header.
        a = max(0, rough + 40)
        omega = float(np.angle(np.vdot(base[a:a + 200], base[a + 80:a + 280])) / 80)
        filtered_prefix, frequencies, options = [], [], []
        for carrier in (-1, 1):
            frequency = 2 * np.pi * (offset + carrier) / 20 + omega
            prefix = fftconvolve(x[:len(t)] * np.exp(-1j * frequency * t), self.kernel, mode='same')
            filtered_prefix.append(prefix)
            frequencies.append(frequency)
            options.append(acquire_branch(prefix, rough, fast=self.fast))
        if not all(options):
            return None
        chosen = None
        pairs = sorted(product(*options), key=lambda pair: -(pair[0][0] + pair[1][0]))
        for repair, limit in ((False, 64), (True, 9)):
            for low, high in pairs[:limit]:
                for bits in (protocol.MASTER_BITS, protocol.REPLY_BITS):
                    header = protocol.header_from_states(low[3], high[3], bits, repair=repair)
                    if header is not None:
                        chosen = low, high, header
                        break
                if chosen:
                    break
            if chosen:
                break
        if chosen is None:
            self.stats['header_failures'] += 1
            return None
        low, high, header = chosen
        self.stats['headers_checked'] += 1
        self.stats[header.kind + '_headers'] += 1
        self.stats['header_bits_repaired'] += len(header.corrected_bits)
        rows = []
        count = header.block_count
        if header.kind == 'master' and count == 0:
            self.stats['empty_headers_checked'] += 1
        if count is not None and 1 <= count <= 20:
            self.stats['payload_headers_checked'] += 1
            branches = () if self.headers_only else zip(('low', 'high'), (low, high), frequencies)
            for branch, option, frequency in branches:
                _, origin, phase, _ = option
                if self.fast:
                    last = int(option[1] + (94 + count * 228) * SPS) + len(self.kernel)
                    filtered = oaconvolve(mix_down(x[:last], frequency), self.kernel, mode='same')
                else:
                    filtered = fftconvolve(x * np.exp(-1j * frequency * np.arange(len(x))), self.kernel, mode='same')
                available = min(91 + 228 * count, int((len(filtered) - origin - 2) / SPS) - 1)
                physical, dd = observations(filtered, origin, available, phase)
                for block in range(count):
                    start, end = 91 + block * 228, 91 + (block + 1) * 228
                    if end > len(physical):
                        self.stats['truncated_blocks'] += 1
                        continue
                    dibits = blocks.BODY_MAP[physical[start:end]] ^ self.mask[start - 91:end - 91]
                    octets = (dibits[::4] << 6) | (dibits[1::4] << 4) | (dibits[2::4] << 2) | dibits[3::4]
                    word = int.from_bytes(octets.tobytes(), 'big')
                    if self.soft:
                        confidence = np.stack([abs(dd[start:end].imag), abs(dd[start:end].real)], axis=1).ravel()
                        decoded, failure = blocks.decode_soft_word(word, confidence)
                    else:
                        decoded, failure = blocks.decode_word(word)
                    if failure:
                        self.stats[failure] += 1
                    else:
                        self.stats['accepted_blocks'] += 1
                        self.stats['repaired_blocks'] += int(decoded['corrected'] > 0)
                        rows.append(dict(branch=branch, block=block, **decoded))
        elif count is not None and count > 20:
            self.stats['unsupported_block_counts'] += 1
        return dict(sample=source_start + (low[1] + high[1]) / 2, channel=channel,
                    rows=rows, blocks=count, preamble_match=min(low[0], high[0]), header=header.record())

    def decode(self, iq):
        iq = np.asarray(iq)
        if iq.ndim != 1 or iq.dtype.kind != 'c' or not np.isfinite(iq).all():
            raise ValueError('Finite one-dimensional complex I/Q required')
        packets = []
        for point in preambles(iq, suffix_samples=2600):
            self.stats['preamble_candidates'] += 1
            for channel in range(len(self.channel_offsets)):
                packet = self.candidate(iq, point, channel)
                if packet:
                    packets.append(packet)
                    break
        return sorted(packets, key=lambda packet: packet['sample'])
