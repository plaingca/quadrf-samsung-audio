"""Offline controls for live decode, RF-time rendering and array bearings."""
import math
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock
import shutil
import subprocess
import tempfile
import unittest

import numpy as np

from samsung_wireless_audio.quadrf_app import Handler, ReceiverApp
from samsung_wireless_audio.quadrf_native import Frame, NativeDecoder
from samsung_wireless_audio.reconstruct_speaker_audio import conceal, reconstruct_group
from samsung_wireless_audio.reconstruct_speaker_audio import live_conceal
from samsung_wireless_audio.quadrf_spatial import BORESIGHT, SpatialTracker, XY
from samsung_wireless_audio.quadrf_stream import AUDIO_RATE, RATE, PERIOD, Timeline, WindowAudio, qualified
from test_demodulator import waveform


class StreamControls(unittest.TestCase):
    def test_silent_rf_keeps_exact_audio_time(self):
        timeline = Timeline()
        base = total = 0
        for n in [1800031, 2000013, 1999961, 2000000]:
            pcm, metrics = timeline.render([], base, n)
            self.assertFalse(any(pcm))
            self.assertEqual(metrics['coverage'], [0]*4)
            base += n
            total += len(pcm)//8
        self.assertEqual(total, round(base*AUDIO_RATE/RATE))

    def test_isolated_phase_erasure_recovers_cubic_without_touching_received_samples(self):
        x = np.arange(100, dtype=float) - 50
        reference = x**3 - 10*x
        for spacing in (2, 4):
            present = np.arange(len(x)) % spacing != 0
            input_values = np.where(present, reference, 0)
            for renderer in (conceal, live_conceal):
                actual = renderer(input_values, present)
                np.testing.assert_array_equal(actual[present], reference[present])
                np.testing.assert_allclose(actual[4:-4], reference[4:-4], atol=1e-8)

    def test_rf_join_requires_nearby_master_timing_and_channel_parity(self):
        def at(t, ch, master=1):
            frame = Frame()
            frame.master, frame.channel = master, ch
            return [(round(t), frame)]
        self.assertTrue(qualified(at(0, 0), at(PERIOD+5, 1)))
        self.assertTrue(qualified(at(0, 0), at(2*PERIOD, 0)))
        self.assertFalse(qualified(at(0, 0), at(PERIOD, 0)))
        self.assertFalse(qualified(at(0, 0), at(PERIOD+2000, 1)))
        self.assertFalse(qualified(at(0, 0), at(PERIOD, 1, 0)))

    def test_last_slot_uses_next_reads_repeat_and_delayed_refinement(self):
        groups = [[], [], [(i, 2, 1+i) for i in (1, 2, 3)] + [(4, 10, 51), (5, 12, 85)],
                  [(32, 2, 1)], [(6, 14, 153)]]
        positions = [round(i*PERIOD) for i in range(5)]
        boundary = round(2.5*PERIOD)

        def frame(slot, base):
            f = Frame()
            f.master, f.channel, f.sample = 1, slot%2, positions[slot]-base
            f.kept = len(groups[slot])
            for i, (rid, scale, byte) in enumerate(groups[slot]):
                r = f.rows[i]
                r.id, r.scale, r.block = rid, scale, i
                r.data[:] = bytes([byte])*48
            return f

        decoder = Mock()
        decoder.decode.return_value = []
        stream = WindowAudio(decoder)
        head = np.zeros((boundary, 2), 'i1')
        stream.push(head, [frame(i, 0) for i in range(3)], 0, False)
        first = stream.push(head, [frame(i, boundary) for i in (3, 4)], boundary, True)
        second = stream.finish()
        self.assertEqual(first[3]['protocol']['masters'], 3)
        self.assertEqual((second[3]['protocol']['masters'], second[3]['protocol']['intervals']), (5, 4))
        got = np.frombuffer(first[2]+second[2], '<i2').reshape(-1,4)[384:576, 0]
        rows = [dict(row_id=rid % 32, scale=scale, data_hex=(bytes([byte])*48).hex())
                for slot in (2, 3, 4) for rid, scale, byte in groups[slot]]
        v, mask, step, _, _ = reconstruct_group(rows, 0)
        self.assertTrue(mask.all())
        expected = np.rint((v+np.maximum(0,step-16)/2)*16/8388608*32767)
        np.testing.assert_array_equal(got, expected)

    def test_nominal_array_recovers_direction_and_ignores_absent_signal(self):
        frequency = 5156350000
        tracker = SpatialTracker(frequency)
        az, el = np.radians([-22, 12])
        projection = [math.sin(az)*math.cos(el), math.sin(el)]
        phase = 2*np.pi*frequency/299792458 * (XY @ projection) + BORESIGHT
        mode = np.exp(1j*phase)
        direction = tracker.direction(np.outer(mode, mode.conj()))
        self.assertEqual((direction['azimuth'], direction['elevation']), (-22, 12))
        idle = np.zeros((4, 4000, 2), dtype='i1')
        result = tracker.update(idle, [], 0)
        self.assertFalse(result['measured'])
        self.assertNotIn('direction', result)


