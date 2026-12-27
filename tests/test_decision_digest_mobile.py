import unittest
from copy import deepcopy

from decision_digest import render_text


def _pair(question, **fields):
    request = {"id": "A", "kind": "scope", "owner": "Lee", "question": question, "default": "Wait"}
    return request | fields, 7


class MobileTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(render_text([]), "No decisions pending")

    def test_warning_with_no_pending_or_no_room_for_first_item(self):
        warning = "Not shown: 12 (unrecognized)"
        self.assertEqual(render_text([], rejected_count=12), warning)
        pairs = [_pair("界" * 315), _pair("Short?")]
        self.assertIn("A | scope", render_text(pairs))
        self.assertEqual(render_text(pairs, rejected_count=12), warning + "\nPending 2\n+2 more")

    def test_normalizes_values_preserves_order_and_leaves_inputs_unchanged(self):
        pairs = [
            _pair(
                "  Can\n we\t proceed? ", id=" B  2 ", kind=" scope ", owner=" Lee\u2003 Kim ", default=" Ask\r\nlater "
            ),
            _pair("Ready?", urgency="critical", action_link="https://example.invalid/go", auto_accept=True),
        ]
        before = deepcopy(pairs)
        self.assertEqual(
            render_text(pairs),
            "Pending 2\nB 2 | scope | Lee Kim | 7m | Can we proceed? | Suggested: Ask later"
            "\nA | scope | Lee | 7m | Ready? | Suggested: Wait",
        )
        self.assertEqual(pairs, before)

    def test_embedded_action_link_and_auto_accept_text(self):
        self.assertEqual(
            render_text([_pair("See https://example.invalid/approve", default="Auto-accept")]),
            "Pending 1\nA | scope | Lee | 7m | See [removed] | Suggested: [removed]",
        )

    def test_utf8_boundary_without_footer(self):
        template = "Pending 1\nA | scope | Lee | 7m | {} | Suggested: Wait"
        question = "é" * 480 + "x" * (1023 - len(template.format("")) - 960)
        expected = template.format(question)
        self.assertEqual(len(expected.encode()), 1023)
        self.assertEqual(render_text([_pair(question)]), expected)
        self.assertEqual(render_text([_pair(question + "x")]), "Pending 1\n+1 more")

    def test_maximal_prefix_includes_footer_and_never_skips_an_item(self):
        template = (
            "Pending 12\nA | scope | Lee | 7m | First? | Suggested: Wait"
            "\nA | scope | Lee | 7m | {} | Suggested: Wait\n+10 more"
        )
        question = "x" * (1023 - len(template.format("")))
        tail = [_pair("Short?") for _ in range(10)]
        self.assertEqual(render_text([_pair("First?"), _pair(question), *tail]), template.format(question))
        self.assertEqual(
            render_text([_pair("First?"), _pair(question + "x"), *tail]),
            "Pending 12\nA | scope | Lee | 7m | First? | Suggested: Wait\n+11 more",
        )
