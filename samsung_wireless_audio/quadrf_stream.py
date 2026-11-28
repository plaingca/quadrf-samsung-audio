# SPDX-License-Identifier: GPL-2.0-only
"""Ordered live PCM on the RF clock, with simultaneous four-element tracking."""
import queue
import threading
import time

import numpy as np

from . import reconstruct_speaker_audio as audio
from .demodulator import RATE
from .quadrf_native import NativeDecoder
from .quadrf_protocol import PERIOD, ProtocolAnalysis
from .quadrf_signal import LinkPower
from .quadrf_receiver import MIDPOINT, receiver
from .quadrf_spatial import SpatialTracker
from .soapy import END_ABRUPT, OVERFLOW, TIMEOUT

AUDIO_RATE = 42478
WINDOW = 2_000_000


SLOT = 192
EDGE_RF = 66_000
CONTEXT_RF = round(5 * PERIOD)


def qualified(left, right):
    """Qualify an untimestamped join using nearby checked alternating masters."""
    a = next(((t, f.channel) for t, f in reversed(left) if f.master), None)
    b = next(((t, f.channel) for t, f in right if f.master), None)
    if a is None or b is None:
        return False
    delta = b[0] - a[0]
    slots = round(delta / PERIOD)
    return (1 <= slots <= 4 and abs(delta - slots*PERIOD) <= 96
            and (a[1] ^ b[1]) == slots % 2)


class Timeline:
    """Render full slots on one audio clock across qualified receive reads."""
    def __init__(self):
        self.anchor = None
        self.cursor = 0
        self.tail = None

    def render(self, frames, base, length):
        return self.render_context([(base+f.sample, f) for f in frames], base, length, False)

    def render_context(self, frames, base, length, joined, carry=False):
        nominal_start = round(base * AUDIO_RATE / RATE)
        count = round((base + length) * AUDIO_RATE / RATE) - nominal_start
        previous = self.anchor if joined else None
        self.anchor = None
        groups = []
        for when, frame in frames:
            if not frame.master:
                continue
            if groups:
                anchor, first, packets = groups[-1]
                slot = round((when-anchor)/PERIOD)
            if not groups or abs(when-anchor-slot*PERIOD) > 1808:
                anchor, packets, slot = when, {}, 0
                first = round(when*AUDIO_RATE/RATE) - nominal_start
                if previous is not None:
                    delta = when-previous[0]
                    steps = round(delta/PERIOD)
                    if abs(delta-steps*PERIOD) <= 1808:
                        first = previous[1] + steps*SLOT - self.cursor
                previous = None
                groups.append((anchor, first, packets))
            packet = packets.setdefault(slot, {})
            for row in frame.rows[:frame.kept]:
                key = row.branch, row.block
                value = dict(row_id=row.id, scale=row.scale, data_hex=bytes(row.data).hex())
                if key not in packet or packet[key] == value:
                    packet[key] = value
                else:
                    packet[key] = None
            if base <= when < base+length:
                self.anchor = when, self.cursor + first + slot*SLOT
        if self.anchor is not None:
            last_rf, last_pcm = self.anchor
            count = last_pcm - self.cursor + round((base+length-last_rf)*AUDIO_RATE/RATE)
        count = max(0, count)
        self.cursor += count
        # Context supplies both neighbors for interpolation across a good read boundary.
        margin = SLOT + 1
        values = np.zeros((count+2*margin, 4), 'f4')
        present = np.zeros(values.shape, bool)
        if carry and self.tail is not None:
            old_values, old_valid = self.tail
            values[:margin+SLOT] = old_values
            present[:margin+SLOT] = old_valid
        for _, first, packets in groups:
            for slot in range(max(packets)+1):
                start = first + slot*SLOT + margin
                lo, hi = max(0, start), min(len(values), start+SLOT)
                if hi <= lo:
                    continue
                rows = audio.rows_for_slot(packets, slot, erase_disputed=True)
                inner = slice(lo-start, hi-start)
                for ch in range(4):
                    try:
                        v, mask, steps, _, _ = audio.reconstruct_group(rows, 8*ch)
                    except ValueError:
                        continue
                    valid = mask[inner]
                    values[lo:hi, ch][valid] = (v[inner][valid] + np.maximum(0, steps[inner][valid]-16)*.5)/8388608
                    present[lo:hi, ch] |= valid
        core = slice(margin, margin+count)
        end = margin+count
        self.tail = values[end-margin:end+SLOT].copy(), present[end-margin:end+SLOT].copy()
        coverage = present[core].mean(axis=0) if count else np.zeros(4)
        concealed = 0
        for ch in range(4):
            good = np.flatnonzero(present[:, ch])
            if len(good) < 2:
                continue
            missing = np.flatnonzero(~present[core, ch]) + margin
            right = np.searchsorted(good, missing)
            eligible = (right > 0) & (right < len(good))
            idx = right[eligible]
            selected = missing[eligible][good[idx]-good[idx-1] <= SLOT+1]
            values[selected, ch] = np.interp(selected, good, values[good, ch])
            audio.interpolate_isolated(values[:, ch], present[:, ch], values[:, ch])
            concealed += len(selected)
        signal = np.clip(values[core]*16, -1, 1)
        pcm = np.rint(signal*32767).astype('<i2')
        return pcm.tobytes(), dict(coverage=coverage.round(3).tolist(),
                                   concealed=round(concealed/max(1, count*4), 3),
                                   peak=round(float(np.max(np.abs(signal), initial=0)), 4))


