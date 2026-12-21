import unittest
from copy import deepcopy

from delivery_evidence import attention


def _row(story_id, state, updated):
    return {"id": story_id, "state": state, "updated": updated}


class AttentionTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(attention([], 1000), [])

    def test_state_and_age_boundaries(self):
        rows = [
            _row("done", "verified", 0),
            _row("urgent", "blocked", 1000),
            _row("recent", "running", 401),
            _row("stale", "running", 400),
        ]
        self.assertEqual(attention(rows, 1000), ["stale", "urgent"])

    def test_oldest_then_lexical_id_without_changing_rows(self):
        rows = [
            _row("2", "blocked", 300),
            _row("z", "queued", 100),
            _row("a", "blocked", 900),
            _row("10", "review", 300),
        ]
        before = deepcopy(rows)
        self.assertEqual(attention(rows, 1000), ["z", "10", "2", "a"])
        self.assertEqual(rows, before)

    def test_future_update_rejected_for_every_state(self):
        for state in ("verified", "blocked", "running"):
            rows = [_row("first", "blocked", 900), _row("future", state, 1001)]
            before = deepcopy(rows)
            with self.subTest(state=state):
                with self.assertRaises(ValueError):
                    attention(rows, 1000)
                self.assertEqual(rows, before)

    def test_updated_requires_integer_seconds(self):
        for updated in (True, False, 400.0, "400", None):
            with self.subTest(updated=updated), self.assertRaises(ValueError):
                attention([_row("a", "blocked", updated)], 1000)

    def test_unique_string_ids_and_string_states(self):
        for invalid in (_row(1, "queued", 0), _row("a", "queued", 0), _row("b", None, 0)):
            with self.subTest(row=invalid), self.assertRaises(ValueError):
                attention([_row("a", "verified", 0), invalid], 1000)
