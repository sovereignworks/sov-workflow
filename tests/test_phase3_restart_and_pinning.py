"""Phase 3 real OS process-restart, operator-visible autonomy, pinned Oracle replay, and opt-in default regression tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from sov_workflow import qa_runner
from sov_workflow.runtime import (
    build_sprint_autonomy_from_agile,
    compute_sprint_autonomy_report,
    launch_service_dbos,
    parse_qa_args,
)

try:
    from sov_qa import ship as _ship_mod
    from sov_qa.quality_gate import classify_oracle_failure as _classify_oracle
except ImportError:
    _ship_mod = None
    _classify_oracle = None


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class _FileAgile:
    """Persistent JSON-backed Agile RPC client shared across real OS process restarts."""

    def __init__(self, path: Path, *, crash_on_delivery: bool = False) -> None:
        self.path = path
        self.crash_on_delivery = crash_on_delivery

    def rpc(self, op: str, **kw: Any) -> Any:
        state = _read_json(self.path)
        if op == "list_sprint_stories":
            return list(state["stories"])
        if op == "lint_story":
            return {"ok": True}
        if op == "transition_story":
            for st in state["stories"]:
                if st["id"] == kw["story_id"]:
                    st["status"] = kw["new_status"]
            _write_json(self.path, state)
            return {"ok": True}
        if op == "pause_sprint":
            state["pauses"].append({"sprint_id": kw["sprint_id"], "reason": kw["reason"]})
            _write_json(self.path, state)
            return {"ok": True}
        if op == "record_evidence":
            state["evidence"].setdefault(kw["story_id"], []).append(dict(kw))
            _write_json(self.path, state)
            return {"id": f"ev-{len(state['evidence'][kw['story_id']])}"}
        if op == "record_review_merge":
            state["review_merges"].append(dict(kw))
            _write_json(self.path, state)
            return {"ok": True}
        if op == "record_delivery":
            if self.crash_on_delivery:
                os._exit(42)
            del_id = f"del-{len(state['deliveries']) + 1}"
            state["deliveries"].append({"id": del_id, **kw})
            _write_json(self.path, state)
            return {"id": del_id}
        if op == "story_history":
            sid = kw["story_id"]
            return {
                "evidence": list(state["evidence"].get(sid, [])),
                "deliveries": [d for d in state["deliveries"] if d.get("story_id") == sid],
                "reviews": [r for r in state["reviews"] if r.get("story_id") == sid],
            }
        return {"ok": True}


class _FileGH:
    """Persistent JSON-backed GitHub client shared across real OS process restarts."""

    token = "disposable-app-token"

    def __init__(self, path: Path) -> None:
        self.path = path

    def get_pr(self, owner: str, short: str, pr_number: int) -> dict[str, Any]:
        return dict(_read_json(self.path)["prs"][str(pr_number)])

    def list_pr_files(self, owner: str, short: str, pr_number: int) -> list[str]:
        return ["app.py"]

    def list_check_runs(self, owner: str, short: str, sha: str) -> list[dict[str, Any]]:
        return [
            {"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"},
            {"id": 2, "name": "sovworks-review", "app_id": 999, "status": "completed", "conclusion": "success"},
        ]

    def merge_pr(self, owner: str, short: str, pr_number: int, **kw: Any) -> dict[str, Any]:
        state = _read_json(self.path)
        pr = state["prs"][str(pr_number)]
        pr["merged"] = True
        pr["merge_commit_sha"] = pr["target_merge_sha"]
        _write_json(self.path, state)
        return {"merged": True, "sha": pr["merge_commit_sha"]}

    def add_labels(self, owner: str, short: str, num: int, labels: list[str]) -> None:
        return None


_DEPLOY_SCRIPT = """import json, pathlib, sys
p = pathlib.Path(sys.argv[1]) / "target.json"
d = json.loads(p.read_text(encoding="utf-8"))
d["deploy_count"] = int(d.get("deploy_count", 0)) + 1
d["live_sha"] = sys.argv[2]
p.write_text(json.dumps(d) + "\\n", encoding="utf-8")
print(f"deployed:{sys.argv[2][:12]}")
"""

_SMOKE_SCRIPT = """import json, pathlib, sys
d = json.loads((pathlib.Path(sys.argv[1]) / "target.json").read_text(encoding="utf-8"))
live = str(d.get("live_sha") or "")
if d.get("smoke_ok", True) and live == sys.argv[2]:
    print(f"live_sha={live[:12]}")
    sys.exit(0)