class StreamTransportControls(unittest.TestCase):
    def test_ring_delivers_in_order_and_rejects_stale_session(self):
        ready = threading.Event()
        stop = threading.Event()
        def live(band, antenna, seconds, progress, publish, stopping):
            for value in range(45):
                publish({}, bytes([value]))
            ready.set()
            stop.wait(3)
        app = ReceiverApp(live=live)
        key = app.start(dict(band='low', antenna=1, seconds=.5), live=True)
        try:
            self.assertTrue(ready.wait(2))
            self.assertEqual(app.stream_start(key), 42)
            self.assertEqual(app.stream_block(key, 0), (0, None))
            for i in range(9, 45):
                self.assertEqual(app.stream_block(key, i), (i+1, bytes([i])))
            self.assertIsNone(app.snapshot()['last'])
            app.heartbeat(key, stop=True)
            self.assertEqual(app.stream_block(key, 10), (10, None))
        finally:
            stop.set()
            app.close()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'HTTP encoding test needs FFmpeg')
    def test_http_stream_starts_before_stop_and_closes_at_session_end(self):
        def live(band, antenna, seconds, progress, publish, stopping):
            while not stopping():
                publish({}, bytes(8*4248))
                time.sleep(.025)
        app = ReceiverApp(live=live)
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            server.app = app
            runner = threading.Thread(target=server.serve_forever)
            runner.start()
            conn = HTTPConnection(*server.server_address, timeout=5)
            try:
                key = app.start(dict(band='low', antenna=1, seconds=.5), live=True)
                conn.request('GET', f'/live/{key}/mix.mp3')
                response = conn.getresponse()
                self.assertEqual(response.getheader('Content-Type'), 'audio/mpeg')
                self.assertEqual(response.status, 200)
                self.assertGreater(len(response.read(2048)), 0)
                app.heartbeat(key, stop=True)
                response.read()
                app.worker.join(2)
                self.assertFalse(app.snapshot()['job']['live'])
            finally:
                app.close()
                server.shutdown()
                runner.join()
                conn.close()


@unittest.skipUnless(shutil.which('c++'), 'Native parity test needs a C++17 compiler')
class NativeControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = Path(__file__).resolve().parents[1]
        lib = Path(cls.directory.name)/'demod.so'
        subprocess.run(['c++', '-O3', '-std=c++17', '-shared', '-fPIC', str(root/'tools/fast_chase.cpp'),
                        str(root/'integration/quadrf/live_demod.cpp'), '-o', str(lib)], check=True)
        cls.decoder = NativeDecoder(0, lib)

    @classmethod
    def tearDownClass(cls):
        cls.decoder.close()
        cls.directory.cleanup()

    def test_both_branches_byte_exact_and_concealment_marked(self):
        iq, expected = waveform(184, count=9, cfo=24000, offset=2)
        raw = np.rint(iq.view('f4').reshape(-1,2)*24).astype('i1')
        frames = self.decoder.decode(raw)
        self.assertEqual(len(frames), 1)
        f = frames[0]
        self.assertTrue(f.master)
        self.assertEqual([(r.branch, r.block, bytes(r.data).hex()) for r in f.rows[:f.kept]], expected)
        pcm, stats = Timeline().render(frames, 0, len(raw))
        self.assertTrue(any(pcm))
        self.assertGreater(stats['coverage'][0], .85)
        lanes = np.stack((raw, raw, raw, raw))
        np.testing.assert_array_equal(self.decoder.combine(lanes, np.ones(4, complex)), raw)

    def test_burst_cut_in_body_and_delayed_rows_match_one_pass(self):
        raw = np.zeros((round(13*PERIOD), 2), 'i1')
        waves = [waveform(184, count=9, offset=off)[0] for off in (-2, 2)]
        for i in range(13):
            start = round(i*PERIOD)+2000
            raw[start:start+40000] = np.rint(waves[i%2][:40000].view('f4').reshape(-1,2)*24).astype('i1')
        frames = self.decoder.decode(raw)
        expected, _ = Timeline().render(frames, 0, len(raw))
        for width in (round(4*PERIOD)+14000, round(4*PERIOD)-11000):
            stream, pcm, checked = WindowAudio(self.decoder), [], 0
            for base in range(0, len(raw), width):
                v = raw[base:base+width]
                output = stream.push(v, self.decoder.decode(v), base, True)
                if output:
                    pcm.append(output[2])
                    checked += output[5]
            final = stream.finish()
            pcm.append(final[2])
            self.assertEqual(checked+final[5], sum(f.kept for f in frames))
            self.assertEqual(final[3]['protocol']['masters'], len(frames))
            np.testing.assert_array_equal(np.frombuffer(b''.join(pcm), '<i2'), np.frombuffer(expected, '<i2'))

    def test_reply_noise_and_sliced_input(self):
        iq, _ = waveform(224, cfo=-38000, offset=-2)
        raw = np.rint(iq.view('f4').reshape(-1,2)*24).astype('i1')
        frames = self.decoder.decode(raw)
        self.assertEqual([(f.master, f.kept) for f in frames], [(0, 0)])
        noise = np.random.default_rng(123).integers(-20, 21, (100000,2), dtype='i1')
        self.assertFalse(self.decoder.decode(noise))
        with self.assertRaises(ValueError):
            self.decoder.decode(noise[::2])

    def test_checked_information_matches_all_transmitted_bits(self):
        for bits in (184, 224):
            info = ((1 << (bits-60)) - 1) ^ int('a5' * ((bits-60)//8), 16)
            if bits == 184:
                info &= ~(63 << 1)
            iq, _ = waveform(bits=bits, offset=-2, info=info)
            raw = np.rint(iq.view('f4').reshape(-1, 2)*24).astype('i1')
            frame, = self.decoder.decode(raw)
            self.assertEqual(frame.information, info)
