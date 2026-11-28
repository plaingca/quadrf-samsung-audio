"""Reference-independent master/reply checks, shortening and exact state ordering."""
import random
import unittest
import numpy as np
from samsung_wireless_audio import protocol as p, decode_speaker_blocks as b


class ProtectedHeaders(unittest.TestCase):
    def test_both_lengths_with_zero_to_four_errors(self):
        rng = random.Random(0x224184)
        for bits in (184, 224):
            for error_count in range(5):
                for _ in range(10):
                    info = rng.getrandbits(bits - 60)
                    w = p.encode_header(info, bits)
                    for bit in rng.sample(range(bits), error_count):
                        w ^= 1 << bit
                    decoded = p.decode_header(w, bits)
                    self.assertIsNotNone(decoded)
                    self.assertEqual(decoded.information, info)
                    self.assertEqual(len(decoded.corrected_bits), error_count)

    def test_coset_eliminates_information_and_is_independent_of_reference(self):
        for bits in (184, 224):
            for info in (0, 1, (1 << (bits - 60))-1):
                word = p.encode_header(info, bits)
                self.assertEqual(word ^ b.systematic(b.systematic(word >> 60, b.CRC), b.BCH), p.HEADER_COSETS[bits])

    def test_master_count_and_opaque_fields_have_exact_msb_offsets(self):
        info = (17 << (124 - 123)) | (25 << (124 - 34))
        header = p.decode_header(p.encode_header(info))
        self.assertEqual(header.block_count, 17)
        self.assertEqual(header.field(29, 34), 25)
        self.assertEqual(header.kind, 'master')
        self.assertIsNone(p.decode_header(p.encode_header(info, 224), 224).block_count)

    def test_crc_rejects_bch_valid_information_change(self):
        for bits in (184, 224):
            word = p.encode_header(123456, bits) ^ p.HEADER_COSETS[bits]
            changed = b.systematic((word >> 36) ^ (1 << 24), b.BCH) ^ p.HEADER_COSETS[bits]
            self.assertIsNone(p.decode_header(changed, bits))

    def test_header_state_serialization_and_invalid_inputs(self):
        for bits in (184, 224):
            word = p.encode_header(0x123456, bits)
            serialized = np.array([(word >> i) & 1 for i in range(bits - 1, -1, -1)]).reshape(-1, 4)
            low, high = np.zeros(110, dtype='u1'), np.zeros(110, dtype='u1')
            inverse = np.argsort(b.HEADER_MAP)
            high[45:45+bits//4] = inverse[(serialized[:, 0] << 1) | serialized[:, 1]]
            low[45:45+bits//4] = inverse[(serialized[:, 2] << 1) | serialized[:, 3]]
            self.assertEqual(p.header_from_states(low, high, bits).word, word)
        for word, bits in [(-1, 184), (1 << 184, 184), (0, 200)]:
            with self.assertRaises(ValueError): p.decode_header(word, bits)
        with self.assertRaises(ValueError): p.header_from_states(np.ones(100), np.ones(100))

    def test_wrong_format_and_random_noise_rejected(self):
        rng = random.Random(6342)
        for bits in (184, 224):
            for _ in range(100):
                self.assertIsNone(p.decode_header(rng.getrandbits(bits), bits))
        self.assertIsNone(p.decode_header(p.encode_header(0x321, 224) >> 40, 184))
