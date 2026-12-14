"""Phase 3 isolated tests: episode autonomy accounting, stacked parent-SHA pinning, bounded conflict/Oracle recovery, and crash-restart budget persistence."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from dbos import SetWorkflowID

from sov_workflow import qa_runner
from sov_workflow.runtime import compute_sprint_autonomy_report, launch_service_dbos

try:
    from sov_qa.quality_gate import classify_oracle_failure as _classify_oracle_failure
except ImportError:
    def _classify_oracle_failure(oracle_res: dict[str, Any]) -> tuple[str, bool, str]:
        if not oracle_res.get("ok"):
            return "infra_or_reviewer_failure", False, str(oracle_res.get("reason") or "infra")
        if "connection refused" in str(oracle_res.get("summary") or "").lower():
            return "env_or_bad_test", False, str(oracle_res.get("summary") or "env")
        repro = [d for d in (oracle_res.get("defects") or []) if isinstance(d, dict) and all(str(d.get(k) or "").strip() for k in ("repro", "expected", "actual"))]
        if repro:
            return "product_defect", True, f"{repro[0]['repro']} -> {repro[0]['actual']}"
        return "ambiguous_or_unreproduced", False, "no_reproduced_product_defect"


class _AgileStub:
    def __init__(self, stories: list[dict[str, Any]]) -> None:
        self.stories = [dict(s) for s in stories]
        self.evidence: dict[str, list[dict[str, Any]]] = {}
        self.pauses: list[tuple[str, str]] = []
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
        if op == "pause_sprint":
            self.pauses.append((kw["sprint_id"], kw["reason"]))
            return {"ok": True}
        if op == "record_evidence":
            self.evidence.setdefault(kw["story_id"], []).append(dict(kw))
            return {"id": f"ev-{len(self.evidence[kw['story_id']])}"}
        if op == "story_history":
            return {"evidence": list(self.evidence.get(kw["story_id"], [])), "deliveries": [], "reviews": []}
        return {"ok": True}


class _GHStub:
    token = "gh-tok"

    def list_check_runs(self, owner: str, short: str, sha: str) -> list[dict[str, Any]]:
        return [{"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]

    def add_labels(self, owner: str, short: str, num: int, labels: list[str]) -> None:
        return None


def _run_wf(
    td: str, name: str, ctx: qa_runner.QARuntimeContext, *, sprint_id: str = "sp-p3",
    stop_before_merge: bool = False, wf_id: str = "wf-p3-1",
) -> dict[str, Any]:
    qa_runner.set_qa_runtime(ctx)
    rt = launch_service_dbos(name, dsn=f"sqlite:///{Path(td) / (name + '.sqlite')}", schema="wf_qa_p3")
    try:
        with SetWorkflowID(wf_id):
            return qa_runner.run_sprint_workflow("P3", sprint_id, 2, True, stop_before_merge)
    finally:
        rt.shutdown()


def _base_ctx(td: str, agile: _AgileStub, **overrides: Any) -> qa_runner.QARuntimeContext:
    defaults: dict[str, Any] = {
        "repo_slug": "sovereignworks/demo", "owner": "sovereignworks", "short": "demo",
        "mirror_dir": Path(td), "push_url": f"{td}/origin.git",
        "enrolled": {"owner": "sovereignworks", "external_product_repos": ("demo",)},
        "agent": object(), "reviewer_agent": object(), "agile": agile, "agile_reviewer": agile,
        "gh_builder": _GHStub(), "gh_reviewer": _GHStub(), "review_app_id": 999,
        "uat_url": "http://127.0.0.1:9999", "program_code": "P3",
        "verify_checks_fn": lambda runs, required_checks: (True, []),
        "prior_delivery_fn": lambda agile, sid, repo: None,
        "recover_pr_fn": lambda gh, agile, owner, short, sid, **kw: None,
        "classify_oracle_fn": _classify_oracle_failure,
        "replay_plan_fn": lambda plan, url, **kw: {"ok": True, "total": len(plan.get("checks") or []), "results": [{"ok": True}]},
        "rebase_fn": lambda *a, **k: {"ok": False, "reason": "text_conflict", "conflict_files": ["app.py"]},
        "enable_phase3_recovery": True,
    }
    defaults.update(overrides)
    return qa_runner.QARuntimeContext(**defaults)


class TestPhase3AutonomyAndRecovery(unittest.TestCase):
    def test_req1_episode_linking_codex_replay_unrelated_pr_and_manual_resume(self) -> None:
        # Replay Infinite Codex #13 (CODEX-03a), #22 (CODEX-05b), #27 (CODEX-05f) -> 3 assisted sprints, 1 episode each (NO double count!).
        codex_cases = (
            ("sprint-1", "CODEX-03a", 13),
            ("sprint-2", "CODEX-05b", 22),
            ("sprint-3", "CODEX-05f", 27),
        )
        assisted_sprints = 0
        for sp_id, sid, pr_num in codex_cases:
            rep = compute_sprint_autonomy_report(
                sprint_id=sp_id,
                stories=[{"id": sid, "status": "verified"}, {"id": f"{sid}-clean", "status": "verified"}],
                pauses=[{"sprint_id": sp_id, "story_id": sid, "reason": "oracle_failed", "ts": "2026-12-10T01:00:00Z"}],
                repair_prs=[{"sprint_id": sp_id, "story_id": sid, "pr_number": pr_num, "ts": "2026-12-10T01:10:00Z"}],
                deliveries=[{"sprint_id": sp_id, "story_id": sid, "commit_sha": "a" * 40, "ts": "2026-12-10T01:15:00Z"}],
                resumes=[{"sprint_id": sp_id, "story_id": sid, "actor": "neon", "ts": "2026-12-10T01:20:00Z"}],
            )
            self.assertTrue(rep["is_assisted_sprint"])
            self.assertEqual(rep["assisted_episode_count"], 1)
            self.assertEqual(rep["assisted_episodes"][0]["kind"], "repair_and_resume")
            self.assertEqual(rep["outcomes"], {"reviewed": 2, "integrated": 2, "acceptance_verified": 2})
            assisted_sprints += int(rep["is_assisted_sprint"])
        self.assertEqual(assisted_sprints, 3)

        # Bare in_review without approved review MUST NOT count as reviewed; unlinked external PR -> unknown, NOT intervention!
        unapproved_rep = compute_sprint_autonomy_report(
            sprint_id="sprint-clean",
            stories=[{"id": "S-1", "status": "in_review", "stopped_before_merge": True}, {"id": "S-2", "status": "in_review", "merged": True}],
            external_prs=[{"pr_number": 999, "title": "Docs typo by human", "ts": "2026-12-13T10:05:00Z"}],
            reviews=[{"sprint_id": "sprint-clean", "story_id": "S-1", "status": "open"}],
        )
        self.assertFalse(unapproved_rep["is_assisted_sprint"])
        self.assertEqual(unapproved_rep["assisted_episode_count"], 0)
        self.assertEqual(unapproved_rep["unknown_external_pr_count"], 1)
        self.assertEqual(unapproved_rep["unknown_external_prs"][0]["attribution"], "unknown")
        self.assertEqual(unapproved_rep["outcomes"], {"reviewed": 0, "integrated": 1, "acceptance_verified": 0})

        # Once real approved/merged reviews exist in Agile, reviewed counts accurately.
        approved_rep = compute_sprint_autonomy_report(
            sprint_id="sprint-clean",
            stories=[{"id": "S-1", "status": "in_review", "stopped_before_merge": True}, {"id": "S-2", "status": "in_review", "merged": True}],
            reviews=[
                {"sprint_id": "sprint-clean", "story_id": "S-1", "status": "approved"},
                {"sprint_id": "sprint-clean", "story_id": "S-2", "status": "merged"},
            ],
        )
        self.assertEqual(approved_rep["outcomes"], {"reviewed": 2, "integrated": 1, "acceptance_verified": 0})

        # Manual resume without a PR -> 1 assisted episode.
        resume_only = compute_sprint_autonomy_report(
            sprint_id="sprint-res",
            stories=[{"id": "S-9", "status": "verified"}],
            pauses=[{"sprint_id": "sprint-res", "story_id": "S-9", "ts": "2026-12-13T11:00:00Z"}],
            resumes=[{"sprint_id": "sprint-res", "story_id": "S-9", "actor": "operator", "ts": "2026-12-13T11:05:00Z"}],
        )
        self.assertEqual(resume_only["assisted_episode_count"], 1)
        self.assertEqual(resume_only["assisted_episodes"][0]["kind"], "manual_resume")

    def test_req2_stacked_parent_commit_pinning_in_stop_before_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agile = _AgileStub([
                {"id": "can-0001", "title": "CAN-01 Add /probe", "status": "ready"},
                {"id": "can-0002", "title": "CAN-02 Add /echo-headers", "status": "ready"},
            ])
            author_calls: list[dict[str, Any]] = []
            ship_calls: list[int] = []

            def fake_author(story: dict[str, Any], **kw: Any) -> dict[str, Any]:
                author_calls.append({"story_id": story["id"], "base_branch": kw.get("base_branch", "main"), "parent_commit_sha": kw.get("parent_commit_sha", "")})
                idx = len(author_calls)
                sha = ("1" if idx == 1 else "2") * 40
                return {
                    "ok": True, "pr_number": 10 + idx, "pr_url": f"https://example/pr/{10 + idx}",
                    "branch": f"story/{story['id']}", "base_branch": kw.get("base_branch", "main"),
                    "parent_commit_sha": kw.get("parent_commit_sha", ""), "commit_sha": sha,
                    "review_id": f"rev-{idx}", "rounds": 1,
                }

            ctx = _base_ctx(
                td, agile, execution_mode="architect_direct",
                author_fn=fake_author,
                review_fn=lambda **kw: {"approved": True, "author_family": "openai", "reviewer_families": ["anthropic"]},
                ship_fn=lambda **kw: ship_calls.append(kw["pr_number"]) or {"delivered": True},
                oracle_fn=lambda **kw: {"ok": True, "passed": True},
            )
            res = _run_wf(td, "p3-stack", ctx, stop_before_merge=True, wf_id="wf-stack-1")
            self.assertTrue(res["ok"], res)
            self.assertEqual(ship_calls, [])
            self.assertEqual(author_calls[0]["base_branch"], "main")
            self.assertEqual(author_calls[0]["parent_commit_sha"], "")
            self.assertEqual(author_calls[1]["base_branch"], "story/can-0001")
            self.assertEqual(author_calls[1]["parent_commit_sha"], "1" * 40)
            self.assertEqual(res["sprint_telemetry"]["outcomes"], {"reviewed": 2, "integrated": 0, "acceptance_verified": 0})

    def test_req3_conflict_classification_clean_rebase_and_bounded_repair(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 3a: required_checks_failed / merge_blocked MUST pause immediately with 0 rebase & 0 repair author calls!
            agile1 = _AgileStub([{"id": "st-blk", "title": "P3-01 Blocked", "status": "ready"}])
            reb_calls, auth_calls = [], []
            ctx1 = _base_ctx(
                td, agile1,
                author_fn=lambda s, **kw: auth_calls.append(kw) or {"ok": True, "pr_number": 5, "branch": "story/st-blk", "commit_sha": "a" * 40, "review_id": "r1"},
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": False, "delivered": False, "reason": "merge_blocked:blocked"},
                rebase_fn=lambda *a, **k: reb_calls.append(1) or {"ok": True},
                oracle_fn=lambda **kw: {"ok": True, "passed": True},
            )
            res1 = _run_wf(td, "p3-blk", ctx1, wf_id="wf-blk-1")
            self.assertTrue(res1["paused"])
            self.assertEqual(res1["reason"], "merge_blocked:blocked")
            self.assertEqual(len(reb_calls), 0)
            self.assertEqual(len(auth_calls), 1)

            # 3b: real merge_conflict -> clean rebase succeeds (0 repair author tokens) -> fresh review -> ship!
            agile2 = _AgileStub([{"id": "st-clean", "title": "P3-02 Clean Rebase", "status": "ready"}])
            ship_n, rev_n, auth_n = [0], [0], [0]

            def ship_after_rebase(**kw: Any) -> dict[str, Any]:
                ship_n[0] += 1
                if ship_n[0] == 1:
                    return {"ok": False, "delivered": False, "reason": "merge_conflict"}
                return {"ok": True, "delivered": True, "merge_sha": "d" * 40, "delivery_id": "del-2"}

            ctx2 = _base_ctx(
                td, agile2,
                author_fn=lambda s, **kw: auth_n.__setitem__(0, auth_n[0] + 1) or {"ok": True, "pr_number": 6, "branch": "story/st-clean", "commit_sha": "a" * 40, "review_id": "r1"},
                review_fn=lambda **kw: rev_n.__setitem__(0, rev_n[0] + 1) or {"approved": True, "author_family": "openai"},
                ship_fn=ship_after_rebase,
                rebase_fn=lambda *a, **k: {"ok": True, "rebased_sha": "b" * 40},
                oracle_fn=lambda **kw: {"ok": True, "passed": True},
            )
            res2 = _run_wf(td, "p3-rebase", ctx2, wf_id="wf-rebase-1")
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(auth_n[0], 1)  # 0 LLM tokens for clean rebase!
            self.assertEqual(rev_n[0], 2)   # fresh independent review after rebase!

            # 3c: text_conflict -> max-1 author repair (max_rounds=1) -> fresh review -> 2nd conflict pauses cleanly!
            agile3 = _AgileStub([{"id": "st-conf2", "title": "P3-03 Double Conflict", "status": "ready"}])
            auth3_calls: list[dict[str, Any]] = []
            rev3_n = [0]
            ctx3 = _base_ctx(
                td, agile3,
                author_fn=lambda s, **kw: auth3_calls.append(dict(kw)) or {"ok": True, "pr_number": 7, "branch": "story/st-conf2", "commit_sha": f"{len(auth3_calls)}" * 40, "review_id": f"r{len(auth3_calls)}"},
                review_fn=lambda **kw: rev3_n.__setitem__(0, rev3_n[0] + 1) or {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": False, "delivered": False, "reason": "merge_conflict"},
                rebase_fn=lambda *a, **k: {"ok": False, "reason": "text_conflict", "conflict_files": ["app.py"]},
                oracle_fn=lambda **kw: {"ok": True, "passed": True},
            )
            res3 = _run_wf(td, "p3-conf2", ctx3, wf_id="wf-conf2-1")
            self.assertTrue(res3["paused"])
            self.assertEqual(res3["reason"], "conflict_repair_exhausted")
            self.assertEqual(len(auth3_calls), 2)  # original + max 1 repair!
            self.assertEqual(auth3_calls[1].get("max_rounds"), 1)
            self.assertEqual(rev3_n[0], 2)   # fresh review on repair!
            self.assertEqual(res3["blocker"]["next_owner"], "operator")

    def test_req4_oracle_pauses_on_non_product_failures_and_repairs_reproduced_defect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 4a: env/bad-test failure -> pauses immediately with 0 repair attempts!
            agile_env = _AgileStub([{"id": "st-env", "title": "P3-04 Env Fail", "status": "ready"}])
            auth_env = [0]
            ctx_env = _base_ctx(
                td, agile_env,
                author_fn=lambda s, **kw: auth_env.__setitem__(0, auth_env[0] + 1) or {"ok": True, "pr_number": 8, "branch": "story/st-env", "commit_sha": "a" * 40, "review_id": "r1"},
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": True, "delivered": True, "merge_sha": "b" * 40, "delivery_id": "del-8"},
                oracle_fn=lambda **kw: {"ok": True, "passed": False, "summary": "Connection refused to UAT", "defects": []},
            )
            res_env = _run_wf(td, "p3-env", ctx_env, wf_id="wf-env-1")
            self.assertTrue(res_env["paused"])
            self.assertEqual(res_env["reason"], "oracle_env_or_bad_test")
            self.assertEqual(auth_env[0], 1)

            # 4b: reproduced product defect -> 1 repair with require_red_green=True -> fresh review -> ship -> unchanged Oracle passes!
            agile_fix = _AgileStub([{"id": "st-fix", "title": "P3-05 Defect Fix", "status": "ready"}])
            author_calls: list[dict[str, Any]] = []
            oracle_n = [0]

            def fake_author_fix(story: dict[str, Any], **kw: Any) -> dict[str, Any]:
                author_calls.append(dict(kw))
                idx = len(author_calls)
                return {"ok": True, "pr_number": 20 + idx, "branch": kw.get("branch_name") or "story/st-fix", "commit_sha": f"{idx}" * 40, "review_id": f"rev-{idx}"}

            def fake_oracle_fix(**kw: Any) -> dict[str, Any]:
                oracle_n[0] += 1
                if oracle_n[0] == 1:
                    return {
                        "ok": True, "passed": False, "summary": "header missing",
                        "defects": [{"title": "Missing header", "repro": "GET /echo-headers", "expected": "X-Foo present", "actual": "X-Foo omitted"}],
                        "failed_checks": [{"name": "chk_echo", "method": "GET", "path": "/echo-headers", "expect_status": 200}],
                    }
                return {"ok": True, "passed": True, "summary": "all checks pass"}

            ship_n = [0]
            replayed: list[list[dict[str, Any]]] = []
            ctx_fix = _base_ctx(
                td, agile_fix, execution_mode="architect_direct",
                author_fn=fake_author_fix,
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: ship_n.__setitem__(0, ship_n[0] + 1) or {"ok": True, "delivered": True, "merge_sha": ("c" if ship_n[0] == 1 else "f") * 40, "delivery_id": f"del-{ship_n[0]}"},
                oracle_fn=fake_oracle_fix,
                replay_plan_fn=lambda plan, url, **kw: replayed.append(list(plan["checks"])) or {"ok": True, "total": 1, "results": [{"ok": True}]},
            )
            res_fix = _run_wf(td, "p3-fix", ctx_fix, wf_id="wf-fix-1")
            self.assertTrue(res_fix["ok"], res_fix)
            self.assertEqual(len(author_calls), 2)
            self.assertTrue(author_calls[1].get("require_red_green"))
            self.assertEqual(author_calls[1].get("max_rounds"), 1)
            self.assertEqual(author_calls[1].get("branch_name"), "repair/st-fix-r1")
            self.assertEqual(len(replayed), 1)
            self.assertEqual(replayed[0][0]["path"], "/echo-headers")
            self.assertEqual(res_fix["processed"][0]["merge_sha"], "f" * 40)
            self.assertEqual(res_fix["processed"][0]["oracle"]["repaired_build_sha"], "f" * 40)
            self.assertEqual(res_fix["sprint_telemetry"]["outcomes"], {"reviewed": 1, "integrated": 1, "acceptance_verified": 1})

    def test_req5_persisted_budget_and_idempotent_crash_recovery_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 5a: Crash AFTER repair PR creation -> restart reuses open repair PR (0 duplicate PR, 0 duplicate budget!).
            agile_a = _AgileStub([{"id": "st-crash-a", "title": "P3-06 Crash After Repair PR", "status": "in_review"}])
            # Pre-seed persisted budget from first process before crash + open repair PR #77.
            agile_a.rpc("record_evidence", story_id="st-crash-a", kind="repair_budget", passed=True, summary="oracle:attempt=1:repro")
            author_a, review_a, ship_a, oracle_a = [0], [0], [0], [0]

            def fake_oracle_a(**kw: Any) -> dict[str, Any]:
                oracle_a[0] += 1
                if oracle_a[0] == 1:
                    return {
                        "ok": True, "passed": False, "summary": "bug",
                        "defects": [{"title": "bug", "repro": "GET /x", "expected": "1", "actual": "2"}],
                        "failed_checks": [{"name": "chk_x", "method": "GET", "path": "/x", "expect_status": 200}],
                    }
                return {"ok": True, "passed": True}

            ctx_a = _base_ctx(
                td, agile_a,
                prior_delivery_fn=lambda agile, sid, repo: {"merge_sha": "1" * 40, "delivery_id": "del-orig", "author_family": "openai"},
                recover_pr_fn=lambda gh, agile, owner, short, sid, branch_name="": (
                    {"ok": True, "pr_number": 77, "commit_sha": "2" * 40, "review_id": "rev-77", "merged": False}
                    if branch_name == "repair/st-crash-a-r1" else None
                ),
                author_fn=lambda s, **kw: author_a.__setitem__(0, author_a[0] + 1) or {"ok": True, "pr_number": 999, "commit_sha": "9" * 40},
                review_fn=lambda **kw: review_a.__setitem__(0, review_a[0] + 1) or {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: ship_a.__setitem__(0, ship_a[0] + 1) or {"ok": True, "delivered": True, "merge_sha": "3" * 40, "delivery_id": "del-77"},
                oracle_fn=fake_oracle_a,
            )
            res_a = _run_wf(td, "p3-crash-a", ctx_a, wf_id="wf-crash-a-restart")
            self.assertTrue(res_a["ok"], res_a)
            self.assertEqual(author_a[0], 0)  # NO duplicate repair PR!
            self.assertEqual(review_a[0], 1)  # 1 review on existing PR #77!
            self.assertEqual(ship_a[0], 1)
            self.assertEqual(len(agile_a.evidence["st-crash-a"]), 1)  # NO duplicate budget record!

            # 5b: Crash AFTER disposable UAT deploy (repair PR already merged) -> restart reconciles with 0 duplicate PR, 0 duplicate review/approval!
            agile_b = _AgileStub([{"id": "st-crash-b", "title": "P3-07 Crash After Deploy", "status": "in_review"}])
            agile_b.rpc("record_evidence", story_id="st-crash-b", kind="repair_budget", passed=True, summary="oracle:attempt=1:repro")
            author_b, review_b, ship_b, oracle_b = [0], [0], [0], [0]

            def fake_oracle_b(**kw: Any) -> dict[str, Any]:
                oracle_b[0] += 1
                if oracle_b[0] == 1:
                    return {
                        "ok": True, "passed": False, "summary": "bug",
                        "defects": [{"title": "bug", "repro": "GET /x", "expected": "1", "actual": "2"}],
                        "failed_checks": [{"name": "chk_x", "method": "GET", "path": "/x", "expect_status": 200}],
                    }
                return {"ok": True, "passed": True}

            ctx_b = _base_ctx(
                td, agile_b,
                prior_delivery_fn=lambda agile, sid, repo: {"merge_sha": "1" * 40, "delivery_id": "del-orig", "author_family": "openai"},
                recover_pr_fn=lambda gh, agile, owner, short, sid, branch_name="": (
                    {"ok": True, "pr_number": 88, "commit_sha": "2" * 40, "review_id": "rev-88", "merged": True}
                    if branch_name == "repair/st-crash-b-r1" else None
                ),
                author_fn=lambda s, **kw: author_b.__setitem__(0, author_b[0] + 1) or {"ok": True},
                review_fn=lambda **kw: review_b.__setitem__(0, review_b[0] + 1) or {"approved": True},
                ship_fn=lambda **kw: ship_b.__setitem__(0, ship_b[0] + 1) or {"ok": True, "delivered": True, "reconciled_merge": True, "merge_sha": "4" * 40, "delivery_id": "del-88"},
                oracle_fn=fake_oracle_b,
            )
            res_b = _run_wf(td, "p3-crash-b", ctx_b, wf_id="wf-crash-b-restart")
            self.assertTrue(res_b["ok"], res_b)
            self.assertEqual(author_b[0], 0)  # NO duplicate PR!
            self.assertEqual(review_b[0], 0)  # NO duplicate approval/review!
            self.assertEqual(ship_b[0], 1)    # Single idempotent reconcile!

            # 5c: Second failure across restart respects persisted budget=1 and pauses cleanly with owner + evidence!
            agile_c = _AgileStub([{"id": "st-crash-c", "title": "P3-08 Budget Exhausted Restart", "status": "in_review"}])
            agile_c.rpc("record_evidence", story_id="st-crash-c", kind="repair_budget", passed=True, summary="oracle:attempt=1:prior")
            author_c = [0]
            ctx_c = _base_ctx(
                td, agile_c, execution_mode="architect_direct",
                prior_delivery_fn=lambda agile, sid, repo: {"merge_sha": "1" * 40, "delivery_id": "del-orig", "author_family": "openai"},
                author_fn=lambda s, **kw: author_c.__setitem__(0, author_c[0] + 1) or {"ok": True},
                review_fn=lambda **kw: {"approved": True},
                ship_fn=lambda **kw: {"ok": True, "delivered": True},
                oracle_fn=lambda **kw: {
                    "ok": True, "passed": False, "summary": "still broken",
                    "defects": [{"title": "bug", "repro": "GET /x", "expected": "1", "actual": "2"}],
                    "failed_checks": [{"name": "chk_x", "method": "GET", "path": "/x", "expect_status": 200}],
                },
            )
            res_c = _run_wf(td, "p3-crash-c", ctx_c, wf_id="wf-crash-c-restart")
            self.assertTrue(res_c["paused"])
            self.assertEqual(res_c["reason"], "oracle_repair_exhausted")
            self.assertEqual(author_c[0], 0)  # Budget respected across restart!
            self.assertEqual(res_c["blocker"]["next_owner"], "architect")
            self.assertEqual(res_c["oracle"]["budget"]["used"], 1)

    def test_backward_compat_fails_closed_against_legacy_sov_qa_signatures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agile = _AgileStub([{"id": "st-leg", "title": "P3-09 Legacy", "status": "ready"}])

            def legacy_author(
                story: dict[str, Any], *, repo_slug: str, mirror_dir: Any, push_url: str, enrolled: dict[str, Any],
                agent: Any, agile: Any, gh: Any, pr_number: int | None, select: Any, require_bwrap: bool, initial_feedback: str,
            ) -> dict[str, Any]:
                return {"ok": True, "pr_number": 55, "commit_sha": "a" * 40, "review_id": "rev-leg"}

            def legacy_recover(gh: Any, agile: Any, owner: str, short: str, sid: str) -> None:
                return None

            ctx = _base_ctx(
                td, agile, author_fn=legacy_author, recover_pr_fn=legacy_recover,
                review_fn=lambda **kw: {"approved": True, "author_family": "openai"},
                ship_fn=lambda **kw: {"ok": True, "delivered": True, "merge_sha": "b" * 40, "delivery_id": "del-leg"},
                oracle_fn=lambda **kw: {
                    "ok": True, "passed": False, "summary": "bug",
                    "defects": [{"title": "b", "repro": "GET /x", "expected": "1", "actual": "2"}],
                    "failed_checks": [{"name": "chk_x", "method": "GET", "path": "/x", "expect_status": 200}],
                },
            )
            res = _run_wf(td, "p3-leg", ctx, wf_id="wf-leg-1")
            self.assertTrue(res["paused"])
            self.assertEqual(res["reason"], "oracle_repair_failed")
            self.assertEqual(res["oracle"]["repair_author"]["reason"], "author_fn_missing_phase3_kwargs")


if __name__ == "__main__":
    unittest.main()
