"""Real-boundary tests for sov_workflow SOTA 3-stage Council deliberation."""
from __future__ import annotations

import json
import unittest

from sov_workflow.council import run_sota_deliberation
from sov_workflow.council_deliberation import (
    anonymize_and_shuffle_seats,
    build_peer_review_prompt,
    compute_borda_leaderboard,
    parse_peer_ranking,
)


class TestSovWorkflowCouncil(unittest.TestCase):
    def test_anonymize_redacts_models_keeps_codex_meta_and_order_invariant(self) -> None:
        seats = [
            {"family": "openai", "ok": True, "answer": "As GPT-6.2-sol from OpenAI, check codex locks."},
            {"family": "anthropic", "ok": True, "answer": "As Claude Opus, check auth."},
            {"family": "xai", "ok": True, "answer": "Grok here: check SQL."},
            {"family": "meta", "ok": True, "answer": "As Llama-4.1 from Meta, check CSRF."},
        ]
        l1, m1 = anonymize_and_shuffle_seats(seats, reviewer_family="anthropic", seed="s1")
        l2, m2 = anonymize_and_shuffle_seats(list(reversed(seats)), reviewer_family="anthropic", seed="s1")
        self.assertEqual(l1, l2)
        self.assertEqual(m1, m2)
        prompt = build_peer_review_prompt(topic="Arch", labeled_responses=l1)
        self.assertIn("codex locks", prompt)
        self.assertIn("Meta", prompt)
        for leaked in ("openai", "gpt-6.2-sol", ".2-sol", "grok", "llama"):
            self.assertNotIn(leaked, prompt.lower())

    def test_parser_safety_and_partial_borda(self) -> None:
        huge = "9" * 400
        parsed = parse_peer_ranking(
            f'{{"rankings": 5, "scores": {{"Response A": NaN, "Response B": 0, "Response C": 9, "Response D": {huge}}}, "unique_catches": "str"}}',
            {"Response A", "Response B", "Response C", "Response D"},
        )
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["scores"], {"Response B": 1.0, "Response C": 9.0})
        board = compute_borda_leaderboard([{
            "ok": True,
            "label_to_family": {"Response A": "openai", "Response B": "anthropic", "Response C": "xai"},
            "rankings": ["Response C"],
            "scores": {"Response C": 9.0},
        }])
        self.assertEqual(board[0]["family"], "xai")
        self.assertEqual(board[0]["borda_points"], 3)

    def test_three_stage_deliberation_and_chair_alias(self) -> None:
        seen_sels: list[dict | None] = []

        def fake_call(fam: str, text: str, sel: dict | None) -> dict:
            seen_sels.append(sel)
            if "blind multi-family engineering council" in text:
                ans = json.dumps({
                    "rankings": ["Response A"],
                    "scores": {"Response A": 9},
                    "unique_catches": ["Solitary catch"],
                    "disagreements": [],
                })
            elif "You are the Chairman" in text:
                ans = "## 1. Consensus Verdict\nOK\n## 2. Resolved Contradictions\nNone\n## 3. Explicit Minority Report\n- Catch"
            else:
                ans = f"Seat analysis {fam}"
            return {"family": fam, "ok": True, "state": "done", "answer": ans, "call_id": f"c_{len(seen_sels)}", "lane_key": fam}

        rep = run_sota_deliberation(
            topic="Eval", prompt="Review stack", families=("openai", "anthropic", "xai"),
            seat_call_fn=fake_call, chair_alias="blueprint_architect", seed="fixed",
        )
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["chairman_ok"])
        self.assertEqual(seen_sels[-1], {"alias": "blueprint_architect"})
        self.assertEqual(len(rep["peer_reviews"]), 3)


if __name__ == "__main__":
    unittest.main()