def checked_rows(frame):
    return {(r.branch, r.block, r.id, r.scale, bytes(r.data)) for r in frame.rows[:frame.kept]}


class WindowAudio:
    def __init__(self, decoder):
        self.decoder = decoder
        self.timeline = Timeline()
        self.analysis = ProtocolAnalysis()
        self.pending = None
        self.history = []
        self.joined = self.carry = False

    def protocol_metrics(self, owned):
        if not self.joined:
            self.analysis.break_timing()
        for sample, f in owned:
            self.analysis.observe(sample, f.channel, f.master, f.blocks, f.information,
                                  ((r.id, r.scale) for r in f.rows[:f.kept]))
        return self.analysis.snapshot()

    def push(self, raw, frames, base, continuous):
        current = [(base+f.sample, f) for f in frames]
        result = None
        if self.pending is not None:
            start, length, tail, prior = self.pending
            adjacent = continuous and start+length == base
            join = adjacent and qualified(prior, current)
            if join:
                # A full 20-block body and acquisition context on both sides.
                bridge = np.concatenate((tail, raw[:EDGE_RF]))
                edge = [(base-len(tail)+f.sample, f) for f in self.decoder.decode(bridge)]
                for when, f in edge:
                    if not base-63_000 <= when < base+1500:
                        continue
                    bucket = prior if when < base else current
                    match = next((i for i, (t, g) in enumerate(bucket)
                                  if abs(t-when) <= 24 and g.channel == f.channel and g.master == f.master), None)
                    if match is None:
                        bucket.append((when, f))
                    else:
                        old = bucket[match][1]
                        # Replace a truncated observation only when its checked rows agree.
                        if (f.blocks == old.blocks and f.kept > old.kept
                                and checked_rows(old) <= checked_rows(f)):
                            bucket[match] = when, f
                prior.sort(key=lambda pair: pair[0])
                current.sort(key=lambda pair: pair[0])
            future = [(t,f) for t,f in current if t < base+CONTEXT_RF] if join else []
            pcm, quality = self.timeline.render_context(self.history+prior+future, start, length, self.joined, self.carry)
            quality['protocol'] = self.protocol_metrics(prior)
            result = start, length, pcm, quality, len(prior), sum(f.kept for _, f in prior)
            self.history = [(t,f) for t,f in prior if t >= base-CONTEXT_RF] if join else []
            self.joined = join
            # Already decoded PCM can outlast the last RF burst in a short tail.
            self.carry = adjacent and not any(f.master for _, f in current)
        self.pending = base, len(raw), raw[-EDGE_RF:].copy(), current
        return result

    def finish(self):
        if self.pending is None:
            return None
        start, length, _, prior = self.pending
        pcm, quality = self.timeline.render_context(self.history+prior, start, length, self.joined, self.carry)
        quality['protocol'] = self.protocol_metrics(prior)
        self.pending, self.history = None, []
        self.joined = self.carry = False
        return start, length, pcm, quality, len(prior), sum(f.kept for _, f in prior)


