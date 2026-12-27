import unittest
from copy import deepcopy

from delivery_evidence import summarize


def _attempt(mode, verified, elapsed_s, calls, rework, interventions):
    return {
        "mode": mode,
        "verified": verified,
        "elapsed_s": elapsed_s,
        "calls": calls,
        "rework": rework,
        "interventions": interventions,
    }


class SummarizeTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(summarize([]), {})

    def test_identical_attempts_with_interventions_count_separately(self):
        row = _attempt("fleet", True, 5, 2, 0, 1)
        self.assertEqual(
            summarize([row, row.copy()]),
            {
                "fleet": {
                    "attempts": 2,
                    "verified": 2,
                    "failures": 0,
                    "unattended": 0,
                    "elapsed_s": 10,
                    "calls": 4,
                    "rework": 0,
                    "interventions": 2,
                }
            },
        )

    def test_all_costs_include_failures_in_first_seen_mode_order(self):
        rows = [
            _attempt("direct", False, 10, 3, 2, 0),
            _attempt("fleet", True, 6, 2, 1, 0),
            _attempt("direct", True, 4, 1, 0, 1),
            _attempt("fleet", False, 7, 5, 3, 2),
        ]
        before = deepcopy(rows)
        result = summarize(rows)
        self.assertEqual(rows, before)
        self.assertEqual(list(result), ["direct", "fleet"])
        self.assertEqual(list(summarize(rows[::-1])), ["fleet", "direct"])
        self.assertEqual(
            result,
            {
                "direct": {
                    "attempts": 2,
                    "verified": 1,
                    "failures": 1,
                    "unattended": 0,
                    "elapsed_s": 14,
                    "calls": 4,
                    "rework": 2,
                    "interventions": 1,
                },
                "fleet": {
                    "attempts": 2,
                    "verified": 1,
                    "failures": 1,
                    "unattended": 1,
                    "elapsed_s": 13,
                    "calls": 7,
                    "rework": 4,
                    "interventions": 2,
                },
            },
        )

    def test_invalid_fields_leave_inputs_unchanged(self):
        valid = _attempt("direct", True, 0, 0, 0, 0)
        invalid = {"mode": ("other", None), "verified": (0, 1, "true", None)}
        for field in ("elapsed_s", "calls", "rework", "interventions"):
            invalid[field] = (-1, True, False, 1.0, "1", None)
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    rows = [valid, {**valid, field: value}]
                    before = deepcopy(rows)
                    with self.assertRaises(ValueError):
                        summarize(rows)
                    self.assertEqual(rows, before)

    def test_rejects_non_dict_and_missing_fields(self):
        row = _attempt("fleet", True, 0, 0, 0, 0)
        with self.assertRaises(ValueError):
            summarize([None])
        for field in row:
            with self.subTest(missing=field):
                incomplete = row.copy()
                del incomplete[field]
                with self.assertRaises(ValueError):
                    summarize([incomplete])
