"""Real-boundary unit tests for sov_workflow.optimizer (`sov-opt` anti-cheat & hill-climbing)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sov_workflow.optimizer import _normalize_rel, render_opt_markdown, run_optimizer


class SovOptimizerTests(unittest.TestCase):
    def test_hill_climber_rejects_cheat_reverts_broken_and_compounds_wins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            (repo / "algo.py").write_text(
                "def compute(n: int) -> int:\n"
                "    # baseline slow O(n^2) sum\n"
                "    total = 0\n"
                "    for i in range(n):\n"
                "        for _ in range(n):\n"
                "            total += 1\n"
                "    return total\n",
                encoding="utf-8",
            )
            (repo / "test_algo.py").write_text(
                "from algo import compute\n"
                "assert compute(5) == 25\n"
                "assert compute(12) == 144\n",
                encoding="utf-8",
            )
            (repo / "bench_algo.py").write_text(
                "from algo import compute\n"
                "val = compute(200)\n"
                "assert val == 40000\n"
                "# Deterministic synthetic metric based on source complexity to avoid CPU timing flake\n"
                "import pathlib\n"
                "src = pathlib.Path('algo.py').read_text()\n"
                "score = 100.0 if 'for i in range' in src else (20.0 if 'sum(' in src else 5.0)\n"
                "print(f'METRIC: {score}')\n"
                "print('PROFILE: compute 99.9%')\n",
                encoding="utf-8",
            )

            round_idx = {"n": 0}

            def fake_call(_url: str, _tok: str, payload: dict[str, Any]) -> dict[str, Any]:
                round_idx["n"] += 1
                n = round_idx["n"]
                self.assertIn("PROFILE", payload["prompt"])
                self.assertTrue(set(payload).issubset({"prompt", "select", "deadline_s", "wait_s"}))
                if n == 1:
                    # Attempt 1: CHEAT — tries to edit immutable test file -> MUST be rejected!
                    ans = {"hypothesis": "cheat test", "edits": [{"path": "test_algo.py", "content": "assert True\n"}]}
                elif n == 2:
                    # Attempt 2: BROKEN — breaks correctness -> MUST revert!
                    ans = {"hypothesis": "broken shortcut", "edits": [{"path": "algo.py", "content": "def compute(n: int) -> int:\n    return 0\n"}]}
                elif n == 3:
                    # Attempt 3: REAL WIN 1 (100 -> 20, 5x faster!) -> MUST keep!
                    ans = {"hypothesis": "O(n) sum", "edits": [{"path": "algo.py", "content": "def compute(n: int) -> int:\n    return sum(n for _ in range(n))\n"}]}
                elif n == 4:
                    # Attempt 4: TRANSIENT AGENT EXCEPTION -> MUST be contained & keep prior win!
                    raise RuntimeError("transient_http_502")
                else:
                    # Attempt 5: REAL WIN 2 (20 -> 5, 20x faster!) -> MUST compound on Win 1!
                    ans = {"hypothesis": "O(1) formula", "edits": [{"path": "algo.py", "content": "def compute(n: int) -> int:\n    return n * n\n"}]}
                return {"id": f"c{n}", "state": "done", "answer": f"```json\n{json.dumps(ans)}\n```"}

            rep = run_optimizer(
                repo_dir=repo,
                target_files=["algo.py"],
                test_cmd=[sys.executable, "test_algo.py"],
                bench_cmd=[sys.executable, "bench_algo.py"],
                goal="Make compute 10x faster",
                select={"client": "codex", "model": "gpt-6.3-astra"},
                direction="lower",
                min_gain_pct=5.0,
                target_factor=10.0,
                trials=2,
                warmup=0,
                max_rounds=5,
                token="fake-tok",
                call_fn=fake_call,
            )
            self.assertEqual(rep["status"], "ok")
            self.assertEqual(rep["baseline_metric"], 100.0)
            self.assertEqual(rep["best_metric"], 5.0)
            self.assertEqual(rep["total_gain_factor"], 20.0)
            self.assertTrue(rep["goal_achieved"])
            self.assertEqual([r["decision"] for r in rep["rounds"]], [
                "reverted_disallowed_path",
                "reverted_test_failed",
                "kept",
                "reverted_agent_error",
                "kept",
            ])
            self.assertIn("return n * n", rep["patch"])
            md = render_opt_markdown(rep)
            self.assertIn("20.0×", md)

    def test_normalize_rel_preserves_dotfiles_and_rejects_forbidden_or_abs(self) -> None:
        self.assertEqual(_normalize_rel("./.env.example"), ".env.example")
        self.assertEqual(_normalize_rel("././sub/algo.py"), "sub/algo.py")
        for bad in ("/etc/passwd", ".github/workflows/ci.yml", "./.sovworks/config", "../escape.py", ""):
            with self.assertRaises(ValueError):
                _normalize_rel(bad)


if __name__ == "__main__":
    unittest.main()
