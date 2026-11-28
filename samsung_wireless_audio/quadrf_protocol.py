# SPDX-License-Identifier: GPL-2.0-only
"""Session-level observations from checked HW-Q990F frames on the 20 MS/s clock."""
from collections import Counter
from typing import NamedTuple


PERIOD = 90400.6
SAMPLES_PER_US = 20
REPLY_OFFSETS_US = (3960.5, 4061.5)
REPLY_TOLERANCE_US = 5


def field(info, width, start, stop):
    return (info >> (width - stop)) & ((1 << (stop - start)) - 1)


def primary_scales(rows):
    """One agreed exponent per group, using only primary rows in this RF slot."""
    scales = [None] * 4
    for row_id, scale in rows:
        if row_id < 32 and row_id % 8 < 4:
            group = row_id // 8
            if scales[group] is None:
                scales[group] = scale
            elif scales[group] != scale:
                scales[group] = -1
    return scales


class Master(NamedTuple):
    sample: int
    channel: int
    profile: str
    scales: list


def slot_hint(profile, category, bit45):
    if profile == '0/01' and category in (11, 18):
        return 1
    if profile == '1/10':
        if category == 11:
            return bit45
        if category in (18, 19):
            return category - 18
    return None


class ProtocolAnalysis:
    def __init__(self):
        self.masters = self.empty = self.replies = 0
        self.profiles = Counter()
        self.categories = {}
        self.intervals = self.interval_samples = 0
        self.slot_counts = [0, 0]
        self.offset_samples = [0, 0]
        self.hints = self.hint_matches = 0
        self.flags = self.flag_matches = self.set_flags = 0
        self.transitions = self.transition_matches = 0
        self.break_timing()

    def break_timing(self):
        self.master = None
        self.previous_scales = []
        self.pending = []

    def observe(self, sample, channel, master, blocks, info, rows):
        if master:
            self.masters += 1
            self.empty += blocks == 0
            profile = f'{field(info, 124, 26, 27)}/{field(info, 124, 44, 46):02b}'
            self.profiles[profile] += 1
            previous = self.master
            if (previous is not None and previous.channel != channel
                    and abs(sample - previous.sample - PERIOD) <= 1808):
                self.intervals += 1
                self.interval_samples += sample - previous.sample
                for delta, reply in self.pending:
                    self.link(delta, reply)
                self.previous_scales = previous.scales
            else:
                self.previous_scales = []
            self.pending.clear()
            self.master = Master(sample, channel, profile, primary_scales(rows) if blocks else [])
        else:
            self.replies += 1
            if self.master and channel == self.master.channel:
                delta = sample - self.master.sample
                if 3800 * SAMPLES_PER_US <= delta <= 4200 * SAMPLES_PER_US:
                    self.pending.append((delta, info))

    def link(self, delta, info):
        for index, offset in enumerate(REPLY_OFFSETS_US):
            if abs(delta / SAMPLES_PER_US - offset) <= REPLY_TOLERANCE_US:
                break
        else:
            return
        self.slot_counts[index] += 1
        self.offset_samples[index] += delta
        category = field(info, 164, 29, 34)
        counts = self.categories.setdefault((self.master.profile, category), [0, 0])
        counts[index] += 1
        hint = slot_hint(self.master.profile, category, field(info, 164, 45, 46))
        if hint is not None:
            self.hints += 1
            self.hint_matches += hint == index
        for start, threshold in ((156, 12), (160, 10)):
            flags = field(info, 164, start, start + 4)
            for group, scale in enumerate(self.master.scales):
                if scale is None or scale < 0:
                    continue
                observed = (flags >> (3 - group)) & 1
                expected = scale >= threshold
                self.flags += 1
                self.flag_matches += observed == expected
                self.set_flags += observed
                if self.previous_scales:
                    prior = self.previous_scales[group]
                    if prior is not None and prior >= 0 and (prior >= threshold) != expected:
                        self.transitions += 1
                        self.transition_matches += observed == expected

    def snapshot(self):
        return dict(masters=self.masters, empty=self.empty, replies=self.replies,
                    profiles=dict(self.profiles), intervals=self.intervals,
                    categories=[dict(profile=profile, category=category, early=counts[0], late=counts[1])
                                for (profile, category), counts in sorted(self.categories.items())],
                    mean_period_us=self.mean_us(self.interval_samples, self.intervals),
                    slots=[dict(count=n, mean_us=self.mean_us(total, n))
                           for n, total in zip(self.slot_counts, self.offset_samples)],
                    unlinked=self.replies - sum(self.slot_counts),
                    hints=self.hints, hint_matches=self.hint_matches,
                    flags=self.flags, flag_matches=self.flag_matches, set_flags=self.set_flags,
                    transitions=self.transitions, transition_matches=self.transition_matches)

    @staticmethod
    def mean_us(samples, count):
        return round(samples / (SAMPLES_PER_US * count), 2) if count else None
