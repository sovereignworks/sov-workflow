"""Unit tests for the generalized optional Simulated-User Beta Tester ('Lunduke Loop')."""
from __future__ import annotations

import unittest

from sov_workflow.beta_tester import (
    render_beta_report_html,
    validate_beta_critique,
    validate_persona_spec,
)


class BetaTesterTest(unittest.TestCase):
    def test_persona_spec_validation(self) -> None:
        good = {
            "persona_name": "Ken-Sim",
            "persona_role": "Fantasy Novelist",
            "persona_voice": "Direct, practical writer who hates losing prose",
            "goals": ["Write a Hero's Journey scene and switch outlines safely"],
            "journeys": [
                {
                    "name": "Desktop Writing Session",
                    "viewport": {"width": 1440, "height": 900},
                    "steps": [{"action": "goto", "url": "/"}, {"action": "assert_text", "text": "Stories"}],
                }
            ],
        }
        ok, errs = validate_persona_spec(good)
        self.assertTrue(ok, errs)

        bad = {**good, "journeys": [{"name": "Bad", "steps": [{"action": "eval_arbitrary_js"}]}]}
        ok_b, errs_b = validate_persona_spec(bad)
        self.assertFalse(ok_b)
        self.assertTrue(any("eval_arbitrary_js" in e for e in errs_b))

    def test_critique_validation_and_csp_safe_html_render(self) -> None:
        critique = {
            "verdict": "POLISH_NEEDED",
            "persona_score_10": 8.5,
            "persona_summary": "Writing prose felt crisp, though one tooltip clipped <script>alert(1)</script>.",
            "wins": ["Outline switching kept every scene intact"],
            "bugs": [],
            "ux_friction": [{"title": "Tooltip edge", "suggestion": "Clamp to viewport"}],
            "stage8_feedback": "Tighten tooltip positioning and add keyboard shortcut hint.",
        }
        ok, errs = validate_beta_critique(critique)
        self.assertTrue(ok, errs)

        bad_c = {**critique, "verdict": "MAYBE", "persona_score_10": 15}
        ok_bad, errs_bad = validate_beta_critique(bad_c)
        self.assertFalse(ok_bad)
        self.assertGreaterEqual(len(errs_bad), 2)

        html_out = render_beta_report_html({
            "program": "CODEX",
            "uat_url": "http://sov-apps:8091",
            "model": "claude/anthropic-sub/claude-fable-5-2",
            "call_id": "abc123",
            "generated_at": "2026-12-09T16:45:00+00:00",
            "persona": {"persona_name": "Ken-Sim", "persona_role": "Fantasy Novelist"},
            "telemetry": {"journeys": [{"name": "Desktop", "viewport": "1440x900", "ok": True, "steps_passed": 5, "steps_total": 5, "overflow_px": 0}], "screenshots": []},
            "critique": critique,
        })
        self.assertIn("Ken-Sim", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
        self.assertNotIn("<script>alert(1)</script>", html_out)


if __name__ == "__main__":
    unittest.main()