print(f"mismatch:live={live[:12]} expected={sys.argv[2][:12]}")
sys.exit(1)
"""


def _run_child_restart(state_dir: Path, mode: str) -> int:
    assert _ship_mod is not None
    agile = _FileAgile(state_dir / "agile.json", crash_on_delivery=(mode == "crash"))
    gh = _FileGH(state_dir / "gh.json")
    deploy_cfg = {
        "environment": "disposable-uat",
        "deploy_cmd": [sys.executable, str(state_dir / "deploy.py"), str(state_dir), "{sha}"],
        "smoke_cmd": [sys.executable, str(state_dir / "smoke.py"), str(state_dir), "{sha}"],
        "deploy_timeout_s": 15.0,
        "smoke_timeout_s": 15.0,
    }
    pr_num = 41 if mode in ("crash", "recover") else 42
    head_sha = ("1" if pr_num == 41 else "2") * 40
    ship_calls: list[dict[str, Any]] = []

    def real_ship(**kw: Any) -> dict[str, Any]:
        res = _ship_mod.ship_pr(deploy_config_override=deploy_cfg, **kw)
        ship_calls.append(dict(res))
        return res

    ctx = qa_runner.QARuntimeContext(
        repo_slug="sovereignworks/demo", owner="sovereignworks", short="demo",
        mirror_dir=state_dir, push_url=f"{state_dir}/origin.git",
        enrolled={"owner": "sovereignworks", "external_product_repos": ("demo",)},
        agent=object(), reviewer_agent=object(), agile=agile, agile_reviewer=agile,
        gh_builder=gh, gh_reviewer=gh, review_app_id=999,
        uat_url="http://127.0.0.1:9999", provenance_dir=state_dir / "prov",
        program_code="P3", enable_phase3_recovery=True,
        author_fn=lambda s, **kw: {"ok": True, "pr_number": pr_num, "branch": f"story/{s['id']}", "commit_sha": head_sha, "review_id": f"rev-{pr_num}"},
        review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
        ship_fn=real_ship,
        oracle_fn=lambda **kw: {"ok": True, "passed": True},
        verify_checks_fn=_ship_mod.verify_required_checks,
        prior_delivery_fn=lambda ag, sid, repo: None,
        recover_pr_fn=lambda g, ag, o, sh, sid, **kw: None,
    )
    qa_runner.set_qa_runtime(ctx)
    db_name = "wf.sqlite" if mode in ("crash", "recover") else "wf_amb.sqlite"
    rt = launch_service_dbos("p3-real-restart", dsn=f"sqlite:///{state_dir / db_name}", schema="wf_qa_p3")
    try:
        if mode == "crash":
            with SetWorkflowID("wf-real-restart"):
                res = qa_runner.run_sprint_workflow("P3", "sp-restart", 2, True, False)
        elif mode == "recover":
            res = DBOS.retrieve_workflow("wf-real-restart").get_result()
        else:
            with SetWorkflowID("wf-real-ambiguous"):
                res = qa_runner.run_sprint_workflow("P3", "sp-amb", 2, True, False)
        _write_json(state_dir / f"result_{mode}.json", {"result": res, "ship_calls": ship_calls})
    finally:
        rt.shutdown()
    return 0


class _MemoryAgile:
    def __init__(self, stories: list[dict[str, Any]], *, evidence: dict[str, list[dict[str, Any]]] | None = None, reviews: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.stories = [dict(s) for s in stories]
        self.evidence = {k: list(v) for k, v in (evidence or {}).items()}
        self.reviews = {k: list(v) for k, v in (reviews or {}).items()}
        self.transitions: list[tuple[str, str]] = []

    def rpc(self, op: str, **kw: Any) -> Any:
        if op == "list_sprint_stories":
            return list(self.stories)
        if op == "lint_story":
            return {"ok": True}
        if op == "transition_story":
            self.transitions.append((kw["story_id"], kw["new_status"]))
            for st in self.stories:
                if st["id"] == kw["story_id"]:
                    st["status"] = kw["new_status"]
            return {"ok": True}
        if op == "record_evidence":
            self.evidence.setdefault(kw["story_id"], []).append(dict(kw))
            return {"id": f"ev-{len(self.evidence[kw['story_id']])}"}
        if op == "story_history":
            sid = kw["story_id"]
            return {"evidence": list(self.evidence.get(sid, [])), "deliveries": [], "reviews": list(self.reviews.get(sid, []))}
        return {"ok": True}


class _SimpleGH:
    token = "tok"

    def list_check_runs(self, owner: str, short: str, sha: str) -> list[dict[str, Any]]:
        return [{"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]

    def add_labels(self, owner: str, short: str, num: int, labels: list[str]) -> None:
        return None


def _run_mem_wf(td: str, name: str, ctx: qa_runner.QARuntimeContext, *, sprint_id: str, wf_id: str) -> dict[str, Any]:
    qa_runner.set_qa_runtime(ctx)
    rt = launch_service_dbos(name, dsn=f"sqlite:///{Path(td) / (name + '.sqlite')}", schema="wf_qa_p3")
    try:
        with SetWorkflowID(wf_id):
            return qa_runner.run_sprint_workflow("P3", sprint_id, 2, True, False)
    finally:
        rt.shutdown()


def _make_ctx(td: str, agile: _MemoryAgile, **overrides: Any) -> qa_runner.QARuntimeContext:
    def _fallback_classify(res: dict[str, Any]) -> tuple[str, bool, str]:
        repro = [d for d in (res.get("defects") or []) if isinstance(d, dict) and d.get("repro")]
        return ("product_defect", True, str(repro[0]["repro"])) if repro else ("ambiguous", False, "none")

    base: dict[str, Any] = {
        "repo_slug": "sovereignworks/demo", "owner": "sovereignworks", "short": "demo",
        "mirror_dir": Path(td), "push_url": f"{td}/origin.git",
        "enrolled": {"owner": "sovereignworks", "external_product_repos": ("demo",)},
        "agent": object(), "reviewer_agent": object(), "agile": agile, "agile_reviewer": agile,
        "gh_builder": _SimpleGH(), "gh_reviewer": _SimpleGH(), "review_app_id": 999,
        "uat_url": "http://127.0.0.1:9999", "program_code": "P3",
        "verify_checks_fn": lambda runs, required_checks: (True, []),
        "prior_delivery_fn": lambda ag, sid, repo: None,
        "recover_pr_fn": lambda g, ag, o, sh, sid, **kw: None,
        "classify_oracle_fn": _classify_oracle or _fallback_classify,
    }
    base.update(overrides)
    return qa_runner.QARuntimeContext(**base)


class TestPhase3RestartAutonomyAndPinning(unittest.TestCase):
    @unittest.skipUnless(_ship_mod is not None and hasattr(_ship_mod, "_has_deploy_receipt"), "requires sov-qa#99 idempotent deploy receipt reconciliation")
    def test_real_os_process_restart_reconciles_single_deploy_single_delivery_and_ambiguous_pause(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sov-p3-restart-") as td:
            sd = Path(td)
            merge_sha = "a" * 40
            amb_sha = "b" * 40
            (sd / "deploy.py").write_text(_DEPLOY_SCRIPT, encoding="utf-8")
            (sd / "smoke.py").write_text(_SMOKE_SCRIPT, encoding="utf-8")
            _write_json(sd / "target.json", {"deploy_count": 0, "live_sha": "", "smoke_ok": True})
            _write_json(sd / "agile.json", {"stories": [{"id": "st-rst", "title": "P3-RST Restart", "status": "ready"}], "evidence": {}, "deliveries": [], "reviews": [], "pauses": [], "review_merges": []})
            _write_json(sd / "gh.json", {
                "prs": {
                    "41": {"number": 41, "base": {"ref": "main"}, "head": {"sha": "1" * 40}, "body": "Story: st-rst", "merged": False, "merge_commit_sha": None, "target_merge_sha": merge_sha},
                    "42": {"number": 42, "base": {"ref": "main"}, "head": {"sha": "2" * 40}, "body": "Story: st-amb", "merged": True, "merge_commit_sha": amb_sha, "target_merge_sha": amb_sha},
                },
            })
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}

            # Process 1: real ship_pr merges PR #41, deploys once, writes receipt, then hard-crashes BEFORE Agile record_delivery!
            p1 = subprocess.run([sys.executable, __file__, "--child-restart", str(sd), "crash"], env=env, text=True, capture_output=True, check=False, timeout=60)
            self.assertEqual(p1.returncode, 42, f"expected hard crash rc=42: {p1.stderr}")
            self.assertEqual(_read_json(sd / "target.json")["deploy_count"], 1)
            self.assertEqual(len(_read_json(sd / "agile.json")["deliveries"]), 0)

            # Process 2 (fresh OS process): DBOS recovers step_ship_pr -> real ship_pr reconciles deployed SHA & receipt -> 0 duplicate deploy, 1 delivery!
            p2 = subprocess.run([sys.executable, __file__, "--child-restart", str(sd), "recover"], env=env, text=True, capture_output=True, check=False, timeout=60)
            self.assertEqual(p2.returncode, 0, f"recover failed: {p2.stderr}")
            rec_out = _read_json(sd / "result_recover.json")
            self.assertTrue(rec_out["result"]["ok"], rec_out)
            self.assertEqual(_read_json(sd / "target.json")["deploy_count"], 1)
            self.assertEqual(len(_read_json(sd / "agile.json")["deliveries"]), 1)
            self.assertTrue(rec_out["ship_calls"][0].get("reconciled_deploy"))
            self.assertTrue(rec_out["ship_calls"][0].get("deploy_skipped"))

            # Ambiguous state: receipt exists for amb_sha, but live target SHA mismatches -> MUST pause with 0 extra deploys!
            (sd / "prov" / f"demo-{amb_sha[:12]}.deployed.json").write_text('{"merge_sha":"' + amb_sha + '"}\n', encoding="utf-8")
            _write_json(sd / "agile.json", {"stories": [{"id": "st-amb", "title": "P3-AMB Ambiguous", "status": "ready"}], "evidence": {}, "deliveries": [], "reviews": [], "pauses": [], "review_merges": []})
            _write_json(sd / "target.json", {"deploy_count": 1, "live_sha": "0" * 40, "smoke_ok": True})
            p3 = subprocess.run([sys.executable, __file__, "--child-restart", str(sd), "ambiguous"], env=env, text=True, capture_output=True, check=False, timeout=60)
            self.assertEqual(p3.returncode, 0, f"ambiguous child failed: {p3.stderr}")
            amb_out = _read_json(sd / "result_ambiguous.json")
            self.assertTrue(amb_out["result"]["paused"])
            self.assertEqual(amb_out["result"]["reason"], "ambiguous_deploy_state")
            self.assertEqual(_read_json(sd / "target.json")["deploy_count"], 1)

    def test_operator_visible_autonomy_report_cannot_show_zero_assistance_after_control_intervention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Real sov_control/hooks.py:record_intervention_evidence JSON payload format + unapproved in_review story!
            control_ev = {
                "kind": "intervention",
                "summary": json.dumps({
                    "event": "resume_paused_sprint", "sprint_id": "sp-auto", "story_id": "st-resumed",
                    "actor_id": "markcromwell", "mode": "human_direct", "reason": "operator resumed paused sprint", "ts": "2026-12-13T23:00:00Z",
                }),
            }
            agile = _MemoryAgile(
                [
                    {"id": "st-resumed", "title": "P3-A1 Resumed", "status": "verified"},
                    {"id": "st-unapproved", "title": "P3-A2 Unapproved", "status": "in_review"},
                ],
                evidence={"st-resumed": [control_ev]},
                reviews={"st-unapproved": [{"id": "rev-open", "status": "open"}]},
            )
            ctx = _make_ctx(
                td, agile,
                author_fn=lambda s, **kw: {"ok": True, "pr_number": 9, "branch": "story/st-unapproved", "commit_sha": "c" * 40, "review_id": "rev-open"},
                review_fn=lambda **kw: {"approved": False, "retryable": False, "reason": "changes_requested"},
                ship_fn=lambda **kw: {"ok": True, "delivered": True},
                oracle_fn=lambda **kw: {"ok": True, "passed": True},
            )
            res = _run_mem_wf(td, "p3-auto", ctx, sprint_id="sp-auto", wf_id="wf-auto-1")
            self.assertTrue(res["paused"])
            rep = res["autonomy_report"]
            self.assertTrue(rep["is_assisted_sprint"])
            self.assertEqual(rep["assisted_episode_count"], 1)
            self.assertEqual(rep["assisted_story_ids"], ["st-resumed"])
            self.assertGreaterEqual(res["sprint_telemetry"]["human_interventions"], 1)
            self.assertEqual(rep["outcomes"]["reviewed"], 1)  # ONLY st-resumed, NEVER unapproved in_review st-unapproved!

    def test_changed_second_oracle_plan_cannot_hide_pinned_failure_and_missing_pinned_pauses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Case A: 2nd Oracle plan omits initial failure -> pinned check replay catches it & pauses!
            agile1 = _MemoryAgile([{"id": "st-pin", "title": "P3-PIN Pinned", "status": "ready"}])
            auth_calls: list[dict[str, Any]] = []
            oracle_calls = [0]

            def fake_oracle(**kw: Any) -> dict[str, Any]:
                oracle_calls[0] += 1
                if oracle_calls[0] == 1:
                    return {
                        "ok": True, "passed": False, "summary": "/echo-headers 500",
                        "defects": [{"title": "echo broken", "repro": "GET /echo-headers", "expected": "200", "actual": "500"}],
                        "failed_checks": [{"name": "chk_echo", "method": "GET", "path": "/echo-headers", "expect_status": 200}],
                    }
                return {"ok": True, "passed": True, "qa_plan": {"checks": [{"name": "health_only", "path": "/health", "expect_status": 200}]}}

            ctx1 = _make_ctx(
                td, agile1, enable_phase3_recovery=True,
                author_fn=lambda s, **kw: auth_calls.append(dict(kw)) or {"ok": True, "pr_number": 50 + len(auth_calls), "branch": kw.get("branch_name") or "story/st-pin", "commit_sha": f"{len(auth_calls)}" * 40, "review_id": f"r{len(auth_calls)}"},
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": True, "delivered": True, "merge_sha": "d" * 40, "delivery_id": "del-pin"},
                oracle_fn=fake_oracle,
                replay_plan_fn=lambda plan, url, **kw: {"ok": False, "passed": 0, "total": len(plan["checks"]), "results": [{"name": "chk_echo", "ok": False, "status": 500}]},
            )
            res1 = _run_mem_wf(td, "p3-pin", ctx1, sprint_id="sp-pin", wf_id="wf-pin-1")
            self.assertTrue(res1["paused"])
            self.assertEqual(res1["reason"], "oracle_pinned_case_still_failing")
            self.assertEqual(oracle_calls[0], 1)  # Changed 2nd plan NOT trusted!
            self.assertEqual(auth_calls[1].get("max_rounds"), 1)
            self.assertNotIn(("st-pin", "verified"), agile1.transitions)

            # Case B: Oracle defect without pinned failed_checks -> pauses immediately with 0 repair calls!
            agile2 = _MemoryAgile([{"id": "st-nopin", "title": "P3-NOPIN", "status": "ready"}])
            auth2 = [0]
            ctx2 = _make_ctx(
                td, agile2, enable_phase3_recovery=True,
                author_fn=lambda s, **kw: auth2.__setitem__(0, auth2[0] + 1) or {"ok": True, "pr_number": 60, "branch": "story/st-nopin", "commit_sha": "e" * 40, "review_id": "r60"},
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": True, "delivered": True, "merge_sha": "f" * 40, "delivery_id": "del-60"},
                oracle_fn=lambda **kw: {"ok": True, "passed": False, "summary": "vague defect", "defects": [{"title": "x", "repro": "GET /x", "expected": "200", "actual": "500"}], "failed_checks": []},
            )
            res2 = _run_mem_wf(td, "p3-nopin", ctx2, sprint_id="sp-nopin", wf_id="wf-nopin-1")
            self.assertTrue(res2["paused"])
            self.assertEqual(res2["reason"], "oracle_not_reproducible_no_pinned_checks")
            self.assertEqual(auth2[0], 1)

    def test_production_default_does_not_opt_into_phase3_recovery(self) -> None:
        self.assertFalse(qa_runner.QARuntimeContext().enable_phase3_recovery)
        req_argv = [
            "--dbos-dsn-file", "/tmp/dsn", "--program", "CAN", "--repo", "sovereignworks/demo",
            "--mirror-dir", "/tmp/m", "--push-url", "https://example/demo.git",
            "--agent-token-file", "/tmp/a", "--agile-token-file", "/tmp/g",
            "--builder-github-token-file", "/tmp/b", "--reviewer-github-token-file", "/tmp/r",
            "--review-app-id", "123",
        ]
        self.assertFalse(parse_qa_args(req_argv).enable_phase3_recovery)
        self.assertTrue(parse_qa_args([*req_argv, "--enable-phase3-recovery"]).enable_phase3_recovery)

        with tempfile.TemporaryDirectory() as td:
            # Default enable_phase3_recovery=False pauses on merge_conflict with 0 rebases & 0 repairs.
            agile1 = _MemoryAgile([{"id": "st-def1", "title": "P3-DEF1", "status": "ready"}])
            reb_n, auth_n = [0], [0]
            ctx1 = _make_ctx(
                td, agile1,
                author_fn=lambda s, **kw: auth_n.__setitem__(0, auth_n[0] + 1) or {"ok": True, "pr_number": 71, "branch": "story/st-def1", "commit_sha": "a" * 40, "review_id": "r71"},
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": False, "delivered": False, "reason": "merge_conflict"},
                rebase_fn=lambda *a, **k: reb_n.__setitem__(0, reb_n[0] + 1) or {"ok": True},
                oracle_fn=lambda **kw: {"ok": True, "passed": True},
            )
            res1 = _run_mem_wf(td, "p3-def1", ctx1, sprint_id="sp-def1", wf_id="wf-def1")
            self.assertTrue(res1["paused"])
            self.assertEqual(res1["reason"], "merge_conflict")
            self.assertEqual(reb_n[0], 0)
            self.assertEqual(auth_n[0], 1)

            # Default enable_phase3_recovery=False pauses on reproducible Oracle defect with 0 repair calls.
            agile2 = _MemoryAgile([{"id": "st-def2", "title": "P3-DEF2", "status": "ready"}])
            auth2_n = [0]
            ctx2 = _make_ctx(
                td, agile2,
                author_fn=lambda s, **kw: auth2_n.__setitem__(0, auth2_n[0] + 1) or {"ok": True, "pr_number": 72, "branch": "story/st-def2", "commit_sha": "b" * 40, "review_id": "r72"},
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": True, "delivered": True, "merge_sha": "c" * 40, "delivery_id": "del-72"},
                oracle_fn=lambda **kw: {"ok": True, "passed": False, "summary": "bug", "defects": [{"title": "b", "repro": "GET /x", "expected": "200", "actual": "500"}], "failed_checks": [{"name": "chk", "method": "GET", "path": "/x", "expect_status": 200}]},
            )
            res2 = _run_mem_wf(td, "p3-def2", ctx2, sprint_id="sp-def2", wf_id="wf-def2")
            self.assertTrue(res2["paused"])
            self.assertEqual(res2["reason"], "oracle_failed")
            self.assertEqual(auth2_n[0], 1)

    def test_incomplete_accounting_exposes_unknown_and_resume_key_dedups_retries(self) -> None:
        # 1) story_history RPC failure -> accounting_status='unknown', autonomy_status='unknown', is_assisted_sprint=None (NEVER False!).
        class _TimeoutAgile:
            def rpc(self, op: str, **kw: Any) -> Any:
                raise TimeoutError("agile_timeout")

        unk = build_sprint_autonomy_from_agile(_TimeoutAgile(), "sp-unk", [{"id": "st-1", "status": "verified"}])
        self.assertEqual(unk["accounting_status"], "unknown")
        self.assertEqual(unk["autonomy_status"], "unknown")
        self.assertIsNone(unk["is_assisted_sprint"])

        # 2) Paused sprint that completed verified with 0 intervention records -> unknown (cannot display autonomous!).
        unattributed = compute_sprint_autonomy_report(
            sprint_id="sp-unattr", stories=[{"id": "st-1", "status": "verified"}],
            pauses=[{"sprint_id": "sp-unattr", "story_id": "st-1", "reason": "oracle_failed"}],
        )
        self.assertEqual(unattributed["accounting_status"], "unknown")
        self.assertEqual(unattributed["autonomy_status"], "unknown")
        self.assertIsNone(unattributed["is_assisted_sprint"])

        # 3) Retried resume with same resume_key -> exactly 1 episode (no double-count!).
        ev = {"kind": "intervention", "summary": json.dumps({"event": "resume_paused_sprint", "resume_key": "rk-42", "sprint_id": "sp-rk", "story_id": "st-1", "ts": "2026-12-14T01:00:00Z"})}
        ag_dup = _MemoryAgile([{"id": "st-1", "status": "verified"}], evidence={"st-1": [ev, dict(ev)]})
        rep = build_sprint_autonomy_from_agile(ag_dup, "sp-rk", ag_dup.stories)
        self.assertEqual(rep["accounting_status"], "complete")
        self.assertEqual(rep["autonomy_status"], "assisted")
        self.assertTrue(rep["is_assisted_sprint"])
        self.assertEqual(rep["assisted_episode_count"], 1)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--child-restart":
        sys.exit(_run_child_restart(Path(sys.argv[2]), sys.argv[3]))
    unittest.main()
