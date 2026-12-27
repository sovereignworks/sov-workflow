import unittest
from copy import deepcopy

from decision_digest import prioritize, reconcile, select_requests


def _request(request_id, updated, kind="scope"):
    return {
        "id": request_id,
        "updated": updated,
        "source": "inbox",
        "state": "waiting-mark",
        "kind": kind,
        "owner": "Team A",
        "question": "Include the report?",
        "default": "Defer",
    }


class PriorityTests(unittest.TestCase):
    def test_all_kinds_then_updated_then_id(self):
        kinds = ("production", "access", "delete", "spend", "purchase", "scope", "design", "canon")
        expected = [
            _request(kind + suffix, updated, kind)
            for kind in kinds
            for suffix, updated in (("b", 0), ("c", 0), ("a", 60))
        ]
        result = prioritize(expected[::-1], 60)
        self.assertEqual([row for row, age in result], expected)

    def test_kind_takes_precedence_over_age_and_id(self):
        rows = [
            _request("a", 0),
            _request("b", 60, "spend"),
            _request("c", 120, "access"),
            _request("d", 180, "production"),
        ]
        requests = reconcile(select_requests(rows), [])
        self.assertEqual(prioritize(requests, 180), [(rows[3], 0), (rows[2], 1), (rows[1], 2), (rows[0], 3)])

    def test_oldest_then_id_ignores_urgency_and_preserves_inputs(self):
        newer = dict(_request("a", 2), urgency="critical")
        first = dict(_request("b", 1), urgency={"rank": 100})
        second = dict(_request("c", 1), urgency=0)
        requests = [newer, second, first]
        before = deepcopy(requests)
        result = prioritize(requests, 60)
        self.assertEqual(requests, before)
        self.assertEqual(result, [(first, 0), (second, 0), (newer, 0)])

    def test_age_floors_partial_minutes_and_clamps_future_timestamps(self):
        requests = [_request(str(value), value) for value in (1, 60, 61, 120, 181)]
        self.assertEqual([age for _, age in prioritize(requests, 120)], [1, 1, 0, 0, 0])

    def test_rejects_non_integer_now_even_for_empty_input(self):
        for value in (True, False, 1.0, "1", None):
            with self.subTest(now=value), self.assertRaises(TypeError):
                prioritize([], value)
