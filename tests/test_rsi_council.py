"""Unit and real-boundary tests for sov-rsi v0 (Bounded Proof-Gated RSI Council)."""
from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sov_workflow.rsi_council import main as rsi_main
from sov_workflow.rsi_council import run_rsi_council, verify_lane_a_candidate
from sov_workflow.rsi_dossier import SCHEMA_VERSION, render_morning_dossier

_GOOD_PATCH = """diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -1,2 +1,2 @@
 def add(a: int, b: int) -> int:
-    return a - b
+    return a + b
"""

_POC_SCRIPT = """import os, sys
sys.path.insert(0, os.environ["RSI_REPO_DIR"])
import calc
assert calc.add(2, 3) == 5, f"expected 5 got {calc.add(2, 3)}"
print("GREEN_OK")
"""


def _make_sample_repo(parent: Path, name: str = "sample-repo") -> Path:
    repo = parent / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    return repo


class TestRsiCouncil(unittest.TestCase):
    def test_verify_lane_a_red_to_green_and_patch_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_sample_repo(Path(td))
            before_tmp = set(Path("/tmp").glob("sov-rsi-*"))

            ok_res = verify_lane_a_candidate(
                repo_dir=repo,
                patch_text=_GOOD_PATCH,
                verify_script=_POC_SCRIPT,
                gate_cmds=[[sys.executable, "-c", "import calc; assert calc.add(1, 1) == 2"]],
            )
            self.assertTrue(ok_res["ok"], ok_res)
            self.assertNotEqual(ok_res["red_rc"], 0)
            self.assertEqual(ok_res["green_rc"], 0)
            self.assertTrue(ok_res["gates_ok"])
            self.assertEqual(ok_res["diff_stat"], "+1/-1")
            # Original source repo must remain untouched; throwaway clone cleaned up.
            self.assertIn("return a - b", (repo / "calc.py").read_text(encoding="utf-8"))
            self.assertEqual(set(Path("/tmp").glob("sov-rsi-*")), before_tmp)

            # Tautological script (passes on unpatched base) must be rejected.
            taut = verify_lane_a_candidate(
                repo_dir=repo,
                patch_text=_GOOD_PATCH,
                verify_script="print('always ok')\n",
            )
            self.assertFalse(taut["ok"])
            self.assertEqual(taut["stage"], "red_not_reproduced")

            # Failing immutable repo gate must reject candidate.
            bad_gate = verify_lane_a_candidate(
                repo_dir=repo,
                patch_text=_GOOD_PATCH,
                verify_script=_POC_SCRIPT,
                gate_cmds=[[sys.executable, "-c", "import sys; sys.exit(3)"]],
            )
            self.assertFalse(bad_gate["ok"])
            self.assertEqual(bad_gate["stage"], "repo_gate_failed")

            # Forbidden paths (.github, .., symlink mode 120000) fail closed.
            for bad_patch in (
                "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n",
                "diff --git a/../escape.py b/../escape.py\n--- a/../escape.py\n+++ b/../escape.py\n",
                "diff --git a/link b/link\nnew file mode 120000\n",
            ):
                guarded = verify_lane_a_candidate(repo_dir=repo, patch_text=bad_patch, verify_script=_POC_SCRIPT)
                self.assertFalse(guarded["ok"])
                self.assertEqual(guarded["stage"], "patch_guard")

    def test_council_two_lane_flow_opus_veto_and_breaker_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_sample_repo(root, "sov-shell")
            out_dir = root / "out"
            seen_research: list[str] = []

            def _research(mission: str, repos: list[str]) -> str:
                seen_research.append(f"{mission}:{','.join(repos)}")
                return "Prior art: Builder.io Agent-Native + NovelOS MCP snapshots."

            def _mock_call(_url: str, _tok: str, payload: dict[str, Any]) -> dict[str, Any]:
                prompt = str(payload.get("prompt") or "")
                if "Lead Chair in Cycle" in prompt:
                    self.assertIn("Builder.io Agent-Native", prompt)
                    return {
                        "state": "done",
                        "answer": json.dumps(
                            {
                                "lane_a_targets": [
                                    {"id": "A-01", "repo": "sov-shell", "title": "Fix add sign", "category": "bug", "file": "calc.py", "line": 2, "hypothesis": "subtracts", "minimal_fix_plan": "use +"},
                                    {"id": "A-02", "repo": "sov-shell", "title": "Speculative bloat fix", "category": "improvement", "file": "calc.py", "line": 2, "hypothesis": "bloat", "minimal_fix_plan": "overengineer"},
                                ],
                                "lane_b_extensions": [
                                    {"id": "B-01", "repo": "sov-shell", "title": "Export EPUB chapter validator", "value_prop": "Catches blank exports", "effort": "S", "risk": "low", "next_goal": "/goal Add EPUB validator", "research_refs": ["https://novelos.studio"]},
                                    {"id": "B-02", "repo": "sov-shell", "title": "Distributed Kubernetes mesh", "value_prop": "None for solo user", "effort": "L", "risk": "high", "next_goal": "/goal K8s", "research_refs": []},
                                ],
                            }
                        ),
                    }
                if "implementing Lane A candidate" in prompt:
                    return {
                        "state": "done",
                        "workspace_patch": _GOOD_PATCH,
                        "answer": json.dumps({"summary": "fixed add", "verify_script": _POC_SCRIPT}),
                    }
                if "Simplicity & Anti-Bloat Veto Advisor" in prompt:
                    if "Speculative bloat" in prompt:
                        return {"state": "done", "answer": json.dumps({"verdict": "VETO", "rationale": "YAGNI bloat"})}
                    return {"state": "done", "answer": json.dumps({"verdict": "APPROVE", "rationale": "Tight 1-line bugfix"})}
                if "Adversarial Breaker Advisor" in prompt:
                    return {"state": "done", "answer": json.dumps({"verdict": "PASS", "rationale": "No regressions"})}
                if "lens of: Simplicity" in prompt:
                    return {
                        "state": "done",
                        "answer": json.dumps(
                            {
                                "reviews": [
                                    {"id": "B-01", "verdict": "endorse", "score": 9, "rationale": "High author value, tiny surface"},
                                    {"id": "B-02", "verdict": "veto", "score": 1, "rationale": "Massive solo-operator bloat"},
                                ]
                            }
                        ),
                    }
                return {
                    "state": "done",
                    "answer": json.dumps(
                        {
                            "reviews": [
                                {"id": "B-01", "verdict": "endorse", "score": 8, "rationale": "Low blast radius"},
                                {"id": "B-02", "verdict": "veto", "score": 2, "rationale": "High operational risk"},
                            ]
                        }
                    ),
                }

            dossier = run_rsi_council(
                repos=["sov-shell"],
                mission="Hunt real bugs and high-leverage extensions",
                max_cycles=1,
                research_fn=_research,
                out_dir=out_dir,
                token="dummy-tok",
                repos_root=root,
                call_fn=_mock_call,
            )
            self.assertEqual(dossier["schema_version"], SCHEMA_VERSION)
            self.assertEqual(len(seen_research), 1)
            self.assertEqual(dossier["summary"]["lane_a_verified_count"], 1)
            self.assertEqual(dossier["lane_a_verified"][0]["id"], "A-01")
            self.assertEqual(dossier["summary"]["lane_b_endorsed_count"], 1)
            self.assertEqual(dossier["lane_b_extensions"][0]["id"], "B-01")
            self.assertEqual(dossier["lane_b_extensions"][0]["combined_score"], 8.5)
            self.assertEqual(dossier["summary"]["vetoed_or_rejected_count"], 2)
            self.assertTrue((out_dir / "dossier.json").is_file())
            self.assertTrue((out_dir / "dossier.md").is_file())
            self.assertTrue((out_dir / "lane_a_01_sov-shell.patch").is_file())
            md = render_morning_dossier(dossier)
            self.assertIn("Fix add sign", md)
            self.assertIn("Export EPUB chapter validator", md)
            self.assertIn("Distributed Kubernetes mesh", md)
            # Zero prod repo modification
            self.assertIn("return a - b", (repo / "calc.py").read_text(encoding="utf-8"))

    def test_hard_stopping_empty_cycle_cutoff_and_sandbox_teardown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _make_sample_repo(root, "sov-shell")
            events: list[str] = []

            @contextlib.contextmanager
            def _fake_sandbox(repos_root: Path, start_shell: bool = True):
                events.append(f"enter:{start_shell}")
                try:
                    yield {"sov_shell": {"url": "http://127.0.0.1:19999"}}
                finally:
                    events.append("exit")

            def _empty_call(_url: str, _tok: str, _payload: dict[str, Any]) -> dict[str, Any]:
                return {"state": "done", "answer": json.dumps({"lane_a_targets": [], "lane_b_extensions": []})}

            dossier = run_rsi_council(
                repos=["sov-shell"],
                mission="Verify early cutoff",
                max_cycles=5,
                empty_cycle_limit=2,
                use_live_sandbox=True,
                token="dummy-tok",
                repos_root=root,
                call_fn=_empty_call,
                sandbox_factory=_fake_sandbox,
            )
            self.assertEqual(dossier["stop_reason"], "empty_cycle_cutoff")
            self.assertEqual(dossier["summary"]["cycles_run"], 2)
            self.assertEqual(events, ["enter:True", "exit", "enter:True", "exit"])

    def test_cli_help_parses_cleanly(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            rsi_main(["run", "--help"])
        self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
