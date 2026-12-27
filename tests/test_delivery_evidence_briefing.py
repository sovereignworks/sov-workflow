import unittest
from copy import deepcopy

from delivery_evidence import briefing


def _brief(date, state="ready"):
    return {"date": date, "state": state, "evidence_ids": [" id-1 ", "id-2"]}


class BriefingTests(unittest.TestCase):
    def test_all_ready_in_different_order(self):
        expected = ["2026-12-20", "2026-12-21"]
        self.assertEqual(briefing(expected, [_brief(expected[1]), _brief(expected[0])]), [])

    def test_missing_and_withheld_preserve_order_and_inputs(self):
        expected = ["2026-12-22", "2026-12-20", "2026-12-19", "2026-12-21"]
        briefs = [_brief("2026-12-21", "withheld"), _brief("2026-12-20")]
        before = deepcopy((expected, briefs))
        self.assertEqual(briefing(expected, briefs), ["2026-12-22", "2026-12-19", "2026-12-21"])
        self.assertEqual((expected, briefs), before)

    def test_duplicates_fail_regardless_of_state_or_order(self):
        date = "2026-12-21"
        for states in (("ready", "ready"), ("ready", "withheld"), ("draft", "ready"), ("ready",) * 3):
            with self.subTest(states=states):
                self.assertEqual(briefing([date], [_brief(date, state) for state in states]), [date])

    def test_only_ready_state_qualifies(self):
        date = "2026-12-21"
        for state in ("draft", "READY", "ready ", None):
            with self.subTest(state=state):
                self.assertEqual(briefing([date], [_brief(date, state)]), [date])

    def test_invalid_evidence(self):
        date = "2026-12-21"
        for ids in ([], [""], ["id", " \t"], ["id", 1], [None], "id", ("id",), None):
            with self.subTest(ids=ids):
                brief = {**_brief(date), "evidence_ids": ids}
                self.assertEqual(briefing([date], [brief]), [date])

    def test_unexpected_dates_are_ignored(self):
        extras = [_brief("2026-12-19"), _brief("2026-12-20", "withheld")]
        self.assertEqual(briefing([], extras), [])
        self.assertEqual(briefing(["2026-12-21"], extras), ["2026-12-21"])
