"""Independent offline controls for the recovered payload format and error gate."""
import importlib.util
from pathlib import Path
import random
import tempfile
import unittest
import wave

import numpy as np

MODULE = Path(__file__).resolve().parents[1] / 'samsung_wireless_audio/decode_speaker_blocks.py'
spec = importlib.util.spec_from_file_location('speaker_decoder', MODULE)
decoder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(decoder)


class DecoderControls(unittest.TestCase):
    def test_synthetic_golden_vector(self):
        # Frozen deterministic vector, contains no captured audio or device data.
        encoded = bytes.fromhex(
            '000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f'
            '202122232425262728292a2b2c2d2e2f197e17d99551b56ec5')
        word = int.from_bytes(encoded, 'big')
        self.assertEqual(decoder.encode_word(bytes(range(48)), 25, 7), word)
        decoded, failure = decoder.decode_word(word)
        self.assertIsNone(failure)
        self.assertEqual(decoded, {'row_id': 25, 'scale': 7, 'corrected': 0,
                                   'data_hex': bytes(range(48)).hex()})

    def test_generator_roots_and_shortening(self):
        self.assertFalse(any(decoder.syndromes(decoder.BCH)))
        self.assertEqual(len(set(decoder.EXP[:511])), 511)
        self.assertEqual(decoder.BCH.bit_length()-1, 36)
        for bad in (-1, 1 << 456, 1.5):
            with self.assertRaises(ValueError):
                decoder.correct_bch(bad)

    def test_zero_through_four_bit_errors_across_full_block(self):
        rng = random.Random(76303)
        for error_count in range(5):
            for trial in range(20):
                data = bytes(rng.randrange(256) for _ in range(48))
                word = decoder.encode_word(data, trial, error_count)
                positions = rng.sample(range(456), error_count)
                if error_count and trial == 0:
                    positions = [0, 455, 35, 60][:error_count]
                damaged = word
                for bit in positions:
                    damaged ^= 1 << bit
                fixed, locations = decoder.correct_bch(damaged)
                self.assertEqual(fixed, word)
                self.assertEqual(set(locations), set(positions))
                decoded, failure = decoder.decode_word(damaged)
                self.assertIsNone(failure)
                self.assertEqual(decoded['data_hex'], data.hex())

    def test_crc_rejects_valid_bch_with_wrong_data(self):
        valid = decoder.encode_word(bytes(range(48)), 16, 9)
        # Change protected metadata but regenerate BCH, leaving the old CRC.
        inconsistent = decoder.systematic((valid >> 36) ^ (1 << 24), decoder.BCH)
        self.assertEqual(decoder.remainder(inconsistent, decoder.BCH), 0)
        decoded, failure = decoder.decode_word(inconsistent)
        self.assertIsNone(decoded)
        self.assertEqual(failure, 'crc_failed')

    def test_five_or_more_errors_never_accepted_in_control_set(self):
        rng = random.Random(0x211)
        word = decoder.encode_word(bytes(range(48)), 8, 6)
        for count in (5, 6, 8, 12, 24):
            for _ in range(10):
                damaged = word
                for bit in rng.sample(range(456), count):
                    damaged ^= 1 << bit
                decoded, failure = decoder.decode_word(damaged)
                self.assertIsNone(decoded)
                self.assertIn(failure, ('bch_failed', 'crc_failed'))

    def test_whitening_lane_order_and_packet_reset(self):
        mask = decoder.whitening(912)
        for lane, seed in enumerate(decoder.SEEDS):
            bits = (mask >> (1-lane)) & 1
            self.assertEqual(int(''.join(map(str, bits[:32])), 2), seed)
            for i in range(32, len(bits)):
                self.assertEqual(bits[i], sum(int(bits[i-lag]) for lag in decoder.LAGS) & 1)
        np.testing.assert_array_equal(decoder.whitening(228), mask[:228])
        # Wrong phase and lane order must fail the integrity gates on held-out data.
        word = decoder.encode_word(bytes(range(48)), 24, 5)
        dibits = np.array([(word >> shift) & 3 for shift in range(454, -1, -2)])
        whitened = dibits ^ mask[228:456]
        for wrong in (mask[:228], mask[229:457],
                      ((mask[228:456] & 1) << 1) | (mask[228:456] >> 1)):
            bad = 0
            for dibit in whitened ^ wrong:
                bad = (bad << 2) | int(dibit)
            self.assertIsNone(decoder.decode_word(bad)[0])

    def test_soft_search_recovers_five_through_seven_errors(self):
        word = decoder.encode_word(bytes(range(48)), 24, 6)
        for count in (5, 6, 7):
            errors = [0, 55, 123, 240, 350, 400, 455][:count]
            damaged = word
            confidence = np.ones(456)
            for i, bit in enumerate(errors):
                damaged ^= 1 << bit
                if i < count-4:
                    confidence[455-bit] = i*.01
            decoded, failure = decoder.decode_soft_word(damaged, confidence)
            self.assertIsNone(failure)
            self.assertEqual(decoded['data_hex'], bytes(range(48)).hex())
            self.assertEqual(decoded['corrected'], count)
            self.assertTrue(decoded['soft_chase'])

    def test_soft_search_rejects_invalid_inputs_and_random_noise(self):
        rng = random.Random(8922)
        for _ in range(10):
            decoded, _ = decoder.decode_soft_word(rng.getrandbits(456), np.ones(456))
            self.assertIsNone(decoded)
        valid = decoder.encode_word(bytes(48), 0, 8)
        for confidence in (np.ones(455), np.full(456, np.nan), np.full(456, -1)):
            with self.assertRaises(ValueError):
                decoder.decode_soft_word(valid, confidence)

    def test_audio_permutation_scale_and_missing_rows(self):
        rows = [{'row_id': j, 'scale': 6, 'data_hex': bytes([j]*48).hex()}
                for j in range(4)]
        values = decoder.coarse_samples(rows, 0)
        np.testing.assert_array_equal(values[:8], np.array([0, 2, 1, 3]*2)*64)
        self.assertIsNone(decoder.coarse_samples(rows[:-1], 0))
        rows[0]['scale'] = 7
        self.assertIsNone(decoder.coarse_samples(rows, 0))
        for row in rows:
            row['scale'], row['data_hex'] = 0, bytes([128]*48).hex()
        self.assertEqual(decoder.coarse_samples(rows, 0)[0], -524288)

    def test_complete_export_rotation_boundaries_padding_and_truncation(self):
        count = 9
        length = 91+228*count
        inverse = np.argsort(decoder.BODY_MAP)
        mask = decoder.whitening(count*228)
        low = np.ones((1, length+13), dtype='u1')
        high = low.copy()
        high[0, 74] = 0
        low[0, 74], high[0, 75], low[0, 75] = 1, 0, 3  # observed count=9
        for states, rotation in ((low, 3), (high, 2)):
            for block in range(count):
                word = decoder.encode_word(bytes([block]*48), block, 6)
                dibits = np.array([(word >> shift) & 3 for shift in range(454, -1, -2)])
                start, end = 91+228*block, 91+228*(block+1)
                states[0, start:end] = inverse[dibits ^ mask[start-91:end-91]]
            states[0, :length] = (states[0, :length]+rotation) % 4
            states[0, length:] = 255
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory)/f'{branch}.npz' for branch in ('low', 'high')]
            for path, states, stop in zip(paths, (low, high), (length, length-228)):
                np.savez(path, states=states, lengths=[stop], start_samples=[1000])
            records, counts = decoder.decode_exports(*paths, 5180, 0)
            self.assertEqual(counts['accepted'], 17)
            self.assertEqual(counts['truncated_blocks'], 1)
            self.assertEqual([r['row_id'] for r in records[:9]], list(range(9)))
            self.assertEqual(records[-1]['data_hex'], bytes([7]*48).hex())

    def test_preview_preserves_gaps_and_24bit_amplitudes(self):
        records = []
        for frame, slot in enumerate((0, 1, 3, 4)):
            for row in range(4):
                records.append({'center': 5180, 'channel': slot % 2, 'frame': frame,
                                'start_sample': 1234+90400*slot, 'row_id': row,
                                'scale': 0, 'data_hex': bytes([128]*48).hex()})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            report = decoder.preview(records, 5180, path)
            self.assertEqual(report['missing_stream_slots']['0'], [2])
            with wave.open(str(path/'coarse-5180-stream-0.wav')) as wav:
                samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
                self.assertEqual(wav.getnframes(), 960)
                np.testing.assert_array_equal(samples[384:576], 0)
                self.assertEqual(samples[0], -30000)
            with wave.open(str(path/'coarse-5180-four-streams.wav')) as wav:
                self.assertEqual(wav.getsampwidth(), 3)
                self.assertEqual(wav.readframes(1)[:3], bytes([0, 0, 128]))


if __name__ == '__main__':
    unittest.main()
