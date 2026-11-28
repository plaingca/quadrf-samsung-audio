# SPDX-License-Identifier: GPL-2.0-only
"""QuadRF receive windows and phone playback derived from checked Q990F rows."""
import contextlib
import io
import json
import tempfile
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly

from . import reconstruct_speaker_audio as audio
from .demodulator import Demodulator, RATE
from .quadrf_beam import BeamTracker, PHASES
from .quadrf_protocol import ProtocolAnalysis
from .quadrf_signal import LinkPower
from .reconstruct_speaker_audio import live_conceal
from .soapy import SoapyDevice, END_ABRUPT

MIDPOINT = {'low': 5_156_350_000, 'high': 5_839_350_000}
OUTPUT_RATE = 48_000
MIXES = ('mix', 'first', 'second', 'mono')


@contextlib.contextmanager
def receiver(band, antenna, device_factory=SoapyDevice, *, gain=None, array=False):
    """Use the FPGA's summed-channel RX stream, optionally selecting one element."""
    device = device_factory('driver=mipi', 0)
    saved, settings, changed = {}, {}, set()
    try:
        saved = device.snapshot()
        tracking = antenna == 'track'
        for key in ('interleave', 'antennas', 'tone_en', 'autosteer') + (PHASES if tracking else ()):
            settings[key] = device.read_setting(key)
            if not settings[key]:
                raise RuntimeError(f'QuadRF could not read RX setting {key}')
        center = MIDPOINT[band]
        if tracking:
            changed.update((*PHASES, 'autosteer'))
        if gain is not None:
            if saved.get('GainMode'):
                changed.add('GainMode')
                device.set('GainMode', False)
            changed.add('Gain')
            device.set('Gain', gain)
        for key, value in (('autosteer', 'false'), ('tone_en', 'false'),
                           ('antennas', '15' if tracking else str(1 << (antenna - 1)))):
            if settings[key] != value:
                changed.add(key)
                device.write_setting(key, value)
        for key, value in (('Frequency', center), ('SampleRate', RATE)):
            if saved[key] != value:
                changed.add(key)
                device.set(key, value)
        # Single-channel setup switches the FPGA out of interleave mode.
        changed.add('interleave')
        if array:
            for key in PHASES:
                device.write_setting(key, '0')
            device.start(stream_format='CS8', channels=(0, 1, 2, 3))
        else:
            device.start(stream_format='CS8')
        actual = device.get('Frequency')
        bandwidth = device.get('Bandwidth')
        if abs(device.get('SampleRate') - RATE) > 100:
            raise RuntimeError('QuadRF could not select the 20 MS/s receive rate')
        if abs(center - actual) + 4e6 > min(bandwidth / 2, RATE * .475):
            raise RuntimeError('RF pair outside the receive passband. Select 20 or 40 MHz RX bandwidth in QuadRF.')
        yield device, (center - actual) / 1e6
    finally:
        errors = device.stop()
        if 'p1' in changed:
            try:
                device.write_setting('autosteer', 'false')
            except Exception as exc:
                errors.append(str(exc))
        errors.extend(device.restore(saved, changed))
        for key in (*PHASES, 'interleave', 'antennas', 'tone_en', 'autosteer'):
            if key in changed:
                try:
                    device.write_setting(key, settings[key])
                except Exception as exc:
                    errors.append(str(exc))
        errors.extend(device.close())
        if errors:
            raise RuntimeError('Could not restore QuadRF RX settings: ' + ', '.join(errors))


def resample_phone(pcm, rate):
    if rate == OUTPUT_RATE:
        return pcm.copy()
    ratio = Fraction(OUTPUT_RATE, rate).limit_denominator(1024)
    return resample_poly(pcm, ratio.numerator, ratio.denominator, axis=0)


