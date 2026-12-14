"""Offline end-to-end tests proving Control binding -> runtime -> workflow isolation for Scenarios A & B."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sov_workflow import qa_runner as qr
from sov_workflow.runtime import (
    apply_execution_binding,
    build_qa_runtime_kwargs,
    load_dsn_file,
    load_execution_binding,
    parse_qa_args,
)


def _base_cli(td: Path, *extra: str) -> list[str]:
    for name in ("dsn", "tok"):
        p = td / name
        p.write_text("dummy", encoding="utf-8")
        p.chmod(0o600)
    enr = td / "enrolled.json"
    enr.write_text(json.dumps({"owner": "sovereignworks", "external_product_repos": ["sov-canary"]}), encoding="utf-8")
    return [
        "--dbos-dsn-file", str(td / "dsn"), "--program", "CANARY", "--repo", "sovereignworks/sov-canary",
        "--mirror-dir", str(td), "--push-url", "https://github.com/sovereignworks/sov-canary.git",
        "--agent-token-file", str(td / "tok"), "--agile-token-file", str(td / "tok"),
        "--builder-github-token-file", str(td / "tok"), "--reviewer-github-token-file", str(td / "tok"),
        "--review-app-id", "6105695", "--enrolled-repos", str(enr), *extra,
    ]


class IsolatedTrialWorkflowTests(unittest.TestCase):
    def test_binding_fail_closed_on_tamper_mismatch_and_missing_deploy_config(self) -> None:
        with tempfile.TemporaryDirectory() as td_raw:
            td = Path(td_raw)
            dep = td / "disp.toml"
            dep.write_text('environment = "disp"\ndeploy_cmd = ["/bin/true"]\nsmoke_cmd = ["/bin/true"]\n', encoding="utf-8")
            bpath = td / "canary.json"
            binding = {
                "schema_version": "sov.sprint.binding@1", "program": "CANARY", "sprint_id": "sp-iso-1",
                "base_branch": "trial/recovery-20261214", "enable_phase3_recovery": True,
                "deploy_config_path": str(dep), "deploy_config_sha256": hashlib.sha256(dep.read_bytes()).hexdigest(),
                "uat_url": "http://127.0.0.1:18999",
            }
            bpath.write_text(json.dumps(binding), encoding="utf-8")

            # Valid binding applies base_branch, enable_phase3_recovery, deploy_config, uat_url
            args = parse_qa_args(_base_cli(td, "--execution-binding", str(bpath)))
            self.assertEqual(apply_execution_binding(args), "sp-iso-1")
            self.assertEqual(args.base_branch, "trial/recovery-20261214")
            self.assertTrue(args.enable_phase3_recovery)
            self.assertEqual(args.deploy_config, str(dep))
            self.assertEqual(args.uat_url, "http://127.0.0.1:18999")

            # CLI base-branch mismatch (including explicit --base-branch main!) & UAT URL mismatch -> fail closed
            for extra_cli, err_re in (
                (["--base-branch", "trial/wrong"], "execution_binding_base_branch_mismatch"),
                (["--base-branch", "main"], "execution_binding_base_branch_mismatch"),
                (["--uat-url", "http://127.0.0.1:19999"], "execution_binding_uat_url_mismatch"),
            ):
                args_mis = parse_qa_args(_base_cli(td, "--execution-binding", str(bpath), *extra_cli))
                with self.assertRaisesRegex(ValueError, err_re):
                    apply_execution_binding(args_mis)

            # Binding with explicit enable_phase3_recovery=False MUST override CLI --enable-phase3-recovery
            bpath_off = td / "binding_off.json"
            bpath_off.write_text(json.dumps({**binding, "enable_phase3_recovery": False, "stop_before_merge": False}), encoding="utf-8")
            args_off = parse_qa_args(_base_cli(td, "--execution-binding", str(bpath_off), "--enable-phase3-recovery", "--stop-before-merge"))
            apply_execution_binding(args_off)
            self.assertFalse(args_off.enable_phase3_recovery)
            self.assertFalse(args_off.stop_before_merge)

            # Missing/empty DSN files raise FileNotFoundError / ValueError cleanly (never UnboundLocalError)
            with self.assertRaises(FileNotFoundError):
                load_dsn_file(td / "nonexistent.dsn")
            empty_dsn = td / "empty.dsn"
            empty_dsn.write_text("   \n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_dsn_file(empty_dsn)

            # Non-main base_branch without deploy-config -> fail closed in build_qa_runtime_kwargs
            args_no_dep = parse_qa_args(_base_cli(td, "--base-branch", "trial/recovery-20261214"))
            with self.assertRaisesRegex(ValueError, "isolated_base_branch_requires_trusted_deploy_config"):
                build_qa_runtime_kwargs(args_no_dep)

            # Tampered deploy config file -> fail closed in load_execution_binding
            dep.write_text("# modified\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "execution_binding_deploy_config_sha_mismatch"):
                load_execution_binding(bpath, expected_program="CANARY")

            # Expired binding -> fail closed BEFORE any workflow/DBOS side effects!
            binding_exp = {**binding, "expires_at": "2020-01-01T00:00:00+00:00"}
            bexp = td / "expired.json"
            bexp.write_text(json.dumps(binding_exp), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "execution_binding_expired"):
                load_execution_binding(bexp, expected_program="CANARY")

    def test_workflow_threads_isolated_base_and_deploy_override_through_scenarios_a_and_b(self) -> None:
        trial_branch = "trial/recovery-20261214"
        trusted_dep = {"environment": "disp", "deploy_cmd": ["/bin/true"], "smoke_cmd": ["/bin/true"], "deploy_timeout_s": 5.0, "smoke_timeout_s": 5.0}
        seen: dict[str, list] = {"recover": [], "author": [], "rebase": [], "ship": [], "oracle": []}
        budget_used: dict[tuple[str, str], int] = {}

        class _Agile:
            def rpc(self, method: str, **kw):
                if method == "list_sprint_stories":
                    return [
                        {"id": "st-a-0001", "title": "TRIAL-1 Conflict", "status": "in_review"},
                        {"id": "st-b-0002", "title": "TRIAL-2 Defect", "status": "backlog"},
                    ]
                if method == "lint_story":
                    return {"ok": True}
                if method == "story_history":
                    evs = [{"kind": "repair_budget", "summary": f"{k}:attempt=1"} for (sid, k), n in budget_used.items() if sid == kw["story_id"] for _ in range(n)]
                    return {"evidence": evs, "deliveries": [], "reviews": [{"id": "r1", "status": "approved"}]}
                if method == "record_evidence" and kw.get("kind") == "repair_budget":
                    kind = str(kw["summary"]).split(":", 1)[0]
                    budget_used[(kw["story_id"], kind)] = budget_used.get((kw["story_id"], kind), 0) + 1
                return {"ok": True}

        def fake_recover(gh, agile, owner, short, sid, *, branch_name: str = "", base_branch: str = "main"):
            seen["recover"].append((sid, branch_name, base_branch))
            if sid == "st-a-0001" and not branch_name:
                return {"ok": True, "pr_number": 101, "commit_sha": "1" * 40, "review_id": "rev-a1", "merged": False, "base_branch": base_branch}
            return None

        def fake_author(
            story, *, repo_slug, mirror_dir, push_url, enrolled, agent, agile=None, gh=None,
            base_branch="main", max_rounds=2, pr_number=None, select=None, require_bwrap=True,
            initial_feedback="", execution_mode="autonomous_sprint", decision_brief="",
            parent_commit_sha="", branch_name="", require_red_green=False, reparent_onto_base=False,
        ):
            seen["author"].append((story["id"], pr_number, base_branch, parent_commit_sha or None, require_red_green or None, reparent_onto_base))
            if story["id"] == "st-a-0001":
                return {"ok": True, "branch": "story/st-a-0001", "base_branch": base_branch, "commit_sha": "2" * 40, "pr_number": 101, "review_id": "rev-a2", "rounds": 1}
            if require_red_green:
                return {"ok": True, "branch": "repair/st-b-0002-r1", "base_branch": base_branch, "commit_sha": "4" * 40, "pr_number": 202, "review_id": "rev-b2", "rounds": 1}
            return {"ok": True, "branch": "story/st-b-0002", "base_branch": base_branch, "commit_sha": "3" * 40, "pr_number": 201, "review_id": "rev-b1", "rounds": 1}

        def fake_rebase(mirror_dir, *, push_url, branch, base_branch="main", git_token=None):
            seen["rebase"].append((branch, base_branch))
            return {"ok": False, "reason": "text_conflict", "base_sha": "9" * 40, "conflict_files": ["app.py"]}

        ship_calls = {"a": 0}

        def fake_ship(**kw):
            seen["ship"].append((kw["pr_number"], kw.get("expected_base_branch"), kw.get("deploy_config_override")))
            if kw["pr_number"] == 101 and ship_calls["a"] == 0:
                ship_calls["a"] += 1
                return {"ok": False, "delivered": False, "reason": "merge_conflict"}
            return {"ok": True, "delivered": True, "merge_sha": "f" * 40, "delivery_id": f"del-{kw['pr_number']}"}

        oracle_calls = {"b": 0}

        def fake_oracle(**kw):
            seen["oracle"].append((kw["story_id"], kw.get("base_branch")))
            if kw["story_id"] == "st-b-0002" and oracle_calls["b"] == 0:
                oracle_calls["b"] += 1
                return {"ok": True, "passed": False, "failed_checks": [{"path": "/defect", "expect_status": 200}], "replay": {"ok": False, "results": [{"ok": False, "status": 500}]}}
            return {"ok": True, "passed": True}

        gh_stub = SimpleNamespace(list_check_runs=lambda *_a: [{"name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}], add_labels=lambda *_a: None)
        ctx = qr.QARuntimeContext(
            program_code="CANARY", repo_slug="sovereignworks/sov-canary", owner="sovereignworks", short="sov-canary",
            mirror_dir=Path("/tmp"), push_url="https://github.com/sovereignworks/sov-canary.git", enrolled={},
            agent=SimpleNamespace(), reviewer_agent=SimpleNamespace(), agile=_Agile(), agile_reviewer=_Agile(),
            gh_builder=gh_stub, gh_reviewer=gh_stub, review_app_id=6105695, uat_url="http://127.0.0.1:18999",
            enable_phase3_recovery=True, base_branch=trial_branch, deploy_config_override=trusted_dep,
            recover_pr_fn=fake_recover, author_fn=fake_author, rebase_fn=fake_rebase, ship_fn=fake_ship,
            oracle_fn=fake_oracle, review_fn=lambda **_k: {"ok": True, "approved": True, "author_family": "openai"},
            verify_checks_fn=lambda runs, required_checks: (True, []),
            prior_delivery_fn=lambda *_a: None, classify_oracle_fn=lambda _r: ("product_defect", True, "500 on /defect"),
            replay_plan_fn=lambda plan, url, uat_auth=None: {"ok": True, "url": url, "checks": plan["checks"]},
        )
        qr.set_qa_runtime(ctx)
        with mock.patch.object(qr.DBOS, "set_event"):
            res = qr.run_sprint_workflow.__wrapped__("CANARY", "sp-iso-1", 2, True, False)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["completed_count"], 2)
        self.assertEqual(res["sprint_telemetry"]["auto_recovered_failures"], 2)
        # Verify EVERY single boundary stayed pinned to trial/recovery-20261214 & trusted_dep (ZERO "main"!)
        self.assertTrue(all(b == trial_branch for _, _, b in seen["recover"]))
        self.assertTrue(all(b == trial_branch for _, _, b, _, _, _ in seen["author"]))
        self.assertEqual(seen["author"][0], ("st-a-0001", 101, trial_branch, "9" * 40, None, True))
        self.assertEqual(seen["author"][1], ("st-b-0002", None, trial_branch, None, None, False))
        self.assertEqual(seen["author"][2], ("st-b-0002", None, trial_branch, None, True, False))
        self.assertEqual(seen["rebase"], [("story/st-a-0001", trial_branch)])
        self.assertTrue(all(b == trial_branch and dep == trusted_dep for _, b, dep in seen["ship"]))
        self.assertTrue(all(b == trial_branch for _, b in seen["oracle"]))

    def test_pinned_sov_qa_author_compat_on_main_conflict_and_budget_guard_on_isolated(self) -> None:
        pinned_calls: list[dict] = []

        def pinned_author(
            story, *, repo_slug, mirror_dir, push_url, enrolled, agent, agile=None, gh=None,
            max_rounds=2, pr_number=None, select=None, require_bwrap=True, initial_feedback="",
            parent_commit_sha="", branch_name="", require_red_green=False,
        ):
            pinned_calls.append({"sid": story["id"], "pr": pr_number, "parent": parent_commit_sha, "branch": branch_name})
            return {"ok": True, "commit_sha": "2" * 40, "pr_number": pr_number or 101, "review_id": "rev-p1", "rounds": 1}

        budget_calls: list[tuple[str, dict]] = []

        class _BudgetAgile:
            def rpc(self, method: str, **kw):
                budget_calls.append((method, kw))
                return {"evidence": [], "deliveries": [], "reviews": []} if method == "story_history" else {"ok": True}

        # 1. On main, pinned sov-qa@e52883ae author (lacking reparent_onto_base) works cleanly on conflict recovery
        ctx_main = qr.QARuntimeContext(
            program_code="CANARY", repo_slug="sovereignworks/sov-canary", owner="sovereignworks", short="sov-canary",
            mirror_dir=Path("/tmp"), push_url="https://github.com/sovereignworks/sov-canary.git", enrolled={},
            agent=SimpleNamespace(), reviewer_agent=SimpleNamespace(), agile=_BudgetAgile(), agile_reviewer=_BudgetAgile(),
            gh_builder=SimpleNamespace(), gh_reviewer=SimpleNamespace(), review_app_id=6105695,
            enable_phase3_recovery=True, base_branch="main", author_fn=pinned_author,
        )
        qr.set_qa_runtime(ctx_main)
        res_main = qr.step_author_story.__wrapped__(
            {"id": "st-pin-1", "title": "Main conflict"}, 101, "fix conflict", "",
            "main", "9" * 40, "story/st-pin-1", False, 1, True,
        )
        self.assertTrue(res_main["ok"], res_main)
        self.assertEqual(pinned_calls[0]["parent"], "9" * 40)

        # 2. On non-main isolated branch, incompatible pinned author fails closed BEFORE consuming conflict repair budget!
        ctx_iso = qr.QARuntimeContext(
            program_code="CANARY", repo_slug="sovereignworks/sov-canary", owner="sovereignworks", short="sov-canary",
            mirror_dir=Path("/tmp"), push_url="https://github.com/sovereignworks/sov-canary.git", enrolled={},
            agent=SimpleNamespace(), reviewer_agent=SimpleNamespace(), agile=_BudgetAgile(), agile_reviewer=_BudgetAgile(),
            gh_builder=SimpleNamespace(), gh_reviewer=SimpleNamespace(), review_app_id=6105695,
            enable_phase3_recovery=True, base_branch="trial/recovery-20261214", author_fn=pinned_author,
            ship_fn=lambda **_kw: {"ok": False, "delivered": False, "reason": "merge_conflict"},
            rebase_fn=lambda *_a, **_kw: {"ok": False, "reason": "text_conflict", "base_sha": "9" * 40, "conflict_files": ["a.py"]},
        )
        qr.set_qa_runtime(ctx_iso)
        tel = {"phase_timings_s": {"ship": 0.0, "coding": 0.0, "ci_wait": 0.0, "review": 0.0, "oracle": 0.0}, "stage_timestamps": {}, "model_calls": {"author": 0, "review": 0, "oracle": 0}}
        _ship, _rec, err = qr._ship_with_conflict_recovery(
            ctx_iso, "CANARY", "sp-1", {"id": "st-pin-2", "title": "Iso conflict"},
            sid="st-pin-2", pr_number=101, branch="story/st-pin-2", review_id="rev-1", decision_brief="", tel=tel,
        )
        self.assertEqual(err, "conflict_repair_failed")
        self.assertFalse(any(m == "record_evidence" and kw.get("kind") == "repair_budget" for m, kw in budget_calls))


if __name__ == "__main__":
    unittest.main()
