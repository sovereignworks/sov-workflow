"""Tests for exact-SHA durable PR-merge dependency auto-wake watcher."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "tools" / "sov-dep-wake"
HEAD_GOOD = "a" * 40
HEAD_BAD = "b" * 40
MERGE_SHA = "c" * 40


def _load():
    loader = importlib.machinery.SourceFileLoader("sov_dep_wake", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("sov_dep_wake", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestDepWake(unittest.TestCase):
    def test_wrong_sha_unmerged_lost_notice_and_repeat_notice(self) -> None:
        mod = _load()
        rule = {
            "id": "r1",
            "repo": "sovereignworks/demo",
            "pr_number": 10,
            "expected_head_sha": HEAD_GOOD,
            "recipient": "neon",
            "topic": "Wake demo#10",
            "body": "merged {merge_sha}",
        }
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            fired: list[tuple[str, str]] = []

            # 1. Open PR -> waiting
            r_open = mod.evaluate_rules([rule], state_file=state, fetch_pr=lambda _r, _n: {"state": "open", "merged": False}, fire_action=lambda *a: (True, "ok"))
            self.assertEqual(r_open["results"][0]["status"], "waiting_not_merged")

            # 2. Merged PR with WRONG head SHA -> refused, never unlocks!
            r_bad = mod.evaluate_rules(
                [rule], state_file=state,
                fetch_pr=lambda _r, _n: {"state": "closed", "merged": True, "head": {"sha": HEAD_BAD}, "merge_commit_sha": MERGE_SHA},
                fire_action=lambda _rl, ms, hs: fired.append((ms, hs)) or (True, "ok"),
            )
            self.assertEqual(r_bad["results"][0]["status"], "refused_wrong_head_sha")
            self.assertEqual(fired, [])

            # 3. Lost notice (action fails) -> NOT recorded, retries next tick!
            pr_ok = {"state": "closed", "merged": True, "head": {"sha": HEAD_GOOD}, "merge_commit_sha": MERGE_SHA}
            r_fail = mod.evaluate_rules([rule], state_file=state, fetch_pr=lambda _r, _n: pr_ok, fire_action=lambda *_a: (False, "URLError"))
            self.assertEqual(r_fail["results"][0]["status"], "retry_action_failed")

            # 4. Retry succeeds -> fires once and persists!
            r_ok = mod.evaluate_rules([rule], state_file=state, fetch_pr=lambda _r, _n: pr_ok, fire_action=lambda _rl, ms, hs: fired.append((ms, hs)) or (True, "ok"))
            self.assertEqual(r_ok["results"][0]["status"], "fired")
            self.assertEqual(fired, [(MERGE_SHA, HEAD_GOOD)])

            # 5. Repeated notice -> skipped, still only 1 firing!
            r_dup = mod.evaluate_rules([rule], state_file=state, fetch_pr=lambda _r, _n: pr_ok, fire_action=lambda _rl, ms, hs: fired.append((ms, hs)) or (True, "ok"))
            self.assertEqual(r_dup["results"][0]["status"], "skipped_already_fired")
            self.assertEqual(len(fired), 1)


if __name__ == "__main__":
    unittest.main()
