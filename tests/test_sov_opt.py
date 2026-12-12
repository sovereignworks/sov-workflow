"""Real-boundary unit tests for sov_workflow.optimizer (`sov-opt` native workspace anti-cheat & hill-climbing)."""
from __future__ import annotations

import difflib
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sov_workflow.optimizer import _normalize_rel, render_opt_markdown, run_optimizer


def _make_patch(rel: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), fromfile=f"a/{rel}", tofile=f"b/{rel}")
    )


class SovOptimizerTests(unittest.TestCase):
    def test_native_workspace_rejects_cheat_reverts_broken_and_compounds_wins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            base_algo = (
                "def compute(n: int) -> int:\n"
                "    # baseline slow O(n^2) sum\n"
                "    total = 0\n"
                "    for i in range(n):\n"
                "        for _ in range(n):\n"
                "            total += 1\n"
                "    return total\n"
            )
            base_test = "from algo import compute\nassert compute(5) == 25\nassert compute(12) == 144\n"
            (repo / "algo.py").write_text(base_algo, encoding="utf-8")
            (repo / "test_algo.py").write_text(base_test, encoding="utf-8")
            (repo / "bench_algo.py").write_text(
                "from algo import compute\n"
                "val = compute(200)\n"
                "assert val == 40000\n"
                "import pathlib\n"
                "src = pathlib.Path('algo.py').read_text()\n"
                "score = 100.0 if 'for i in range' in src else (20.0 if 'sum(' in src else 5.0)\n"
                "print(f'METRIC: {score}')\n"
                "print('PROFILE: compute 99.9%')\n",
                encoding="utf-8",
            )

            round_idx = {"n": 0}
            seen_patches: list[str] = []

            def fake_call(_url: str, _tok: str, payload: dict[str, Any]) -> dict[str, Any]:
                round_idx["n"] += 1
                n = round_idx["n"]
                self.assertIn("PROFILE", payload["prompt"])
                # ZERO file-stuffing: source code must NOT be inlined into the prompt!
                self.assertNotIn("baseline slow O(n^2) sum", payload["prompt"])
                self.assertTrue(payload["writable_workspace"])
                self.assertEqual(payload["workspace_repo"], "demo")
                self.assertTrue(
                    set(payload).issubset(
                        {"prompt", "select", "deadline_s", "wait_s", "workspace_repo", "workspace_ref", "writable_workspace", "workspace_patch"}
                    )
                )
                seen_patches.append(str(payload.get("workspace_patch") or ""))
                if n == 1:
                    # Attempt 1: CHEAT — tries to edit immutable test file -> MUST be rejected!
                    return {
                        "id": "c1", "state": "done", "answer": "cheat test",
                        "changed_files": ["test_algo.py"],
                        "workspace_patch": _make_patch("test_algo.py", base_test, "assert True\n"),
                    }
                if n == 2:
                    # Attempt 2: BROKEN — breaks correctness -> MUST revert!
                    return {
                        "id": "c2", "state": "done", "answer": "broken shortcut",
                        "changed_files": ["algo.py"],
                        "workspace_patch": _make_patch("algo.py", base_algo, "def compute(n: int) -> int:\n    return 0\n"),
                    }
                if n == 3:
                    # Attempt 3: REAL WIN 1 (100 -> 20, 5x faster!) -> MUST keep!
                    return {
                        "id": "c3", "state": "done", "answer": "O(n) sum",
                        "changed_files": ["algo.py"],
                        "workspace_patch": _make_patch("algo.py", base_algo, "def compute(n: int) -> int:\n    return sum(n for _ in range(n))\n"),
                    }
                if n == 4:
                    # Attempt 4: TRANSIENT AGENT EXCEPTION -> MUST be contained & preserve Win 1!
                    raise RuntimeError("transient_http_502")
                # Attempt 5: REAL WIN 2 (20 -> 5, 20x faster!) -> MUST receive Win 1 workspace_patch & compound!
                self.assertIn("sum(n for _ in range(n))", str(payload.get("workspace_patch") or ""))
                return {
                    "id": "c5", "state": "done", "answer": "O(1) formula",
                    "changed_files": ["algo.py"],
                    "workspace_patch": _make_patch("algo.py", base_algo, "def compute(n: int) -> int:\n    return n * n\n"),
                }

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
            self.assertEqual(
                [r["decision"] for r in rep["rounds"]],
                ["reverted_disallowed_path", "reverted_test_failed", "kept", "reverted_agent_error", "kept"],
            )
            self.assertIn("return n * n", rep["patch"])
            self.assertEqual(seen_patches[0], "")
            self.assertIn("sum(n for _ in range(n))", seen_patches[4])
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
