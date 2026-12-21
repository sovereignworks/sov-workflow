import html
import unittest
from copy import deepcopy

from decision_digest.snapshot import render_snapshot
from decision_digest.view import digest_html


def _row(**fields):
    return {
        "source": "board",
        "state": "waiting-mark",
        "id": "D7",
        "kind": "scope",
        "owner": "HQ",
        "question": "Keep both?",
        "default": "Keep",
        "updated": 950,
    } | fields


class SnapshotTests(unittest.TestCase):
    def assert_read_only(self, document):
        self.assertTrue(document.startswith("<!DOCTYPE html>"))
        self.assertIn('<meta charset="UTF-8">', document)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', document)
        self.assertEqual(document.count("<pre>"), 1)
        self.assertEqual(document.count("</pre>"), 1)
        for forbidden in (
            "<script",
            "<form",
            "<button",
            "<a ",
            "href=",
            "src=",
            "<link",
            "<img",
            "<iframe",
            "url(",
            "@import",
        ):
            self.assertNotIn(forbidden, document.lower())

    def test_current_boundaries_show_reopened_request(self):
        rows = [_row()]
        resolved = [{"id": "D7", "updated": 949}]
        for generated in (100, 1000):
            with self.subTest(generated=generated):
                snapshot = {"generated": generated, "rows": rows, "resolved": resolved}
                document = render_snapshot(snapshot, 1000)
                self.assertEqual(document, digest_html(rows, resolved, 1000))
                self.assertIn("<pre>Pending 1\nD7 | scope | HQ | 0m | Keep both? | Suggested: Keep</pre>", document)

    def test_empty_and_fully_resolved_are_current(self):
        for rows, resolved in [([], []), ([_row()], [{"id": "D7", "updated": 950}])]:
            with self.subTest(rows=rows):
                document = render_snapshot({"generated": 1000, "rows": rows, "resolved": resolved}, 1000)
                self.assertEqual(document, digest_html(rows, resolved, 1000))
                self.assertIn("<pre>No decisions pending</pre>", document)

    def test_duplicates_priority_and_whole_items_without_mutation(self):
        rows = [
            _row(updated=800, question="Old?"),
            _row(id="Z", kind="production", updated=880),
            _row(),
            _row(id="E", updated=960, question="é" * 500),
        ]
        snapshot = {"generated": 990, "rows": rows, "resolved": [{"id": "D7", "updated": 800}]}
        before = deepcopy(snapshot)
        document = render_snapshot(snapshot, 1000)
        self.assertEqual(snapshot, before)
        self.assertIn(
            "<pre>Pending 3\nZ | production | HQ | 2m | Keep both? | Suggested: Keep"
            "\nD7 | scope | HQ | 0m | Keep both? | Suggested: Keep\n+1 more</pre>",
            document,
        )

    def test_current_escapes_once_and_omits_private_fields(self):
        question = """</pre><script>alert("x" & 'y')</script><form><a><img>"""
        row = _row(question=question, private="secret", action="Accept all", default="https://example.org auto-accept")
        document = render_snapshot({"generated": 0, "rows": [row], "resolved": []}, 0)
        self.assert_read_only(document)
        self.assertIn(f"{html.escape(question)} | Suggested: [removed] [removed]</pre>", document)
        for value in ("secret", "Accept all", "example.org", "auto-accept"):
            self.assertNotIn(value, document)

    def test_invalid_future_and_stale_return_identical_static_document(self):
        class Timestamp(int):
            pass

        payload = "private-marker</pre><script>alert(1)</script>"
        snapshot = {"generated": 100, "rows": [_row(question=payload)], "resolved": [{"id": payload}]}
        unavailable = render_snapshot(None, 1000)
        self.assert_read_only(unavailable)
        self.assertIn("<pre>Decisions unavailable</pre>", unavailable)
        cases = [(value, 1000) for value in (payload, [snapshot], {}, snapshot | {"extra": payload})]
        cases.extend(({k: v for k, v in snapshot.items() if k != key}, 1000) for key in snapshot)
        for key in ("rows", "resolved"):
            cases.extend((snapshot | {key: value}, 1000) for value in (None, payload, {}, ()))
        cases.extend(
            (snapshot | {"generated": value}, 1000) for value in (99, 1001, Timestamp(100), 100.0, payload, None)
        )
        cases.extend((snapshot, value) for value in (Timestamp(1000), 1000.0, payload, None))
        # Keep the age in range so timestamp validation alone rejects these cases.
        cases.extend((snapshot | {"generated": value}, 1) for value in (-1, True, False))
        cases.extend((snapshot | {"generated": 0}, value) for value in (True, False))
        for envelope, now in cases:
            with self.subTest(envelope=envelope, now=now):
                before = deepcopy(envelope)
                self.assertEqual(render_snapshot(envelope, now), unavailable)
                self.assertEqual(envelope, before)
