import time
import threading
import unittest
from unittest.mock import patch

import numpy as np

from samsung_wireless_audio.quadrf_app import ReceiverApp
from samsung_wireless_audio.quadrf_native import Frame
from samsung_wireless_audio.quadrf_spatial import BORESIGHT, XY, SpatialTracker


class SpeakerTracks(unittest.TestCase):
    def test_reply_windows_direction_and_expiry(self):
        hz = 5_156_350_000
        tracker = SpatialTracker(hz)
        lanes = np.zeros((4, 292000, 2), 'i1')
        frames = []
        angles = [(-22, 12), (16, -8), (0, 18)]
        wave = np.exp(2j*np.pi*np.arange(1120)*(-1/20))
        for base in (2000, 182800):
            for kind, delta in enumerate((0, 79210, 81230)):
                f = Frame()
                f.sample, f.channel, f.master = base + delta, 0, kind == 0
                f.info[13] = kind  # MSB-first information bits 110 and 111.
                frames.append(f)
                az, el = np.radians(angles[kind])
                projection = [np.sin(az)*np.cos(el), np.sin(el)]
                phase = XY @ projection * (2*np.pi*hz/299792458) + BORESIGHT
                z = 35 * np.exp(1j*phase[:, None]) * wave
                lanes[:, f.sample:f.sample+1120] = np.rint(np.stack((z.real,z.imag), axis=-1)).astype('i1')
            for delta, ch in ((81000, 0), (81220, 1)):
                f = Frame()
                f.sample, f.channel = base+delta, ch
                frames.append(f)
        result = tracker.update(lanes, sorted(frames, key=lambda f: f.sample), 0)
        sources = result['sources']
        self.assertEqual([(s['kind'], s['checked']) for s in sources], [('master',2),('early',2),('late',2)])
        self.assertEqual([s['tags'] for s in sources], [{}, {'01':2}, {'10':2}])
        for s, (az, el) in zip(sources, angles):
            self.assertEqual((s['direction']['azimuth'], s['direction']['elevation']), (az, el))
            self.assertTrue(all(-13 < power < -10 for power in s['levels']))
        # Separate driver reads cannot provide an anchor for an isolated reply.
        tracker.observe_sources(lanes, [frames[1]], 0)
        self.assertFalse(tracker.source_readings()[1]['fresh'])
        for _ in range(4):
            tracker.observe_sources(lanes, [], 0)
        self.assertFalse(tracker.source_readings())

    def test_tracking_owns_receiver_without_opening_audio(self):
        reported = threading.Event()
        def survey(gain, publish, stopping):
            publish('low', 1, [], 3, .1)
            publish('high', 1, [], 2, .1)
            reported.set()
            while not stopping():
                time.sleep(.01)
        options = dict(band='low', antenna='track', seconds=.5)
        app = ReceiverApp()
        with patch('samsung_wireless_audio.quadrf_app.track_speakers', survey):
            try:
                key = app.start(options, tracking=True)
                self.assertTrue(reported.wait(2))
                self.assertIsNone(app.stream_start(key))
                with self.assertRaises(RuntimeError):
                    app.start(options, live=True)
                app.heartbeat(key, stop=True)
                app.worker.join(2)
                job = app.snapshot()['job']
                self.assertEqual((job['phase'], job['tracking'], job['headers']), ('done', False, 5))
                self.assertEqual(set(job['source_bands']), {'low', 'high'})
            finally:
                app.close()
