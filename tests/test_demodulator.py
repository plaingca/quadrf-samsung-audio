"""Synthetic over-the-air framing: waveform -> acquisition -> checked headers/rows."""
import unittest
import numpy as np
from scipy.signal import upfirdn
from samsung_wireless_audio import protocol, decode_speaker_blocks as blocks
from samsung_wireless_audio.demodulator import Demodulator


def pulse(alpha=.35, sps=40):
    t = np.arange(-8*sps, 8*sps+1) / sps
    h = np.empty(len(t))
    for i, u in enumerate(t):
        if abs(u) < 1e-8:
            h[i] = 1 + alpha * (4 / np.pi - 1)
        elif abs(abs(4 * alpha * u) - 1) < 1e-8:
            h[i] = alpha / np.sqrt(2) * ((1+2/np.pi)*np.sin(np.pi/(4*alpha)) + (1-2/np.pi)*np.cos(np.pi/(4*alpha)))
        else:
            h[i] = (np.sin(np.pi*u*(1-alpha)) + 4*alpha*u*np.cos(np.pi*u*(1+alpha))) / (np.pi*u*(1-(4*alpha*u)**2))
    return h


def waveform(bits=184, count=0, cfo=0, offset=0, info=None):
    if info is None:
        info = (count << 1) if bits == 184 else 0x123456
    header = protocol.encode_header(info, bits)
    serialized = np.array([(header >> i)&1 for i in range(bits-1, -1, -1)]).reshape(-1, 4)
    inverse_header, inverse_body = np.argsort(blocks.HEADER_MAP), np.argsort(blocks.BODY_MAP)
    branches = []
    words = []
    for branch in [0, 1]:
        lanes = serialized[:, 2:] if branch == 0 else serialized[:, :2]
        head_states = inverse_header[(lanes[:, 0] << 1) | lanes[:, 1]]
        states = np.r_[1, protocol.ACQUISITION_STATES, head_states].astype('u1')
        if bits == 184 and count:
            whitening = blocks.whitening(count*228)
            body = []
            for block in range(count):
                data = bytes([branch*16+block])*48
                word = blocks.encode_word(data, branch*16+block, 8)
                words.append((branch, block, data.hex()))
                dibits = np.array([(word >> shift)&3 for shift in range(454, -1, -2)])
                body.extend(inverse_body[dibits ^ whitening[block*228:(block+1)*228]])
            states = np.r_[states, body]
        phases = -3*np.pi/4 + states*np.pi/2
        symbols = np.exp(1j*np.r_[0, np.cumsum(phases)])
        base = upfirdn(pulse(), symbols, up=40, down=3).astype('c8')
        carrier = (-1 if branch == 0 else 1)*1e6 + cfo + offset*1e6
        base *= np.exp(2j*np.pi*carrier*np.arange(len(base))/20e6).astype('c8')
        branches.append(base)
    # Room for the full body and the detector's conservative suffix guard.
    y = np.zeros(100000, dtype='c8')
    y[1600:1600+len(branches[0])] = branches[0] + branches[1]
    return y, words


class WaveformControls(unittest.TestCase):
    def test_master_and_reply_acquire_without_private_calibration(self):
        for bits, cfo in [(184, 42000), (224, -38000)]:
            x, _ = waveform(bits, cfo=cfo)
            d = Demodulator(channel_offsets=(0,))
            packets = d.decode(x)
            self.assertEqual(len(packets), 1, dict(d.stats))
            self.assertEqual(packets[0]['header']['bits'], bits)
            self.assertEqual(packets[0]['rows'], [])
            self.assertGreater(packets[0]['preamble_match'], .9)

    def test_audio_payload_recovers_exact_synthetic_rows_on_both_branches(self):
        x, expected = waveform(184, count=9, cfo=24000, offset=2)
        d = Demodulator()
        packets = d.decode(x)
        self.assertEqual(len(packets), 1, dict(d.stats))
        packet = packets[0]
        self.assertEqual(packet['channel'], 1)
        got = [(0 if r['branch']=='low' else 1, r['block'], r['data_hex']) for r in packet['rows']]
        self.assertEqual(got, expected)

    def test_noise_has_no_checked_frames(self):
        rng = np.random.default_rng(2468)
        x = (rng.normal(size=300000)+1j*rng.normal(size=300000)).astype('c8')
        self.assertEqual(Demodulator().decode(x), [])
