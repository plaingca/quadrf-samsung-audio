# SPDX-License-Identifier: GPL-2.0-only
"""In-memory native receive decoder for the QuadRF live stream."""
import ctypes as ct
from pathlib import Path

import numpy as np

from . import modem, decode_speaker_blocks as blocks, protocol


class Row(ct.Structure):
    _fields_ = [(key, ct.c_uint8) for key in ('branch', 'block', 'id', 'scale', 'corrected')] + [
        ('data', ct.c_uint8 * 48)]


class Frame(ct.Structure):
    _fields_ = [('sample', ct.c_int), ('match', ct.c_float)] + [
        (key, ct.c_uint8) for key in ('channel', 'master', 'blocks', 'kept')] + [
        ('info', ct.c_uint8 * 21), ('rows', Row * 40)]

    @property
    def information(self):
        return int.from_bytes(bytes(self.info[:16 if self.master else 21]), 'big') >> 4


class NativeDecoder:
    def __init__(self, offset, library=None):
        self.lib = ct.CDLL(str(library or Path(__file__).with_name('live_demod.so')))
        if not hasattr(self.lib, 'swa_frame_size') or self.lib.swa_frame_size() != ct.sizeof(Frame):
            raise RuntimeError('Native frame layout mismatch. Rebuild or reinstall the receiver package.')
        ptr = ct.c_void_p
        self.lib.swa_new.argtypes = [ct.c_double, ptr, ptr, ptr, ct.c_uint64, ct.c_uint64]
        self.lib.swa_new.restype = ptr
        self.lib.swa_decode.argtypes = [ptr, ptr, ct.c_int, ct.POINTER(Frame), ct.c_int]
        self.lib.swa_decode.restype = ct.c_int
        self.lib.swa_free.argtypes = [ptr]
        self.lib.swa_free.restype = None
        self.lib.swa_combine.argtypes = [ptr, ptr, ptr, ptr, ptr, ct.c_int, ptr]
        self.lib.swa_combine.restype = None
        kernel = modem.rrc(.35).astype('f4')
        mask = blocks.whitening(20 * 228)
        self.handle = self.lib.swa_new(offset, kernel.ctypes.data, protocol.ACQUISITION_STATES.ctypes.data,
                                       mask.ctypes.data, protocol.HEADER_COSETS[184], protocol.HEADER_COSETS[224])

    def decode(self, raw):
        if raw.dtype != np.int8 or raw.ndim != 2 or raw.shape[1] != 2 or not raw.flags.c_contiguous:
            raise ValueError('Expected contiguous CS8 pairs')
        if not self.handle:
            raise RuntimeError('Decoder closed')
        cap = len(raw) // 1200 + 2
        output = (Frame * cap)()
        count = self.lib.swa_decode(self.handle, raw.ctypes.data, len(raw), output, cap)
        return output[:count]

    def close(self):
        if self.handle:
            self.lib.swa_free(self.handle)
            self.handle = None

    def combine(self, lanes, weights):
        if lanes.dtype != np.int8 or lanes.ndim != 3 or lanes.shape[0] != 4 or lanes.shape[2] != 2:
            raise ValueError('Expected four CS8 lanes')
        if lanes.strides[1:] != (2, 1) or len(weights) != 4:
            raise ValueError('Invalid CS8 strides or beam weights')
        out = np.empty_like(lanes[0])
        w = np.rint(64 * np.stack((weights.real, weights.imag), axis=1)).astype('i2')
        self.lib.swa_combine(*(lane.ctypes.data for lane in lanes), w.ctypes.data, len(out), out.ctypes.data)
        return out
