"""Real-boundary tests for sov-exam throwaway sandbox, grounding, PoC verification, and comparison."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sov_workflow.exam_runner import main as exam_main
from sov_workflow.exam_runner import run_exam
from sov_workflow.exam_sandbox import ExamSandbox, resolve_repos_root
from sov_workflow.exam_scorecard import (
    compare_exam_reports,
    extract_json_payload,
    render_comparison_markdown,
    render_markdown_report,
    verify_grounding,
    verify_pocs,
)


def _http_json(url: str, *, method: str = "GET", token: str | None = None, body: dict | None = None) -> tuple[int, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=20.0) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


class SovExamTests(unittest.TestCase):
    def test_grounding_and_path_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "demo-repo"
            repo.mkdir()
            (repo / "mod.py").write_text("line1\nsecret_check()\nline3\n", encoding="utf-8")
            findings = [
                {"id": "F-1", "repo": "demo-repo", "file": "mod.py", "line": 2, "severity": "P1", "title": "real"},
                {"id": "F-2", "repo": "demo-repo", "file": "mod.py", "line": 99, "severity": "P2", "title": "oob"},
                {"id": "F-3", "repo": "demo-repo", "file": "../../etc/passwd", "line": 1, "severity": "P0", "title": "trav"},
                {"id": "F-4", "location": "demo-repo:mod.py:1", "severity": "P2", "title": "loc-str"},
            ]
            res = verify_grounding(findings, root)
            self.assertTrue(res[0]["grounded"])
            self.assertEqual(res[0]["grounded_snippet"], "secret_check()")
            self.assertFalse(res[1]["grounded"])
            self.assertFalse(res[2]["grounded"])
            self.assertTrue(res[3]["grounded"])

    def test_extract_json_and_poc_verification_real_sandbox(self) -> None:
        parsed = extract_json_payload('preamble\n```json\n{"findings":[{"id":"F-1"}]}\n```\ntrailer')
        self.assertEqual(parsed["findings"][0]["id"], "F-1")

        # Fast-fail check when sibling repos are absent
        with tempfile.TemporaryDirectory() as empty_root, self.assertRaises(FileNotFoundError):
            ExamSandbox(repos_root=empty_root, start_shell=False).start()

        root = resolve_repos_root()
        if not (shutil.which("bwrap") and (root / "sov-agent").is_dir() and (root / "sov-shell").is_dir()):
            self.skipTest("bwrap or sibling sov-agent/sov-shell checkouts unavailable in isolated workspace")

        sandbox = ExamSandbox(repos_root=root, start_shell=True)
        root_path: Path | None = None
        agent_pid = 0
        shell_pid = 0
        with sandbox as manifest:
            root_path = Path(manifest["root"])
            agent = manifest["sov_agent"]
            shell = manifest["sov_shell"]
            agent_pid = int(agent["pid"])
            shell_pid = int(shell["pid"])
            self.assertTrue(root_path.is_dir())
            self.assertTrue(manifest["throwaway"])
            self.assertIs(json.loads((root_path / "agent" / "lanes.json").read_text(encoding="utf-8")).get("auth_gate_enabled"), False)

            # 1. Real throwaway sov-agent: ok call + 429 failover + restricted 403
            admin_tok = agent["tokens"]["exam-admin"]
            pub_tok = agent["tokens"]["exam-restricted"]
            st, r_ok = _http_json(
                f"{agent['url']}/v1/calls",
                method="POST",
                token=admin_tok,
                body={"schema_version": 1, "prompt": "hello_exam", "select": {"alias": "exam_ranked"}, "wait_s": 15},
            )
            self.assertEqual((st, r_ok["state"], r_ok["family"]), (200, "done", "openai"))
            self.assertIn("MOCK_OK:hello_exam", r_ok["answer"])

            _, r_429 = _http_json(
                f"{agent['url']}/v1/calls",
                method="POST",
                token=admin_tok,
                body={"schema_version": 1, "prompt": "MOCK_429", "select": {"alias": "exam_ranked"}, "wait_s": 15},
            )
            self.assertEqual(r_429["state"], "failed")
            _, r_failover = _http_json(
                f"{agent['url']}/v1/calls",
                method="POST",
                token=admin_tok,
                body={"schema_version": 1, "prompt": "after_429", "select": {"alias": "exam_ranked"}, "wait_s": 15},
            )
            self.assertEqual((r_failover["state"], r_failover["family"]), ("done", "xai"))

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                _http_json(
                    f"{agent['url']}/v1/calls",
                    method="POST",
                    token=pub_tok,
                    body={"schema_version": 1, "prompt": "hi", "select": {"client": "grok"}, "wait_s": 5},
                )
            self.assertEqual(ctx.exception.code, 403)

            # 2. Real throwaway sov-shell health & vault home
            sh_st, sh_health = _http_json(f"{shell['url']}/health")
            self.assertEqual(sh_st, 200)
            self.assertTrue(sh_health.get("ok"))

            # 3. Independent PoC runner: one confirms against live throwaway agent, one fails cleanly
            pocs = [
                {
                    "id": "POC-1",
                    "severity": "P1",
                    "title": "Health reachable on throwaway stack",
                    "script": (
                        "import json, os, urllib.request\n"
                        "m = json.loads(os.environ['EXAM_MANIFEST_JSON'])\n"
                        "with urllib.request.urlopen(m['sov_agent']['url'] + '/health', timeout=5) as r:\n"
                        "    assert r.status == 200\n"
                        "print('POC_CONFIRMED: throwaway agent health 200')\n"
                    ),
                },
                {
                    "id": "POC-2",
                    "severity": "P0",
                    "title": "Unreproduced fake bug",
                    "script": "import sys\nsys.exit(1)\n",
                },
            ]
            v = verify_pocs(pocs, manifest, timeout_s=15.0)
            self.assertTrue(v[0]["confirmed"])
            self.assertIn("throwaway agent health 200", v[0]["verification"]["evidence"])
            self.assertFalse(v[1]["confirmed"])

        # Guaranteed cleanup: root removed and PIDs gone
        assert root_path is not None
        self.assertFalse(root_path.exists())
        for pid in (agent_pid, shell_pid):
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_lane_agnostic_runner_and_model_comparison(self) -> None:
        seen_selectors: list[dict] = []

        def fake_submit(agent_url, token, payload, **kw):
            seen_selectors.append(dict(payload["select"]))
            self.assertIs(payload.get("writable_workspace"), False)
            self.assertEqual(payload.get("workspace_repos"), [{"repo": "demo-repo", "ref": "main"}])
            if "Stage 2" in str(payload.get("prompt") or ""):
                return {
                    "id": "c2",
                    "state": "done",
                    "lane_key": f"lane/{payload['select']}",
                    "family": "openai",
                    "input_tokens": 120,
                    "output_tokens": 80,
                    "answer": json.dumps(
                        {
                            "pocs": [
                                {
                                    "id": "POC-1",
                                    "finding_id": "F-1",
                                    "severity": "P1",
                                    "title": "Live check",
                                    "script": "import json, os; m=json.loads(os.environ['EXAM_MANIFEST_JSON']); assert m['throwaway']; print('POC_CONFIRMED: isolated ok')",
                                }
                            ]
                        }
                    ),
                }
            return {
                "id": "c1",
                "state": "done",
                "lane_key": f"lane/{payload['select']}",
                "family": "openai",
                "input_tokens": 200,
                "output_tokens": 100,
                "answer": json.dumps(
                    {
                        "findings": [
                            {"id": "F-1", "severity": "P1", "repo": "demo-repo", "file": "mod.py", "line": 1, "title": "Grounded", "live_hypothesis": "test"},
                            {"id": "F-2", "severity": "P2", "repo": "demo-repo", "file": "no_such.py", "line": 5, "title": "Noise"},
                        ]
                    }
                ),
            }

        class FakeSandbox:
            def __init__(self, **_kw):
                self.m = {"throwaway": True, "sov_agent": {"url": "http://127.0.0.1:1"}, "sov_shell": None}

            def __enter__(self):
                return self.m

            def __exit__(self, *_a):
                return None

        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            (fake_root / "demo-repo").mkdir()
            (fake_root / "demo-repo" / "mod.py").write_text("x = 1\n", encoding="utf-8")

            r_astra = run_exam(
                select={"client": "codex", "model": "gpt-6.3-astra"},
                repos=["demo-repo"],
                mode="full",
                token="tok",
                repos_root=fake_root,
                call_fn=fake_submit,
                sandbox_factory=FakeSandbox,
            )
            r_opus = run_exam(
                select={"alias": "review_standard"},
                repos=["demo-repo"],
                mode="static",
                token="tok",
                repos_root=fake_root,
                call_fn=fake_submit,
                sandbox_factory=FakeSandbox,
            )
            r_failed = run_exam(
                select={"alias": "broken_lane"},
                repos=["demo-repo"],
                mode="static",
                token="tok",
                repos_root=fake_root,
                call_fn=lambda *_a, **_kw: {"id": "c_err", "state": "failed", "error": "timeout"},
                sandbox_factory=FakeSandbox,
            )
            self.assertEqual(seen_selectors[0], {"client": "codex", "model": "gpt-6.3-astra"})
            self.assertEqual(seen_selectors[-1], {"alias": "review_standard"})
            self.assertEqual(r_astra["status"], "ok")
            self.assertEqual(r_astra["schema_version"], "sov.exam.report@1")
            self.assertEqual(r_astra["scorecard"]["confirmed_live_total"], 1)
            self.assertEqual(r_astra["scorecard"]["ungrounded_static_total"], 1)
            self.assertEqual(r_failed["status"], "failed")
            self.assertEqual(r_failed["scorecard"]["grounding_rate_pct"], 0.0)
            self.assertTrue(r_failed["errors"])
            self.assertIn("Confirmed Live Bugs", render_markdown_report(r_astra))

            r_malformed = run_exam(
                select={"alias": "malformed_lane"},
                repos=["demo-repo"],
                mode="static",
                token="tok",
                repos_root=fake_root,
                call_fn=lambda *_a, **_kw: {"id": "c_bad", "state": "done", "answer": '{"findings":[null]}'},
                sandbox_factory=FakeSandbox,
            )
            self.assertEqual(r_malformed["status"], "failed")
            self.assertIn("non_object", r_malformed["errors"][0])

            comp = compare_exam_reports([r_failed, r_opus, r_astra])
            self.assertEqual(comp["rows"][0]["confirmed_live"], 1)
            self.assertEqual(comp["rows"][-1]["status"], "failed")
            self.assertIn("SovWorks Exam — Model Comparison", render_comparison_markdown(comp))

            p1, p2 = fake_root / "a.json", fake_root / "b.json"
            p1.write_text(json.dumps(r_astra), encoding="utf-8")
            p2.write_text(json.dumps(r_opus), encoding="utf-8")
            self.assertEqual(exam_main(["compare", str(p1), str(p2), "--json"]), 0)

    def test_verify_live_regression_battery(self) -> None:
        from sov_workflow.exam_regression import run_verify_live

        class BadSandbox:
            def __init__(self, **_kw):
                self.m = {"throwaway": True, "sov_agent": {"url": "http://127.0.0.1:1", "tokens": {"exam-admin": "a", "exam-restricted": "r"}}}

            def __enter__(self):
                return self.m

            def __exit__(self, *_a):
                return None

        bad_res = run_verify_live(include_shell=False, sandbox_factory=BadSandbox)
        self.assertFalse(bad_res["ok"])
        self.assertEqual(bad_res["schema_version"], "sov.exam.verify_live@1")

        root = resolve_repos_root()
        if not (shutil.which("bwrap") and (root / "sov-agent").is_dir() and (root / "sov-shell").is_dir()):
            self.skipTest("bwrap or sibling sov-agent/sov-shell checkouts unavailable in isolated workspace")
        live_res = run_verify_live(repos_root=root, include_shell=True)
        self.assertTrue(live_res["ok"], live_res)
        self.assertEqual(live_res["passed"], live_res["total"])
        self.assertGreaterEqual(live_res["total"], 8)
        self.assertLess(live_res["elapsed_s"], 20.0)

    def test_prompts_encode_solo_operator_triage_and_stage2_budget(self) -> None:
        from sov_workflow.exam_runner import build_live_prompt, build_static_prompt

        sp = build_static_prompt(["sov-agent", "sov-shell"])
        self.assertIn("Tier-1", sp)
        self.assertIn("accepted solo-operator risks", sp)
        self.assertIn("multi-tenant RBAC", sp)
        lp = build_live_prompt({"sov_agent": {"url": "http://127.0.0.1:1"}, "sov_shell": None}, [])
        self.assertIn("3-5 highest-impact Tier-1", lp)
        self.assertIn("authorized correctness and safety verification QA", lp)

    def test_stage2_provider_refusal_marks_incomplete_exits_zero_and_supports_fallback(self) -> None:
        class FakeSandbox:
            def __init__(self, **_kw):
                self.m = {"throwaway": True, "sov_agent": {"url": "http://127.0.0.1:1"}, "sov_shell": None}

            def __enter__(self):
                return self.m

            def __exit__(self, *_a):
                return None

        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            (fake_root / "demo-repo").mkdir()
            (fake_root / "demo-repo" / "mod.py").write_text("x = 1\n", encoding="utf-8")

            def refused_stage2(_url, _tok, payload, **_kw):
                if "Stage 2" in str(payload.get("prompt") or ""):
                    return {
                        "id": "c2",
                        "state": "failed",
                        "lane_key": "codex/openai-sub/gpt-6.3-astra",
                        "family": "openai",
                        "error": "This content was flagged for possible cybersecurity risk.",
                    }
                return {
                    "id": "c1",
                    "state": "done",
                    "lane_key": "codex/openai-sub/gpt-6.3-astra",
                    "family": "openai",
                    "answer": json.dumps({"findings": [{"id": "F-1", "severity": "P1", "repo": "demo-repo", "file": "mod.py", "line": 1, "title": "Grounded", "live_hypothesis": "test"}]}),
                }

            rep_inc = run_exam(
                select={"client": "codex", "model": "gpt-6.3-astra"},
                repos=["demo-repo"],
                mode="full",
                token="tok",
                repos_root=fake_root,
                call_fn=refused_stage2,
                sandbox_factory=FakeSandbox,
            )
            self.assertEqual(rep_inc["status"], "incomplete")
            self.assertTrue(any("stage 2 not done: refused by provider" in e for e in rep_inc["errors"]))
            md = render_markdown_report(rep_inc)
            self.assertIn("`incomplete`", md)
            self.assertIn("stage 2 not done: refused by provider", md)

            seen_sel: list[dict] = []

            def fallback_succeeds(_url, _tok, payload, **_kw):
                seen_sel.append(dict(payload["select"]))
                if "Stage 2" in str(payload.get("prompt") or ""):
                    if payload["select"].get("client") == "codex":
                        return {
                            "id": "c2a",
                            "state": "failed",
                            "lane_key": "codex/openai-sub/gpt-6.3-astra",
                            "family": "openai",
                            "error": "This content was flagged for possible cybersecurity risk.",
                        }
                    return {
                        "id": "c2b",
                        "state": "done",
                        "lane_key": "claude/anthropic-sub/claude-opus-5-5",
                        "family": "anthropic",
                        "answer": json.dumps({"pocs": []}),
                    }
                return {
                    "id": "c1",
                    "state": "done",
                    "lane_key": "codex/openai-sub/gpt-6.3-astra",
                    "family": "openai",
                    "answer": json.dumps({"findings": []}),
                }

            # Ordered fallback chain: codex refused -> agy refused -> muse succeeds.
            chain_seen: list[str] = []

            def chain_call(_url, _tok, payload, **_kw):
                client = str(payload["select"].get("client") or "")
                chain_seen.append(client)
                if "Stage 2" not in str(payload.get("prompt") or ""):
                    return {"id": "c1", "state": "done", "lane_key": "codex/openai-sub/gpt-6.3-astra", "family": "openai", "answer": json.dumps({"findings": []})}
                if client in ("codex", "agy"):
                    return {"id": f"r-{client}", "state": "failed", "lane_key": f"{client}/x", "family": client, "error": "This content was flagged for possible cybersecurity risk."}
                return {"id": "ok-muse", "state": "done", "lane_key": "muse/muse-sub/muse-wonder-1.0", "family": "meta", "answer": json.dumps({"pocs": []})}

            rep_chain = run_exam(
                select={"client": "codex", "model": "gpt-6.3-astra"},
                stage2_fallback_select=[{"client": "agy", "model": "gemini-4-neon-high"}, {"client": "muse", "model": "muse-wonder-1.0"}],
                repos=["demo-repo"], mode="full", token="tok", repos_root=fake_root,
                call_fn=chain_call, sandbox_factory=FakeSandbox,
            )
            self.assertEqual(rep_chain["status"], "ok")
            self.assertTrue(rep_chain["stage2_fallback_used"])
            self.assertEqual(rep_chain["stage2_executed_by"], "muse/muse-sub/muse-wonder-1.0")
            self.assertEqual(chain_seen, ["codex", "codex", "agy", "muse"])

            # All providers refuse -> incomplete (never ok).
            rep_all_refused = run_exam(
                select={"client": "codex", "model": "gpt-6.3-astra"},
                stage2_fallback_select=[{"client": "agy", "model": "gemini-4-neon-high"}, {"client": "muse", "model": "muse-wonder-1.0"}],
                repos=["demo-repo"], mode="full", token="tok", repos_root=fake_root,
                call_fn=lambda _u, _t, p, **_kw: (
                    {"id": "c1", "state": "done", "lane_key": "codex/x", "family": "openai", "answer": json.dumps({"findings": []})}
                    if "Stage 2" not in str(p.get("prompt") or "")
                    else {"id": "rf", "state": "failed", "lane_key": "x/y", "family": "x", "error": "This content was flagged for possible cybersecurity risk."}
                ),
                sandbox_factory=FakeSandbox,
            )
            self.assertEqual(rep_all_refused["status"], "incomplete")
            self.assertTrue(any("stage 2 not done: refused by provider" in e for e in rep_all_refused["errors"]))

            # Live mode with all providers refusing must also return incomplete (not failed).
            live_seen: list[str] = []
            rep_live_refused = run_exam(
                select={"client": "codex", "model": "gpt-6.3-astra"},
                stage2_fallback_select=[{"client": "agy", "model": "gemini-4-neon-high"}, {"client": "muse", "model": "muse-wonder-1.0"}],
                repos=["demo-repo"], mode="live", token="tok", repos_root=fake_root,
                call_fn=lambda _u, _t, p, **_kw: (
                    live_seen.append(str(p["select"].get("client") or ""))
                    or {"id": "rf", "state": "failed", "lane_key": "x/y", "family": "x", "error": "This content was flagged for possible cybersecurity risk."}
                ),
                sandbox_factory=FakeSandbox,
            )
            self.assertEqual(live_seen, ["codex", "agy", "muse"])
            self.assertEqual(rep_live_refused["status"], "incomplete")
            self.assertTrue(any("stage 2 not done: refused by provider" in e for e in rep_live_refused["errors"]))

            rep_fb = run_exam(
                select={"client": "codex", "model": "gpt-6.3-astra"},
                stage2_fallback_select={"client": "claude", "model": "claude-opus-5-5"},
                repos=["demo-repo"],
                mode="full",
                token="tok",
                repos_root=fake_root,
                call_fn=fallback_succeeds,
                sandbox_factory=FakeSandbox,
            )
            self.assertEqual(rep_fb["status"], "ok")
            self.assertTrue(rep_fb["stage2_fallback_used"])
            self.assertEqual(rep_fb["stage2_executed_by"], "claude/anthropic-sub/claude-opus-5-5")
            self.assertEqual(seen_sel[-1], {"client": "claude", "model": "claude-opus-5-5"})
            self.assertIn("claude/anthropic-sub/claude-opus-5-5", render_markdown_report(rep_fb))

            from unittest.mock import patch
            with patch("sov_workflow.exam_runner.run_exam", return_value=rep_inc), patch("sov_workflow.exam_runner.load_agent_token", return_value="tok"):
                self.assertEqual(exam_main(["run", "--select", '{"client":"codex"}', "--repos", "demo-repo", "--out-json", str(fake_root / "inc.json")]), 0)
            rep_failed_only = {"schema_version": "sov.exam.report@1", "status": "failed", "errors": ["boom"], "scorecard": {}}
            with patch("sov_workflow.exam_runner.run_exam", return_value=rep_failed_only), patch("sov_workflow.exam_runner.load_agent_token", return_value="tok"):
                self.assertEqual(exam_main(["run", "--select", '{"client":"codex"}', "--repos", "demo-repo", "--out-json", str(fake_root / "fail.json")]), 1)


if __name__ == "__main__":
    unittest.main()
