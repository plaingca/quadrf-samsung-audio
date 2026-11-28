# SPDX-License-Identifier: GPL-2.0-only
"""Small receive-only SoapySDR C-API adapter; Python/SWIG bindings are not required."""
import ctypes as C
import ctypes.util
import math
import time
from dataclasses import dataclass

import numpy as np

RX = 1
TIMEOUT, OVERFLOW = -1, -4
HAS_TIME, END_ABRUPT = 4, 8


@dataclass
class ReadResult:
    samples: np.ndarray
    flags: int = 0
    time_ns: int | None = None
    error: int = 0


class SoapyError(RuntimeError):
    pass


class SoapyDevice:
    """One exclusive RX channel. Never opens a TX stream or calls writeStream."""
    def __init__(self, arguments, channel=0, library=None):
        self.channel = channel
        self.stream_format = 'CF32'
        self.device = self.stream = None
        self.active = False
        name = library or ctypes.util.find_library('SoapySDR')
        if not name:
            raise SoapyError('libSoapySDR not found; install SoapySDR and the device plugin')
        self.lib = C.CDLL(name)
        p, i, z, d, ll = C.c_void_p, C.c_int, C.c_size_t, C.c_double, C.c_longlong
        signatures = {
            'lastStatus': (i, []), 'lastError': (C.c_char_p, []),
            'makeStrArgs': (p, [C.c_char_p]), 'unmake': (i, [p]),
            'getDriverKey': (p, [p]),
            'hasGainMode': (C.c_bool, [p, i, z]),
            'getGainMode': (C.c_bool, [p, i, z]),
            'setGainMode': (i, [p, i, z, C.c_bool]),
            'setupStream': (p, [p, i, C.c_char_p, C.POINTER(z), z, p]),
            'getStreamMTU': (z, [p, p]),
            'activateStream': (i, [p, p, i, ll, z]),
            'deactivateStream': (i, [p, p, i, ll]),
            'closeStream': (i, [p, p]),
            'readStream': (i, [p, p, C.POINTER(p), z, C.POINTER(i), C.POINTER(ll), C.c_long]),
            'readChannelSetting': (p, [p, i, z, C.c_char_p]),
            'writeChannelSetting': (i, [p, i, z, C.c_char_p, C.c_char_p]),
        }
        for field in ('SampleRate', 'Frequency', 'Bandwidth', 'Gain'):
            signatures['get' + field] = (d, [p, i, z])
            signatures['set' + field] = (i, [p, i, z, d] + ([p] if field == 'Frequency' else []))
        for field in ('get', 'set'):
            signatures[field + 'Antenna'] = (p if field == 'get' else i,
                                            [p, i, z] + ([C.c_char_p] if field == 'set' else []))
        for name, (result, arguments_types) in signatures.items():
            function = getattr(self.lib, 'SoapySDRDevice_' + name)
            function.restype, function.argtypes = result, arguments_types
        self.lib.SoapySDR_free.argtypes = [p]
        self.lib.SoapySDR_free.restype = None
        self.device = self.lib.SoapySDRDevice_makeStrArgs(arguments.encode())
        if not self.device:
            raise SoapyError(self._error())

    def _error(self):
        return (self.lib.SoapySDRDevice_lastError() or b'Unknown Soapy error').decode(errors='replace')

    def _call(self, name, *args):
        result = getattr(self.lib, 'SoapySDRDevice_' + name)(*args)
        if self.lib.SoapySDRDevice_lastStatus() != 0:
            raise SoapyError(f'{name}: {self._error()}')
        return result

    @property
    def driver(self):
        return self._string(self._call('getDriverKey', self.device))

    def _string(self, pointer):
        try:
            return C.string_at(pointer).decode() if pointer else ''
        finally:
            self.lib.SoapySDR_free(pointer)

    def get(self, name):
        result = self._call('get' + name, self.device, RX, self.channel)
        return self._string(result) if name == 'Antenna' else result

    def set(self, name, value):
        extra = (None,) if name == 'Frequency' else ()
        return self._call('set' + name, self.device, RX, self.channel, value, *extra)

    def snapshot(self):
        state = {name: self.get(name) for name in ('SampleRate', 'Frequency', 'Bandwidth', 'Gain')}
        state['Antenna'] = self.get('Antenna')
        if self._call('hasGainMode', self.device, RX, self.channel):
            state['GainMode'] = bool(self.get('GainMode'))
        return state

    def read_setting(self, key):
        return self._string(self._call('readChannelSetting', self.device, RX, self.channel, key.encode()))

    def write_setting(self, key, value):
        self._call('writeChannelSetting', self.device, RX, self.channel, key.encode(), value.encode())

    def restore(self, saved, changed):
        """Restore only settings changed by this source, checking quantized readback."""
        errors = []
        for name in ('SampleRate', 'Frequency', 'Bandwidth', 'Gain', 'GainMode'):
            if name not in changed or name not in saved:
                continue
            try:
                requested = saved[name]
                for _ in range(3):
                    self.set(name, requested)
                    actual = self.get(name)
                    if abs(float(actual) - float(saved[name])) <= (0.1 if name != 'GainMode' else 0):
                        break
                    if name == 'GainMode':
                        break
                    requested += saved[name] - actual
                else:
                    raise SoapyError(f'{name} readback {actual} differs from saved {saved[name]}')
                if name == 'GainMode' and bool(actual) != bool(saved[name]):
                    raise SoapyError('GainMode restoration failed')
            except Exception as exc:
                errors.append(str(exc))
        return errors

    def start(self, stream_args=None, *, stream_format='CF32', channels=None):
        if self.stream:
            raise SoapyError('Stream already opened')
        if stream_format not in ('CS8', 'CF32'):
            raise ValueError('Unsupported receive format')
        self.stream_format = stream_format
        # Empty stream kwargs by default. Keys/values are kept alive for setupStream.
        class Kwargs(C.Structure):
            _fields_ = [('size', C.c_size_t), ('keys', C.POINTER(C.c_char_p)), ('vals', C.POINTER(C.c_char_p))]
        pairs = stream_args or {}
        keys = (C.c_char_p * len(pairs))(*(k.encode() for k in pairs))
        vals = (C.c_char_p * len(pairs))(*(str(v).encode() for v in pairs.values()))
        kwargs = Kwargs(len(pairs), keys, vals)
        indices = tuple(channels) if channels is not None else (self.channel,)
        self.lanes = len(indices)
        channel_list = (C.c_size_t * self.lanes)(*indices)
        self.stream = self._call('setupStream', self.device, RX, stream_format.encode(), channel_list, self.lanes, C.byref(kwargs))
        if not self.stream:
            raise SoapyError('RX setupStream returned no stream')
        self.mtu = int(self._call('getStreamMTU', self.device, self.stream))
        self.activate()

    def activate(self):
        result = self._call('activateStream', self.device, self.stream, 0, 0, 0)
        if result:
            raise SoapyError(f'RX activation returned {result}')
        self.active = True

    def flush_rx(self):
        """QuadRF flushes the CSI ring on activation after a beam change."""
        result = self._call('deactivateStream', self.device, self.stream, 0, 0)
        if result:
            raise SoapyError(f'RX deactivate returned {result}')
        self.active = False
        self.activate()

    def read(self, count, timeout_us=100_000):
        shape = (self.lanes, count, 2) if self.stream_format == 'CS8' else (self.lanes, count)
        samples = np.empty(shape, dtype=np.int8 if self.stream_format == 'CS8' else np.complex64)
        pointers = (C.c_void_p * self.lanes)(*(lane.ctypes.data for lane in samples))
        flags, timestamp = C.c_int(), C.c_longlong()
        got = self._call('readStream', self.device, self.stream, pointers, count,
                         C.byref(flags), C.byref(timestamp), timeout_us)
        if got > count:
            raise SoapyError('Driver returned more samples than the supplied buffer')
        received = samples[:, :max(0, got)]
        return ReadResult(received[0] if self.lanes == 1 else received, flags.value,
                          timestamp.value if flags.value & HAS_TIME else None, min(got, 0))

    def stop(self):
        errors = []
        if self.stream:
            if self.active:
                try:
                    result = self._call('deactivateStream', self.device, self.stream, 0, 0)
                    if result:
                        errors.append(f'RX deactivate returned {result}')
                except Exception as exc:
                    errors.append(str(exc))
                self.active = False
            try:
                self._call('closeStream', self.device, self.stream)
            except Exception as exc:
                errors.append(str(exc))
            self.stream = None
        return errors

    def close(self):
        errors = self.stop()
        if self.device:
            try:
                self._call('unmake', self.device)
            except Exception as exc:
                errors.append(str(exc))
            self.device = None
        return errors