def track_speakers(gain, publish, stopping):
    """Revisit both RF pairs. Rotate the decode antenna to also hear off-beam replies."""
    trackers = {band: SpatialTracker(center) for band, center in MIDPOINT.items()}
    visit = 0
    while not stopping():
        visit += 1
        for band, tracker in trackers.items():
            if stopping():
                return
            tracker.source_history.clear()
            headers = samples = 0
            with receiver(band, 'track', gain=gain, array=True) as (device, offset):
                decoder = NativeDecoder(offset)
                try:
                    for i in range(8):
                        if stopping():
                            return
                        read = device.read(WINDOW, timeout_us=500_000)
                        if read.error in (OVERFLOW, TIMEOUT):
                            continue
                        if read.error:
                            raise RuntimeError(f'Speaker tracking read failed (RX status {read.error}).')
                        lanes = read.samples
                        frames = decoder.decode(lanes[i % 4])
                        tracker.observe_sources(lanes, frames, offset)
                        samples += lanes.shape[1]
                        headers += len(frames)
                finally:
                    decoder.close()
            if samples == 0:
                raise RuntimeError('QuadRF returned no samples while tracking speakers.')
            publish(band, visit, tracker.source_readings(survey=True), headers, samples / RATE)


def monitor(band, antenna, seconds, progress, publish, stopping, beam_status=None, gain=None):
    array = antenna == 'track'
    pending = queue.Queue(maxsize=3)
    done = threading.Event()
    failures = []
    dropped = faults = 0
    tracker = SpatialTracker(MIDPOINT[band]) if array else None
    headers = blocks = processed = 0
    with receiver(band, antenna, gain=gain, array=array) as (device, offset):
        decoder = NativeDecoder(offset)
        audio_windows = WindowAudio(decoder)
        meter = LinkPower(offset)
        pending_signal = None

        def receive():
            nonlocal dropped, faults
            base = consecutive_errors = 0
            expected_time = None
            break_before = False
            try:
                while not done.is_set() and not stopping():
                    read = device.read(WINDOW, timeout_us=500_000)
                    if read.error in (OVERFLOW, TIMEOUT) and consecutive_errors < 10:
                        faults += 1
                        consecutive_errors += 1
                        break_before = True
                        expected_time = None
                        continue
                    if read.error or not read.samples.size:
                        raise RuntimeError(f'QuadRF live read failed (RX status {read.error}).')
                    consecutive_errors = 0
                    size = read.samples.shape[-2]
                    timed_gap = (expected_time is not None and read.time_ns is not None
                                 and abs(read.time_ns-expected_time) > 2e9/RATE)
                    abrupt = bool(read.flags & END_ABRUPT)
                    short = size != WINDOW
                    if abrupt or short or timed_gap:
                        faults += 1
                    try:
                        pending.put_nowait((base, read.samples, faults, not (break_before or timed_gap or short)))
                    except queue.Full:
                        dropped += 1
                    base += size
                    break_before = abrupt or short
                    expected_time = None if read.time_ns is None else read.time_ns+size*1e9/RATE
            except Exception as exc:
                failures.append(exc)
            finally:
                done.set()

        reader = threading.Thread(target=receive, name='quadrf-rx')
        reader.start()
        end = received_end = 0
        try:
            while not done.is_set() and not stopping():
                try:
                    base, raw, rx_faults, continuous = pending.get(timeout=.2)
                except queue.Empty:
                    continue
                start = time.perf_counter()
                length = raw.shape[-2]
                if tracker:
                    combined = (raw[tracker.lane] if tracker.weights is None
                                else decoder.combine(raw, tracker.weights))
                else:
                    combined = raw
                frames = decoder.decode(combined)
                meter.reset()
                meter.observe(combined, ((f.sample, f.channel) for f in frames if f.master))
                previous_signal, pending_signal = pending_signal, meter.snapshot()
                if tracker:
                    beam = tracker.update(raw, frames, offset)
                    if beam_status:
                        beam_status(beam)
                output = audio_windows.push(combined, frames, base, base == received_end and continuous)
                received_end = base+length
                if output is None:
                    continue
                base, length, pcm, quality, nheaders, nrows = output
                headers += nheaders
                blocks += nrows
                processed += length
                metrics = dict(message='Streaming speaker audio' if any(quality['coverage'])
                               else 'Listening for checked audio', headers=headers, blocks=blocks,
                               seconds=round(processed/RATE, 2), dropped=dropped, rx_faults=rx_faults,
                               decode_ms=round((time.perf_counter()-start)*1000, 1),
                               window_ms=round(length/RATE*1000, 1), signal=previous_signal, **quality)
                # Preserve time for skipped reads while bounding latency after a long outage.
                missing = min(base-end, RATE)
                if missing > 0:
                    publish(metrics, bytes(8*round(missing*AUDIO_RATE/RATE)))
                publish(metrics, pcm)
                end = base+length
        finally:
            done.set()
            reader.join()
            decoder.close()
    if failures:
        raise failures[0]