def phone_audio(pcm, rate, mix):
    """Resample the listening copy to standard PCM, keeping stereo balance."""
    if mix == 'first':
        stereo = pcm[:, :2]
    elif mix == 'second':
        stereo = pcm[:, 2:]
    else:
        stereo = (pcm[:, :2] + pcm[:, 2:]) * .5
        if mix == 'mono':
            stereo = stereo.mean(axis=1, keepdims=True)
    out = resample_phone(stereo, rate)
    peak = float(np.max(np.abs(out)))
    out *= min(16., .82 / max(peak, 1e-12))
    fade = min(240, len(out) // 2)
    if fade:
        ramp = np.linspace(0., 1., fade)[:, None]
        out[:fade] *= ramp
        out[-fade:] *= ramp[::-1]
    return np.rint(out * 32767).astype('<i2')


def wav_bytes(samples):
    stream = io.BytesIO()
    wavfile.write(stream, OUTPUT_RATE, samples)
    return stream.getvalue()


def sound_check():
    t = np.arange(OUTPUT_RATE * 2) / OUTPUT_RATE
    pcm = np.zeros((len(t), 2))
    for channel, hz in enumerate((440, 660)):
        local = t - (.15 + channel * .9)
        window = (local >= 0) & (local < .65)
        phase = local[window]
        pcm[window, channel] = .12 * np.sin(2 * np.pi * hz * phase) * np.sin(np.pi * phase / .65) ** 2
    return wav_bytes(np.rint(pcm * 32767).astype('<i2'))


def render_segments(segments, center, root):
    parts, covered, total = [], np.zeros(4), 0
    cursor = 0
    failure = 'No primary audio samples recovered'
    for index, (origin, rows) in enumerate(segments):
        directory = root / str(index)
        directory.mkdir()
        path = directory / 'rows.jsonl'
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        try:
            packets, timing = audio.assemble([path], center, assign_audio_time=False)
        except ValueError as exc:
            failure = str(exc)
            continue
        frames = timing['total_slots'] * 192
        rate = round(192 * RATE / timing['frame_period_samples'])
        pcm = np.zeros((frames, 4))
        present = np.zeros((frames, 4), dtype=bool)
        for slot in range(timing['total_slots']):
            rows = audio.rows_for_slot(packets, slot, erase_disputed=True)
            section = slice(192 * slot, 192 * (slot + 1))
            for ch in range(4):
                try:
                    values, mask, steps, _, _ = audio.reconstruct_group(rows, 8 * ch)
                except ValueError:
                    # Contradictory primary exponents erase this group in this slot.
                    continue
                pcm[section, ch] = values + np.where(mask & (steps > 16), (steps - 16) / 2, 0)
                present[section, ch] = mask
        valid = present.sum(axis=0)
        if not valid.any():
            continue
        for ch in range(4):
            pcm[:, ch] = live_conceal(pcm[:, ch], present[:, ch])
        part = resample_phone(pcm.astype('f4') / 8388608, rate)
        if not parts:
            first_origin = origin
        else:
            # An off-grid jump has unknown lost time. Preserve observed spacing
            # and separate independently checked timelines with a short mute.
            start = max(cursor + 144, round((origin - first_origin) * OUTPUT_RATE / RATE))
            parts.append(np.zeros((start - cursor, 4), dtype='f4'))
            cursor = start
        fade = min(120, len(part) // 2)
        if fade:
            ramp = np.linspace(0, 1, fade)[:, None]
            part[:fade] *= ramp
            part[-fade:] *= ramp[::-1]
        parts.append(part)
        cursor += len(part)
        total += frames
        covered += valid
    if not parts:
        raise ValueError(failure)
    return np.concatenate(parts), (covered / total).tolist()


@lru_cache(maxsize=4)
def window_decoder(offset):
    return Demodulator(channel_offsets=(-2 + offset, 2 + offset), fast=True)


def decode_window(raw, offset):
    iq = raw.astype('f4').view('c8').reshape(-1) / 128
    iq -= iq.mean()
    return window_decoder(offset).decode(iq)


def windows(raw, offset, pool):
    window = 500_000
    for batch in range(0, len(raw), 3 * window):
        pending = []
        for start in range(batch, min(len(raw), batch + 3 * window), window):
            end = min(start + window, len(raw))
            left = max(0, start - 4096)
            part = raw[left:min(len(raw), end + 66_000)]
            future = pool.submit(decode_window, part, offset) if pool else None
            pending.append((left, start, end, future, part))
        for left, start, end, future, part in pending:
            yield left, start, end, future.result() if future else decode_window(part, offset)


def decode_capture(raw, band, offset, progress, stopping=None, pool=None):
    """Only join packets within one driver read. Supply context at DSP window edges."""
    center = round(MIDPOINT[band] / 1e6)
    headers = blocks = 0
    analysis = ProtocolAnalysis()
    signal = LinkPower(offset)
    with tempfile.TemporaryDirectory(prefix='quadrf-audio-') as work:
        root = Path(work)
        segments = []
        previous = None
        for left, start, end, packets in windows(raw, offset, pool):
            if stopping and stopping():
                return {}, {}
            masters = []
            for packet in packets:
                sample = round(left + packet['sample'])
                if not start <= sample < end:
                    continue
                headers += 1
                header = packet['header']
                if header['kind'] == 'master':
                    masters.append((sample, packet['channel']))
                analysis.observe(sample, packet['channel'], header['kind'] == 'master',
                                 packet['blocks'], int(header['information_hex'], 16),
                                 ((r['row_id'], r['scale']) for r in packet['rows']))
                if packet['rows']:
                    # The CSI ring can slip even inside one untimestamped read.
                    # Keep delayed refinements on their own verified slot grid.
                    delta = 0 if previous is None else sample - previous
                    if previous is None or abs(delta - round(delta / 90400.6) * 90400.6) > 1808:
                        segments.append((sample, []))
                    previous = sample
                for row in packet['rows']:
                    segments[-1][1].append(dict(center=center, start_sample=sample, **row))
                    blocks += 1
            signal.observe(raw, masters)
            progress(end / len(raw), headers, blocks)
        metrics = dict(headers=headers, blocks=blocks, seconds=round(len(raw) / RATE, 3),
                       cadence_breaks=max(0, len(segments) - 1), protocol=analysis.snapshot(),
                       signal=signal.snapshot())
        if not blocks:
            return {**metrics, 'message': ('Link detected. No checked audio rows in this capture.'
                                           if headers else 'No speaker frames detected. Try the other band or antenna.')}, {}
        try:
            pcm, coverage = render_segments(segments, center, root)
        except ValueError as exc:
            return {**metrics, 'message': f'Audio unavailable. {exc}'}, {}
        frames = len(pcm)
        choices = {}
        for mix in MIXES:
            if (mix == 'first' and not any(coverage[:2])) or (mix == 'second' and not any(coverage[2:])):
                continue
            choices[mix] = wav_bytes(phone_audio(pcm, OUTPUT_RATE, mix))
        envelope = np.max(np.abs(pcm), axis=1)
        peaks = [float(part.max()) for part in np.array_split(envelope, min(100, frames))]
        maximum = max(max(peaks), 1e-12)
        return {**metrics, 'message': 'Audio recovered', 'coverage': coverage,
                'duration': frames / OUTPUT_RATE, 'peaks': [round(p / maximum, 3) for p in peaks]}, choices


def capture_clip(band, antenna, seconds, progress, beam_status=None, gain=None, pool=None):
    with receiver(band, antenna, gain=gain) as (device, offset):
        if antenna == 'track':
            tracker = BeamTracker(device, offset)
            for _ in range(3):
                state = tracker.step()
                if beam_status:
                    beam_status(state)
                if tracker.best is not None:
                    break
        read = device.read(round(seconds * RATE), timeout_us=1_000_000)
        if read.error or not len(read.samples):
            raise RuntimeError(f'QuadRF returned no samples (RX status {read.error}).')
    result, clips = decode_capture(read.samples, band, offset, progress, pool=pool)
    result['short_read'] = len(read.samples) < round(seconds * RATE) or bool(read.flags & END_ABRUPT)
    return result, clips