def capture(device, sink, *, rate, samples, wall_seconds, block_size=262144):
    """Drain RX promptly; preserve observed discontinuities as segment boundaries.

    sink accepts (array, segment, sample_index). Data can be persisted or passed
    to another bounded queue. DSP must not block this drain at high input rates.
    """
    if (not math.isfinite(rate) or rate <= 0 or samples <= 0 or wall_seconds <= 0
            or not math.isfinite(wall_seconds) or not 1 <= block_size <= 4_194_304):
        raise ValueError('Positive finite rate, sample/time bounds and a bounded block size required')
    stats = dict(samples=0, reads=0, timeouts=0, overflows=0, abrupt_ends=0,
                 timestamp_gaps=0, timestamped_reads=0, segments=0, wall_limit_reached=False,
                 overflows_before_first_sample=0, overflows_after_first_sample=0)
    started = time.monotonic()
    segment, expected_time, reset = 0, None, False
    while stats['samples'] < samples:
        remaining = wall_seconds - (time.monotonic() - started)
        if remaining <= 0:
            stats['wall_limit_reached'] = True
            break
        result = device.read(min(block_size, samples - stats['samples']),
                             timeout_us=max(1, min(100_000, int(remaining * 1e6))))
        if result.error:
            if result.error == TIMEOUT:
                stats['timeouts'] += 1
                # No claim that an un-timestamped stream remained contiguous.
                reset = True
                continue
            if result.error == OVERFLOW:
                stats['overflows'] += 1
                stats['overflows_after_first_sample' if stats['samples'] else 'overflows_before_first_sample'] += 1
                reset = True
                continue
            raise SoapyError(f'RX readStream failed with code {result.error}')
        if not len(result.samples):
            stats['timeouts'] += 1
            reset = True
            continue
        if not np.isfinite(result.samples).all():
            raise SoapyError('Nonfinite CF32 samples from driver')
        if result.time_ns is not None:
            stats['timestamped_reads'] += 1
            if expected_time is not None and abs(result.time_ns - expected_time) > 2e9 / rate:
                stats['timestamp_gaps'] += 1
                reset = True
            expected_time = result.time_ns + len(result.samples) * 1e9 / rate
        else:
            expected_time = None
            # Untimestamped read boundaries are unqualified: decode them separately.
            if stats['reads']:
                reset = True
        if reset:
            segment += 1
            reset = False
        if not stats['reads'] or segment != last_segment:
            stats['segments'] += 1
        last_segment = segment
        sink(result.samples, segment, stats['samples'])
        stats['reads'] += 1
        stats['samples'] += len(result.samples)
        if result.flags & END_ABRUPT:
            stats['abrupt_ends'] += 1
            reset = True
    stats['wall_seconds'] = time.monotonic() - started
    stats['requested_samples'] = samples
    stats['complete'] = stats['samples'] == samples
    stats['continuity_qualified'] = False
    return stats
