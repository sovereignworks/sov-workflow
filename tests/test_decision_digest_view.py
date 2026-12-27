import html
import unittest
from copy import deepcopy

from decision_digest import digest_html


def _row(request_id, **fields):
    return {
        "id": request_id,
        "source": "inbox",
        "state": "waiting-mark",
        "kind": "scope",
        "updated": 60,
        "owner": "Lee",
        "question": "Ready?",
        "default": "Wait",
    } | fields


class ViewTests(unittest.TestCase):
    def test_empty_mobile_document(self):
        document = digest_html([], [], 180)
        self.assertTrue(document.startswith("<!DOCTYPE html>"))
        self.assertIn('<meta charset="UTF-8">', document)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', document)
        self.assertIn("<pre>No decisions pending</pre>", document)
        self.assertTrue(document.endswith("</body></html>"))

    def test_untrusted_text_is_escaped_once_inside_one_read_only_pre(self):
        question = """</pre><script>alert("x" & 'y')</script><form><pre>"""
        row = _row(
            "A&B",
            owner="<Lee>",
            question=question,
            default="&lt;wait&gt;",
            action_link='<a href="go"><img src="tracker"></a>',
        )
        document = digest_html([row], [], 180)
        expected = f"Pending 1\nA&B | scope | <Lee> | 2m | {question} | Suggested: &lt;wait&gt;"
        self.assertIn(f"<pre>{html.escape(expected)}</pre>", document)
        self.assertEqual(document.count("<pre>"), 1)
        self.assertEqual(document.count("</pre>"), 1)
        for forbidden in ("<script", "<form", "href=", "src=", "<link", "<img", "<iframe", "url(", "@import"):
            self.assertNotIn(forbidden, document.lower())

    def test_latest_pending_requests_in_priority_order_without_mutation(self):
        rows = [
            _row("A", urgency="critical", secret="hidden"),
            _row("B", question="Old?"),
            _row("B", source="board", updated=120, kind="production"),
            _row("C"),
            _row("D", state="closed"),
        ]
        resolved = [{"id": "B", "updated": 119}, {"id": "C", "updated": 60}]
        before = deepcopy((rows, resolved))
        document = digest_html(rows, resolved, 180)
        self.assertIn(
            "<pre>Not shown: 1 (unrecognized)\nPending 2\nB | production | Lee | 1m | Ready? | Suggested: Wait"
            "\nA | scope | Lee | 2m | Ready? | Suggested: Wait</pre>",
            document,
        )
        self.assertNotIn("hidden", document)
        self.assertEqual((rows, resolved), before)

    def test_overflow_counts_whole_items_in_utf8(self):
        question = "é" * 300
        rows = [_row(key, question=question) for key in "ABC"]
        document = digest_html(rows, [], 180)
        text = document.split("<pre>")[1].split("</pre>")[0]
        self.assertEqual(text, f"Pending 3\nA | scope | Lee | 2m | {question} | Suggested: Wait\n+2 more")
        self.assertLess(len(text.encode("utf-8")), 1024)
