"""Tests for exact-SHA durable PR-merge dependency auto-wake watcher."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def test_later_rule_fetch_failure_persists_earlier_receipt(self) -> None:
        mod = _load()
        r1 = {"id": "r1", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD, "body": "{merge_sha}"}
        r2 = {"id": "r2", "repo": "sovereignworks/demo", "pr_number": 2, "expected_head_sha": HEAD_GOOD, "body": "{merge_sha}"}
        pr_ok = {"state": "closed", "merged": True, "head": {"sha": HEAD_GOOD}, "merge_commit_sha": MERGE_SHA}
        sent: list[str] = []

        def fake_fetch(_repo: str, num: int) -> dict:
            if num == 2:
                raise TimeoutError("gh api timed out")
            return pr_ok

        def fake_fire(rule: dict, _ms: str, _hs: str) -> tuple[bool, str]:
            sent.append(rule["id"])
            return True, "ok"

        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            res1 = mod.evaluate_rules([r1, r2], state_file=state, fetch_pr=fake_fetch, fire_action=fake_fire)
            self.assertEqual([x["status"] for x in res1["results"]], ["fired", "fetch_error"])
            self.assertEqual(sent, ["r1"])

            # Second tick must NOT re-fire r1 even while r2 still fails to fetch
            res2 = mod.evaluate_rules([r1, r2], state_file=state, fetch_pr=fake_fetch, fire_action=fake_fire)
            self.assertEqual([x["status"] for x in res2["results"]], ["skipped_already_fired", "fetch_error"])
            self.assertEqual(sent, ["r1"])

    def test_post_handoff_mcp_validates_strict_tool_envelope(self) -> None:
        mod = _load()
        rule = {"id": "r1", "repo": "sovereignworks/demo", "pr_number": 10, "expected_head_sha": HEAD_GOOD, "body": "merged {merge_sha}"}

        class _FakeResp:
            def __init__(self, payload: dict, status: int = 200) -> None:
                self.status = status
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

        with tempfile.TemporaryDirectory() as td:
            tok_file = Path(td) / "tok"
            tok_file.write_text("dummy-token\n", encoding="utf-8")
            with mock.patch.object(mod, "AGILE_TOKEN_FILE", tok_file):
                bad_cases = [
                    {"jsonrpc": "2.0", "id": 1, "result": {}},
                    {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}},
                    {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}], "isError": True}},
                    {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "not-json"}], "isError": False}},
                    {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": "x"})}], "isError": False}},
                    {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}},
                ]
                for payload in bad_cases:
                    with mock.patch.object(mod.urllib.request, "urlopen", return_value=_FakeResp(payload)):
                        ok, _detail = mod._post_handoff_mcp(rule, MERGE_SHA, HEAD_GOOD)
                        self.assertFalse(ok, msg=f"Should reject {payload}")

                good = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True, "result": {"id": "h1"}})}], "isError": False}}
                with mock.patch.object(mod.urllib.request, "urlopen", return_value=_FakeResp(good)):
                    ok, detail = mod._post_handoff_mcp(rule, MERGE_SHA, HEAD_GOOD)
                    self.assertEqual((ok, detail), (True, "ok"))

    def test_corrupt_state_invalid_config_malformed_rule_and_unreadable_token(self) -> None:
        import os

        mod = _load()
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            state = td / "state.json"
            cfg = td / "cfg.json"

            # Corrupt state file MUST fail closed instead of resetting fired receipts
            state.write_text("{corrupt json", encoding="utf-8")
            cfg.write_text(json.dumps({"rules": []}), encoding="utf-8")
            self.assertEqual(mod.main(["--config", str(cfg), "--state", str(state)]), 1)

            # Non-dict JSON config MUST fail loudly
            state.unlink()
            cfg.write_text("[]", encoding="utf-8")
            self.assertEqual(mod.main(["--config", str(cfg), "--state", str(state)]), 1)

            # Malformed rules (including non-dict and bad body template) are refused individually without aborting later healthy rules
            pr_ok = {"state": "closed", "merged": True, "head": {"sha": HEAD_GOOD}, "merge_commit_sha": MERGE_SHA}
            res = mod.evaluate_rules(
                [
                    None,
                    {"id": [], "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD},
                    {"id": "bad-repo-type", "repo": ["a/b"], "pr_number": 1, "expected_head_sha": HEAD_GOOD},
                    {"id": "bad-body-type", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD, "body": ["x"]},
                    {"repo": "sovereignworks/demo"},
                    {"id": "bad-pr", "repo": "sovereignworks/demo", "pr_number": 0, "expected_head_sha": HEAD_GOOD},
                    {"id": "bad-bool", "repo": "sovereignworks/demo", "pr_number": True, "expected_head_sha": HEAD_GOOD},
                    {"id": "bad-float", "repo": "sovereignworks/demo", "pr_number": 1.9, "expected_head_sha": HEAD_GOOD},
                    {"id": "bad-inf", "repo": "sovereignworks/demo", "pr_number": float("inf"), "expected_head_sha": HEAD_GOOD},
                    {"id": "bad-tpl", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD, "body": "{missing}"},
                    {"id": "bad-attr", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD, "body": "{repo.missing}"},
                    {"id": "bad-idx", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD, "body": "{pr_number[0]}"},
                    {"id": "bad-chr", "repo": "sovereignworks/demo", "pr_number": 1114112, "expected_head_sha": HEAD_GOOD, "body": "{pr_number:c}"},
                    {"id": "bad-sha", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": "short"},
                    {"id": "good-after", "repo": "sovereignworks/demo", "pr_number": 2, "expected_head_sha": HEAD_GOOD, "body": "ok {merge_sha}"},
                ],
                state_file=state,
                fetch_pr=lambda _r, _n: pr_ok,
                fire_action=lambda *_a: (True, "ok"),
            )
            self.assertEqual(res["rule_count"], 15)
            self.assertEqual(
                [r["status"] for r in res["results"]],
                ["refused_invalid_rule"] * 13 + ["refused_invalid_expected_sha", "fired"],
            )

            # Preserves exact receipt key for IDs with surrounding whitespace (no re-fire on upgrade)
            ws_state = td / "ws_state.json"
            ws_state.write_text(
                json.dumps({"fired": {f" r1 :sovereignworks/demo#1:{MERGE_SHA}": {"fired_at": "t", "head_sha": HEAD_GOOD, "merge_sha": MERGE_SHA}}}),
                encoding="utf-8",
            )
            ws_res = mod.evaluate_rules(
                [{"id": " r1 ", "repo": "sovereignworks/demo", "pr_number": 1, "expected_head_sha": HEAD_GOOD, "body": "{merge_sha}"}],
                state_file=ws_state,
                fetch_pr=lambda _r, _n: pr_ok,
                fire_action=lambda *_a: (_ for _ in ()).throw(AssertionError("must not re-fire")),
            )
            self.assertEqual(ws_res["results"][0]["status"], "skipped_already_fired")

            # Unreadable token file returns (False, "PermissionError") instead of crashing
            if os.geteuid() != 0:
                tok = td / "tok"
                tok.write_text("secret\n", encoding="utf-8")
                os.chmod(tok, 0)
                try:
                    with mock.patch.object(mod, "AGILE_TOKEN_FILE", tok):
                        self.assertEqual(
                            mod._post_handoff_mcp({"id": "r1", "repo": "a/b", "pr_number": 1, "body": "x"}, MERGE_SHA, HEAD_GOOD),
                            (False, "PermissionError"),
                        )
                finally:
                    os.chmod(tok, 0o600)


if __name__ == "__main__":
    unittest.main()
