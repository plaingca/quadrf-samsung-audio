"""Positive, negative and discontinuity controls for the on-air inspector."""
import unittest

from samsung_wireless_audio.quadrf_protocol import ProtocolAnalysis, slot_hint


class ExchangeControls(unittest.TestCase):
    def test_prediction_vs_measured_delay_and_precision(self):
        p = ProtocolAnalysis()
        profile = 1 << (124-46)  # bit 26 = 0, bits 44/45 = 01
        reply = (18 << (164-34)) | 0x88  # group 0 crosses both thresholds
        p.observe(0, 1, True, 4, profile, [(0, 8), (8, 0)])
        p.observe(90400, 0, True, 5, profile, [(1, 12), (8, 4), (9, 5), (24, 2)])
        for delta in (79210, 81230):
            p.observe(90400 + delta, 0, False, None, reply, [])
        p.observe(180801, 1, True, 0, profile, [])
        s = p.snapshot()
        self.assertEqual(s['slots'], [dict(count=1, mean_us=3960.5), dict(count=1, mean_us=4061.5)])
        self.assertEqual((s['masters'], s['empty'], s['profiles']), (3, 1, {'0/01': 3}))
        self.assertEqual((s['hints'], s['hint_matches']), (2, 1))
        self.assertEqual(s['categories'], [dict(profile='0/01', category=18, early=1, late=1)])
        self.assertEqual((s['flags'], s['flag_matches'], s['set_flags']), (8, 8, 4))
        self.assertEqual((s['transitions'], s['transition_matches']), (4, 4))
        self.assertEqual((s['intervals'], s['mean_period_us'], s['unlinked']), (2, 4520.02, 0))

    def test_wrong_flag_unknown_profile_and_ineligible_associations(self):
        p = ProtocolAnalysis()
        p.observe(0, 0, True, 1, 0, [(0, 11)])
        p.observe(79210, 0, False, None, 0, [])
        p.observe(80000, 0, False, None, 0, [])  # Between windows.
        p.observe(81230, 1, False, None, 0, [])  # Other channel.
        p.observe(90400, 1, True, 1, 0, [])
        p.observe(171630, 1, False, None, 0, [])
        p.break_timing()
        p.observe(180800, 0, True, 0, 0, [])
        p.observe(262030, 0, False, None, 0, [])
        p.observe(361600, 1, True, 0, 0, [])  # Missed master.
        s = p.snapshot()
        self.assertEqual((s['flags'], s['flag_matches'], s['set_flags']), (2, 1, 0))
        self.assertEqual((s['intervals'], s['hints'], s['unlinked']), (1, 0, 4))
        self.assertEqual(s['categories'], [dict(profile='0/00', category=0, early=1, late=0)])
        self.assertEqual(s['slots'][1], dict(count=0, mean_us=None))
        self.assertEqual(slot_hint('1/10', 11, 1), 1)
        self.assertEqual(slot_hint('1/10', 18, 1), 0)
        self.assertIsNone(slot_hint('1/10', 12, 0))
