import html
import unittest
from copy import deepcopy

from decision_digest.snapshot import render_snapshot
from decision_digest.view import digest_html


def _pre(document):
    return document[document.index("<pre>"):document.index("</pre>") + len("</pre>")]


def _snapshot():
    return {
        "generated": 100,
        "rows": [{
            "source": "board",
            "state": "waiting-mark",
            "id": "D7",
            "kind": "scope",
            "owner": "HQ",
            "question": "Keep both?",
            "default": "Keep",
            "updated": 950,
        }],
        "resolved": [{"id": "D7", "updated": 949}],
    }


class SnapshotTests(unittest.TestCase):
    def assert_read_only(self, document):
        self.assertTrue(document.startswith("<!DOCTYPE html>"))
        self.assertIn('<meta charset="UTF-8">', document)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', document)
        self.assertEqual(document.count("<pre>"), 1)
        self.assertEqual(document.count("</pre>"), 1)
        for token in ("<script", "<form", "<a ", "<link", "<img", "<iframe", "href=", "src=", "url(", "@import"):
            self.assertNotIn(token, document.lower())

    def test_purchase_scope_and_design_are_visible_without_warning(self):
        snapshot = _snapshot()
        row = snapshot["rows"][0]
        snapshot["rows"].extend([row | {"id": "T1", "kind": "design"}, row | {"id": "D9", "kind": "purchase"}])
        document = render_snapshot(snapshot, 1000)
        text = document.split("<pre>")[1].split("</pre>")[0]
        self.assertEqual(text.splitlines(), [
            "Pending 3",
            "D9 | purchase | HQ | 0m | Keep both? | Suggested: Keep",
            "D7 | scope | HQ | 0m | Keep both? | Suggested: Keep",
            "T1 | design | HQ | 0m | Keep both? | Suggested: Keep",
        ])

    def test_unknown_only_and_fully_resolved_with_unknowns(self):
        snapshot = _snapshot()
        row = snapshot["rows"][0]
        snapshot["rows"] = [row | {"kind": kind} for kind in ("private", "other")]
        snapshot["resolved"] = [None, {"id": "D7", "updated": 950}]
        for extra in ([], [row, row]):
            document = render_snapshot(snapshot | {"rows": snapshot["rows"] + extra}, 1000)
            self.assertIn("<pre>Not shown: 2 (unrecognized)</pre>", document)
            self.assertNotIn("No decisions pending", document)
            self.assertNotIn("private", document)

    def test_mixed_rows_disclose_only_count_and_escaped_pending_text(self):
        snapshot = _snapshot()
        row = snapshot["rows"][0]
        question = "</pre><script>valid()</script><form>"
        rejected = row | {"id": "hidden", "question": "<script>secret()</script>"}
        snapshot["rows"] = [
            row | {"question": question}, None, rejected | {"kind": "unknown"},
            rejected | {"owner": " "}, rejected | {"source": "mail"}, rejected | {"state": "closed"},
        ]
        document = render_snapshot(snapshot, 1000)
        self.assert_read_only(document)
        self.assertIn(
            "<pre>Not shown: 5 (unrecognized)\nPending 1\n"
            f"D7 | scope | HQ | 0m | {html.escape(question)} | Suggested: Keep</pre>", document,
        )
        self.assertNotIn("hidden", document)
        self.assertNotIn("secret", document)

    def test_warning_and_footer_share_utf8_budget(self):
        snapshot = _snapshot()
        row = snapshot["rows"][0]
        prefix = "Not shown: 1 (unrecognized)\nPending 3\nA | scope | HQ | 0m | Keep both? | Suggested: Keep"
        template = prefix + "\nB | scope | HQ | 0m | {} | Suggested: Keep\n+1 more"
        question = "界" * 280
        question += "x" * (1023 - len(template.format(question).encode()))
        for value, expected in ((question, template.format(question)), (question + "x", prefix + "\n+2 more")):
            snapshot["rows"] = [None, row | {"id": "A"}, row | {"id": "B", "question": value}, row]
            document = render_snapshot(snapshot, 1000)
            text = html.unescape(document.split("<pre>")[1].split("</pre>")[0])
            self.assertLess(len(text.encode()), 1024)
            self.assertEqual(text, expected)

    def test_visible_times_at_generation_and_cutoff(self):
        cases = (
            (1766540000, "8:33:20 PM EST, Tue Dec 23 (01:33:20 UTC)", "8:48:20 PM EST"),
            (1766551800, "11:50:00 PM EST, Tue Dec 23 (04:50:00 UTC)", "12:05:00 AM EST, Wed Dec 24"),
            (1741503000, "1:50:00 AM EST, Sun Mar 9 (06:50:00 UTC)", "3:05:00 AM EDT"),
            (1762062600, "1:50:00 AM EDT, Sun Nov 2 (05:50:00 UTC)", "1:05:00 AM EST"),
        )
        for generated, checked, expiry in cases:
            for age, rows in ((0, []), (900, _snapshot()["rows"]), (900, [None])):
                with self.subTest(generated=generated, age=age, rows=rows):
                    snapshot = {"generated": generated, "rows": rows, "resolved": []}
                    now = generated + age
                    document = render_snapshot(snapshot, now)
                    self.assert_read_only(document)
                    self.assertIn(
                        f"<body><div>Checked {checked}</div>"
                        f"<div>Good until {expiry}. After that, reload.</div><pre>",
                        document,
                    )
                    self.assertEqual(_pre(document), _pre(digest_html(rows, [], now)))

    def test_unrepresentable_generation_or_expiry_is_unavailable(self):
        for generated in (10**100, 253402300799):
            with self.subTest(generated=generated):
                snapshot = _snapshot() | {"generated": generated}
                self.assertEqual(render_snapshot(snapshot, generated), render_snapshot(None, generated))

    def test_oracle_and_freshness_boundaries(self):
        for age in (-1, 0, 900, 901):
            with self.subTest(age=age):
                snapshot = _snapshot() | {"generated": 1000 - age}
                document = render_snapshot(snapshot, 1000)
                self.assert_read_only(document)
                if age in (0, 900):
                    self.assertIn("<pre>Pending 1\nD7 | scope | HQ | 0m | Keep both? | Suggested: Keep</pre>", document)
                else:
                    self.assertEqual(document, render_snapshot(None, 1000))

    def test_empty_and_fully_resolved(self):
        for snapshot in (_snapshot() | {"rows": []},
                         _snapshot() | {"resolved": [{"id": "D7", "updated": 950}]}):
            with self.subTest(snapshot=snapshot):
                document = render_snapshot(snapshot, 1000)
                self.assertIn("<pre>No decisions pending</pre>", document)
                self.assertEqual(_pre(document), _pre(digest_html(snapshot["rows"], snapshot["resolved"], 1000)))

    def test_duplicate_and_reopened_requests_without_mutation(self):
        snapshot = _snapshot()
        row = snapshot["rows"][0]
        snapshot["rows"].extend([
            row | {"updated": 949, "question": "Old?"},
            row | {"id": "D8", "kind": "production"},
            row | {"id": "D9", "question": "Closed?"},
        ])
        snapshot["resolved"].append({"id": "D9", "updated": 951})
        before = deepcopy(snapshot)
        document = render_snapshot(snapshot, 1000)
        self.assertIn("<pre>Pending 2\nD8 | production", document)
        self.assertEqual(document.count("D7 |"), 1)
        self.assertNotIn("Old?", document)
        self.assertNotIn("Closed?", document)
        self.assertEqual(snapshot, before)

    def test_current_html_is_escaped_and_private_fields_omitted(self):
        snapshot = _snapshot()
        question = """</pre><script>alert("x" & 'y')</script><form><pre>"""
        snapshot["rows"][0].update(question=question, private="secret", action='<a href="go">Accept all</a>')
        document = render_snapshot(snapshot, 1000)
        self.assert_read_only(document)
        self.assertIn(html.escape(question), document)
        self.assertNotIn("secret", document)
        self.assertNotIn("Accept all", document)

    def test_preserves_whole_item_utf8_budget(self):
        row = _snapshot()["rows"][0]
        rows = [row | {"id": key, "question": "é" * 300} for key in "ABC"]
        document = render_snapshot({"generated": 0, "rows": rows, "resolved": []}, 900)
        self.assertEqual(_pre(document), _pre(digest_html(rows, [], 900)))
        self.assertIn("\n+2 more</pre>", document)

    def test_invalid_envelopes_are_static_and_leak_nothing(self):
        payload = '</pre><script>secret()</script><img src="tracker">'
        snapshot = _snapshot()
        snapshot["rows"][0]["question"] = payload
        snapshot["resolved"][0]["id"] = payload
        unavailable = render_snapshot(None, 100)
        self.assert_read_only(unavailable)
        self.assertEqual(unavailable, (
            '<!DOCTYPE html>\n<html lang="en"><head>\n'
            '<meta charset="UTF-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            "<title>Decision digest</title>\n"
            "</head><body><pre>Decisions unavailable</pre></body></html>"
        ))
        self.assertNotIn("secret", unavailable)
        self.assertNotIn("D7", unavailable)

        invalid = [None, payload, [snapshot], snapshot | {"extra": payload}]
        for key in snapshot:
            invalid.append({k: v for k, v in snapshot.items() if k != key})
        for key in ("rows", "resolved"):
            for value in (None, payload, {}, ()):
                invalid.append(snapshot | {key: value})
        for generated in (None, payload, 100.0, True, False, -1, 101):
            invalid.append(snapshot | {"generated": generated})

        for envelope in invalid:
            with self.subTest(envelope=envelope):
                before = deepcopy(envelope)
                self.assertEqual(render_snapshot(envelope, 100), unavailable)
                self.assertEqual(envelope, before)

        for now in (None, payload, 100.0, True, False, 901):
            with self.subTest(now=now):
                self.assertEqual(render_snapshot(snapshot | {"generated": 0}, now), unavailable)
