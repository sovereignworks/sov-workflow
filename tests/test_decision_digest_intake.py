import unittest
from copy import deepcopy

from decision_digest import intake, select_requests


def _row(**changes):
    return {
        "source": "inbox",
        "state": "waiting-mark",
        "kind": "scope",
        "id": "r1",
        "owner": "Team A",
        "question": "Include the report?",
        "default": "Defer",
        "updated": 0,
        **changes,
    }


class SelectRequestsTests(unittest.TestCase):
    def test_partition_counts_only_invalid_rows_and_preserves_duplicates(self):
        valid = [_row(kind=kind) for kind in ("delete", "purchase", "design", "canon", "canon")]
        rejected = [None, {}, _row(kind="unknown"), _row(source="mail"), _row(state="closed"),
                    _row(updated=True), _row(updated=-1), _row(owner=" ")]
        rows = [*valid, *rejected]
        self.assertEqual(intake.partition_requests(rows), (valid, len(rejected)))
        self.assertEqual(select_requests(rows), valid)

    def test_preserves_order_and_duplicates_regardless_of_urgency(self):
        expected = [
            _row(id="z", updated=20),
            _row(source="board", kind="access", updated=10),
            _row(kind="spend"),
            _row(source="board", kind="production", updated=30),
            _row(id="z", updated=20),
        ]
        rows = [dict(row, urgency=index) for index, row in enumerate(expected)]
        rows.insert(2, _row(state="closed"))
        self.assertEqual(select_requests(rows), expected)

    def test_strips_outer_whitespace_and_omits_private_fields_without_mutation(self):
        rows = [
            _row(
                id="  r1\t",
                owner="\nTeam A ",
                question="  Include  the report?\n",
                default=" Defer ",
                private={"notes": ["internal"]},
                token="synthetic",
            )
        ]
        before = deepcopy(rows)
        result = select_requests(rows)
        self.assertEqual(result, [_row(question="Include  the report?")])
        self.assertEqual(rows, before)
        self.assertIsNot(result[0], rows[0])

    def test_skips_non_dicts_and_missing_fields(self):
        self.assertEqual(select_requests([]), [])
        incomplete = [{k: v for k, v in _row().items() if k != missing} for missing in _row()]
        rows = [None, [], 1, "text", {}, *incomplete, _row()]
        self.assertEqual(select_requests(rows), [_row()])

    def test_skips_partial_request_between_valid_rows(self):
        rows = [_row(), _row(id=" rejected ", default="  "), _row(id=" next ")]
        before = deepcopy(rows)
        self.assertEqual(select_requests(rows), [_row(), _row(id="next")])
        self.assertEqual(rows, before)

    def test_skips_invalid_values(self):
        invalid = {
            "source": ["mail", " inbox", []],
            "state": ["waiting", "waiting-mark ", {}],
            "kind": ["other", "Scope", None, []],
            "updated": [True, False, -1, 1.0, "0", None],
        }
        for field in ("id", "owner", "question", "default"):
            invalid[field] = ["", " \n\t", None, 42, ["text"]]
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assertEqual(select_requests([_row(**{field: value})]), [])
