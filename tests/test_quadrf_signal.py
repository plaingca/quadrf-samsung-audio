import unittest
import numpy as np

from samsung_wireless_audio.quadrf_signal import LinkPower


class SignalTests(unittest.TestCase):
    def test_inband_units_gain_and_out_of_band_rejection(self):
        t = 2000
        k = np.arange(4000) * 2j*np.pi/512
        for channel, sign in ((0, -1), (1, 1)):
            for gain in (1, 2):
                iq = gain * 8*np.exp(sign*64*k) + 26*np.exp(-sign*60*k)
                iq[t:t+700] += gain * 32*np.exp(sign*32*k[t:t+700])
                raw = np.rint(np.stack((iq.real, iq.imag), axis=1)).astype('i1')
                meter = LinkPower(0)
                meter.observe(raw, [(t, channel)])
                s = meter.snapshot()
                self.assertEqual((s['bursts'], s['clipped']), (1, 0))
                self.assertAlmostEqual(s['snr_db'], 12.04, delta=.25)
                self.assertAlmostEqual(s['floor_dbfs'], 20*np.log10(gain*8/128), delta=.25)
                self.assertAlmostEqual(s['rssi_dbfs'], 10*np.log10(17*(gain*8/128)**2), delta=.25)
                meter.reset()
                self.assertIsNone(meter.snapshot()['snr_db'])

    def test_missing_edges_zero_floor_and_clipping(self):
        raw = np.zeros((4800, 2), 'i1')
        meter = LinkPower(0)
        meter.observe(raw, [(995, 0), (4600, 1)])
        self.assertEqual(meter.snapshot()['bursts'], 0)
        raw[2200] = 50
        meter.observe(raw, [(2000, 0)])
        self.assertIsNone(meter.snapshot()['snr_db'])
        raw[2200] = 127
        raw[800] = 8
        meter.reset()
        meter.observe(raw, [(2000, 0)])
        self.assertEqual(meter.snapshot()['clipped'], 1)
        self.assertIsNone(meter.snapshot()['snr_db'])
