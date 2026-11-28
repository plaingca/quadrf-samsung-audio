"""QuadRF port controls with synthetic CS8 and an in-memory HTTP receiver."""
import io
import json
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

import numpy as np
from scipy.io import wavfile

from samsung_wireless_audio import quadrf_receiver as rx
from samsung_wireless_audio import quadrf_beam as beam
from samsung_wireless_audio import reconstruct_speaker_audio as reconstruction
from samsung_wireless_audio.quadrf_app import Handler, ReceiverApp
from test_demodulator import waveform


class QuadRFControls(unittest.TestCase):
    def test_cs8_slots_across_window_edge_to_phone_audio(self):
        iq, _ = waveform(count=4, offset=2)
        raw = np.zeros((695000, 2), dtype='i1')
        for slot in range(7):
            start = 47000 + round(90400.6 * slot)
            raw[start:start+40000] = np.rint(iq[:40000].view('f4').reshape(-1, 2)*24).astype('i1')
        result, clips = rx.decode_capture(raw, 'high', 0, lambda *args: None)
        self.assertEqual((result['headers'], result['blocks']), (7, 56))
        self.assertEqual(result['protocol']['masters'], 7)
        self.assertEqual(result['protocol']['intervals'], 0)  # Same RF channel throughout.
        self.assertEqual(set(clips), set(rx.MIXES))
        for mix, clip in clips.items():
            rate, pcm = wavfile.read(io.BytesIO(clip))
            self.assertEqual((rate, pcm.dtype), (48000, np.int16))
            self.assertEqual(pcm.ndim, 1 if mix == 'mono' else 2)
            self.assertGreater(np.max(abs(pcm)), 0)
            self.assertLessEqual(np.max(abs(pcm)), 26900)
            self.assertAlmostEqual(len(pcm)/rate, result['duration'], delta=2/rate)

    def test_no_audio_for_checked_idle_header(self):
        iq, _ = waveform(count=0, offset=-2)
        raw = np.rint(iq.view('f4').reshape(-1, 2)*24).astype('i1')
        result, clips = rx.decode_capture(raw, 'low', 0, lambda *args: None)
        self.assertEqual((result['headers'], result['blocks'], clips), (1, 0, {}))
        self.assertEqual(result['protocol']['empty'], 1)

    def test_ring_slip_splits_audio_and_repeat_conflict_erases_only_disputed_row(self):
        iq, _ = waveform(count=4, offset=-2)
        raw = np.zeros((650000, 2), dtype='i1')
        for slot in range(6):
            start = 5000 + 90400 * slot + (27000 if slot >= 3 else 0)
            raw[start:start+36000] = np.rint(iq[:36000].view('f4').reshape(-1, 2)*24).astype('i1')
        result, clips = rx.decode_capture(raw, 'low', 0, lambda *args: None)
        self.assertEqual(result['cadence_breaks'], 1)
        self.assertTrue(clips)
        row = dict(row_id=0, scale=8, data_hex='00'*48)
        good = dict(row, row_id=1)
        packets = {0: [row, good], 1: [dict(row, row_id=32, data_hex='11'*48)]}
        with self.assertRaises(ValueError):
            reconstruction.rows_for_slot(packets, 0)
        self.assertEqual(reconstruction.rows_for_slot(packets, 0, erase_disputed=True), [good])

    def test_beam_requires_master_frames_and_reacquires_after_loss(self):
        device = Mock()
        tracker = beam.BeamTracker(device, 0)
        for bits, expected in ((224, False), (184, True)):
            iq, _ = waveform(bits=bits, offset=-2)
            raw = np.zeros((beam.PROBE, 2), dtype='i1')
            for start in (10000, 100400, 190800):
                raw[start:start+36000] = np.rint(iq[:36000].view('f4').reshape(-1, 2)*24).astype('i1')
            device.read.return_value = Mock(error=0, samples=raw)
            self.assertEqual(bool(tracker.measure()), expected)
        device.read_setting.return_value = '0'
        with patch.object(tracker, 'measure', side_effect=[4, 4, 3, 6, 6, 0, 0, 0, 0, 5, 5]):
            self.assertEqual(tracker.step()['state'], 'Locked')
            self.assertEqual(tracker.step()['phases'], [0, 45, 0, 0])
            self.assertEqual(tracker.step()['state'], 'Holding last beam')
            self.assertEqual(tracker.step()['state'], 'Reacquiring')
            self.assertEqual(tracker.step()['state'], 'Locked')
        device.flush_rx.assert_called()

    def test_restores_mask_and_radio_after_failed_read(self):
        device = Mock()
        factory = Mock(return_value=device)
        device.snapshot.return_value = dict(SampleRate=40e6, Frequency=5220e6)
        settings = dict(interleave='true', antennas='15', tone_en='true', autosteer='true')
        device.read_setting.side_effect = settings.__getitem__
        device.get.side_effect = dict(Frequency=5840e6, Bandwidth=20e6, SampleRate=20e6).__getitem__
        device.stop.return_value, device.restore.return_value, device.close.return_value = [], [], []
        with self.assertRaisesRegex(RuntimeError, 'read failed'):
            with rx.receiver('high', 3, factory) as (_, offset):
                self.assertAlmostEqual(offset, -.65)
                raise RuntimeError('read failed')
        factory.assert_called_once_with('driver=mipi', 0)
        device.start.assert_called_once_with(stream_format='CS8')
        device.write_setting.assert_any_call('antennas', '4')
        for key, value in settings.items():
            device.write_setting.assert_any_call(key, value)
        device.close.assert_called_once()

    def test_phone_playback_and_sound_check(self):
        t = np.arange(42478) / 42478
        tone = np.sin(2*np.pi*660*t)
        pcm = np.column_stack((tone, tone, -tone, -tone))
        self.assertEqual(np.max(abs(rx.phone_audio(pcm, 42478, 'mono'))), 0)
        stereo = rx.phone_audio(pcm, 42478, 'first')
        self.assertTrue(np.all(stereo[0] == 0) and np.all(stereo[-1] == 0))
        rate, check = wavfile.read(io.BytesIO(rx.sound_check()))
        self.assertEqual(rate, 48000)
        self.assertTrue(check[:rate, 0].any() and check[rate:, 1].any())
        self.assertFalse(check[:rate, 1].any() or check[rate:, 0].any())

    def test_live_releases_on_stop_or_expired_lease(self):
        def live(band, antenna, seconds, progress, publish, stopping):
            while not stopping():
                time.sleep(.005)
        app = ReceiverApp(live=live)
        for explicit in (True, False):
            token = app.start(dict(band='high', antenna=4, seconds=.5), live=True)
            app.heartbeat(token)
            with self.assertRaises(ValueError):
                app.heartbeat('unknown', stop=True)
            if explicit:
                app.heartbeat(token, stop=True)
            else:
                with app.lock:
                    app.lease = time.monotonic() - 1
            app.worker.join(1)
            self.assertFalse(app.worker.is_alive())
            self.assertFalse(app.snapshot()['job']['live'])
            self.assertEqual(app.snapshot()['job']['phase'], 'done')

    def test_http_capture_contention_origin_and_safari_range(self):
        release = threading.Event()
        tone = rx.sound_check()
        def capture(band, antenna, seconds, progress):
            release.wait(3)
            progress(1, 7, 56)
            return dict(duration=2, peaks=[1], coverage=[1]*4, message='Audio recovered'), {'mix': tone}
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            server.app, server.tone = ReceiverApp(capture), tone
            th = threading.Thread(target=server.serve_forever)
            th.start()
            self.addCleanup(release.set)
            def request(method, path, body=None, **headers):
                connection = HTTPConnection(*server.server_address, timeout=3)
                try:
                    connection.request(method, path, body, headers)
                    response = connection.getresponse()
                    return response.status, response.read(), dict(response.getheaders())
                finally:
                    connection.close()
            try:
                self.assertEqual(request('GET', '/')[0], 200)
                opts = json.dumps(dict(band='low', antenna=1, seconds=.5))
                url, headers = '/api/capture', {'Content-Type': 'application/json'}
                self.assertEqual(request('POST', url, opts, Origin='http://elsewhere', **headers)[0], 403)
                self.assertEqual(request('POST', url, '{}', **headers)[0], 400)
                self.assertEqual(request('POST', url, opts, **headers)[0], 202)
                self.assertEqual(request('POST', url, opts, **headers)[0], 409)
                release.set()
                server.app.worker.join(3)
                status = json.loads(request('GET', '/api/status')[1])
                url = '/audio/' + status['last']['id'] + '/mix.wav'
                code, body, headers = request('GET', url, Range='bytes=0-1')
                self.assertEqual((code, body, headers['Content-Range']), (206, b'RI', f'bytes 0-1/{len(tone)}'))
                self.assertEqual(request('GET', url, Range='bytes=-5')[1], tone[-5:])
                self.assertEqual(request('GET', url, Range='bytes=999999999-')[0], 416)
                self.assertEqual(request('HEAD', url)[2]['Content-Length'], str(len(tone)))
            finally:
                release.set()
                server.shutdown()
                th.join()
