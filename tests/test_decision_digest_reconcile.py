import unittest
from copy import deepcopy

from decision_digest import reconcile, select_requests


def _request(request_id, updated, source="inbox", question="Include the report?"):
    return {
        "id": request_id,
        "updated": updated,
        "source": source,
        "state": "waiting-mark",
        "kind": "scope",
        "owner": "Team A",
        "question": question,
        "default": "Defer",
    }


class ReconcileTests(unittest.TestCase):
    def test_newest_wins_before_source_in_either_order(self):
        older = _request("a", 2, "board")
        newer = _request("a", 3)
        for requests in ([older, newer], [newer, older]):
            self.assertEqual(reconcile(requests, []), [newer])

    def test_board_wins_ties_then_first_seen_within_each_source(self):
        inbox = _request("a", 4)
        board = _request("a", 4, "board")
        other = _request("b", 4)
        requests = [
            inbox,
            board,
            inbox,
            dict(board, question="Second board question?"),
            other,
            dict(other, question="Second inbox question?"),
        ]
        self.assertEqual(reconcile(requests, []), [board, other])

    def test_only_matching_decisions_at_least_as_new_suppress_requests(self):
        requests = [_request(key, 5) for key in ("a", "b", "c", "d")]
        resolved = [
            {"id": "a", "updated": 4},
            {"id": "b", "updated": 5},
            {"id": "c", "updated": 6},
            {"id": "c", "updated": 1},
            {"id": "other", "updated": 10},
        ]
        self.assertEqual(reconcile(requests, resolved), [_request("a", 5), _request("d", 5)])

    def test_newer_request_reopens_resolved_id(self):
        original = _request("a", 0)
        reopened = _request("a", 1)
        resolved = [{"id": "a", "updated": 0}]
        self.assertEqual(reconcile([original], resolved), [])
        self.assertEqual(reconcile([original, reopened], resolved), [reopened])

    def test_malformed_decisions_are_ignored(self):
        requests = [_request("a", 0)]
        malformed = [
            None,
            [],
            "a",
            {},
            {"id": "a"},
            {"updated": 1},
            *({"id": key, "updated": 1} for key in ("", "  ", None, 1, ["a"])),
            *({"id": "a", "updated": value} for value in (True, False, -1, 1.0, "1", None)),
        ]
        self.assertEqual(reconcile(requests, malformed), requests)
        self.assertEqual(reconcile(requests, [*malformed, {"id": "a", "updated": 0}]), [])

    def test_orders_by_id_without_mutating_inputs_or_using_report_urgency(self):
        rows = [dict(_request(key, time), urgency=time) for key, time in (("z", 2), ("a", 3), ("m", 1), ("b", 4))]
        requests = select_requests(rows)
        resolved = [{"id": "z", "updated": 1}, {"id": "m", "updated": 1}]
        before = deepcopy((requests, resolved))
        result = reconcile(requests, resolved)
        self.assertEqual(result, [_request("a", 3), _request("b", 4), _request("z", 2)])
        self.assertEqual((requests, resolved), before)
        self.assertIsNot(result[0], requests[1])
