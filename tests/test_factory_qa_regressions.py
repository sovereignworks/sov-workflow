"""Permanent Factory QA isolated regression suite covering pinned HTTP defect, reviewer outage/block, restart, and accounting."""
from __future__ import annotations

import http.server
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sov_qa.oracle import replay_qa_plan

from sov_workflow import qa_runner as qr
from sov_workflow.runtime import build_sprint_autonomy_from_agile


class FactoryQARegressionTests(unittest.TestCase):
    def test_pinned_functional_defect_on_live_localhost_disposable_uat_repairs_and_passes(self) -> None:
        trial_branch = "trial/recovery-20261214"
        trusted_dep = {"environment": "disposable-uat", "deploy_cmd": ["/bin/true"], "smoke_cmd": ["/bin/true"], "deploy_timeout_s": 5.0, "smoke_timeout_s": 5.0}
        state = {"sha": "bad" + "0" * 37}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/feature":
                    ok = state["sha"].startswith("good")
                    self.send_response(200 if ok else 500)
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}' if ok else b'{"error":"defect"}')
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                return None

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            pinned = {"checks": [{"name": "feature_ok", "method": "GET", "path": "/feature", "expect_status": 200, "expect_contains": ["ok"]}]}
            # Pre-repair: live localhost check MUST fail with real HTTP 500
            pre_replay = replay_qa_plan(pinned, url)
            self.assertFalse(pre_replay["ok"])

            budget_used: dict[tuple[str, str], int] = {}

            class _Agile:
                def rpc(self, method: str, **kw):
                    if method == "list_sprint_stories":
                        return [{"id": "st-def-1", "title": "QA-1 Live defect", "status": "backlog"}]
                    if method == "lint_story":
                        return {"ok": True}
                    if method == "story_history":
                        evs = [{"kind": "repair_budget", "summary": f"{k}:attempt=1"} for (sid, k), n in budget_used.items() if sid == kw["story_id"] for _ in range(n)]
                        return {"evidence": evs, "deliveries": [], "reviews": [{"id": "r1", "status": "approved"}]}
                    if method == "record_evidence" and kw.get("kind") == "repair_budget":
                        k = str(kw["summary"]).split(":", 1)[0]
                        budget_used[(kw["story_id"], k)] = budget_used.get((kw["story_id"], k), 0) + 1
                    return {"ok": True}

            def fake_author(story, **kw):
                is_repair = bool(kw.get("require_red_green"))
                return {
                    "ok": True, "branch": "repair/st-def-1-r1" if is_repair else "story/st-def-1",
                    "base_branch": kw["base_branch"], "commit_sha": ("good" if is_repair else "bad") + "1" * 36,
                    "pr_number": 202 if is_repair else 201, "review_id": "rev-2" if is_repair else "rev-1", "rounds": 1,
                }

            def fake_ship(**kw):
                sha = ("good" if kw["pr_number"] == 202 else "bad") + "2" * 36
                state["sha"] = sha
                return {"ok": True, "delivered": True, "merge_sha": sha, "delivery_id": f"del-{kw['pr_number']}"}

            def real_http_oracle(**kw):
                rep = replay_qa_plan(pinned, kw["uat_url"])
                return {"ok": True, "passed": rep["ok"], "replay": rep, "failed_checks": [] if rep["ok"] else list(pinned["checks"])}

            gh_stub = SimpleNamespace(list_check_runs=lambda *_a: [{"name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}], add_labels=lambda *_a: None)
            qr.set_qa_runtime(qr.QARuntimeContext(
                program_code="CANARY", repo_slug="sovereignworks/sov-canary", owner="sovereignworks", short="sov-canary",
                mirror_dir=Path("/tmp"), push_url="https://github.com/sovereignworks/sov-canary.git", enrolled={},
                agent=SimpleNamespace(), reviewer_agent=SimpleNamespace(), agile=_Agile(), agile_reviewer=_Agile(),
                gh_builder=gh_stub, gh_reviewer=gh_stub, review_app_id=6105695, uat_url=url,
                enable_phase3_recovery=True, base_branch=trial_branch, deploy_config_override=trusted_dep,
                recover_pr_fn=lambda *_a, **_k: None, author_fn=fake_author, ship_fn=fake_ship,
                oracle_fn=real_http_oracle, review_fn=lambda **_k: {"ok": True, "approved": True, "author_family": "openai"},
                verify_checks_fn=lambda runs, required_checks: (True, []),
                prior_delivery_fn=lambda *_a: None, classify_oracle_fn=lambda _r: ("product_defect", True, "500 on /feature"),
                replay_plan_fn=replay_qa_plan,
            ))
            with mock.patch.object(qr.DBOS, "set_event"):
                res = qr.run_sprint_workflow.__wrapped__("CANARY", "sp-qa-1", 2, True, False)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["completed_count"], 1)
            self.assertEqual(res["sprint_telemetry"]["auto_recovered_failures"], 1)
            self.assertTrue(state["sha"].startswith("good"))
            self.assertTrue(replay_qa_plan(pinned, url)["ok"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_reviewer_outage_and_failed_approval_pause_with_zero_ship_calls(self) -> None:
        for label, review_result, expected_reason in (
            ("outage", {"ok": False, "approved": False, "retryable": True, "reason": "reviewer_429_outage"}, "reviewer_429_outage"),
            ("blocked", {"ok": True, "approved": False, "retryable": False, "reason": "changes_requested", "seats": [{"verdict": "REQUEST_CHANGES", "summary": "defect"}]}, "changes_requested"),
        ):
            with self.subTest(case=label):
                ship_calls = 0

                def fake_ship(**_kw):
                    nonlocal ship_calls
                    ship_calls += 1
                    return {"ok": True, "delivered": True, "merge_sha": "f" * 40}

                class _Agile:
                    def rpc(self, method: str, **kw):
                        if method == "list_sprint_stories":
                            return [{"id": "st-rev-1", "title": "QA-2 Review fail", "status": "backlog"}]
                        if method == "lint_story":
                            return {"ok": True}
                        if method == "story_history":
                            return {"evidence": [], "deliveries": [], "reviews": []}
                        return {"ok": True}

                gh_stub = SimpleNamespace(list_check_runs=lambda *_a: [{"name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}], add_labels=lambda *_a: None)
                qr.set_qa_runtime(qr.QARuntimeContext(
                    program_code="CANARY", repo_slug="sovereignworks/sov-canary", owner="sovereignworks", short="sov-canary",
                    mirror_dir=Path("/tmp"), push_url="https://github.com/sovereignworks/sov-canary.git", enrolled={},
                    agent=SimpleNamespace(), reviewer_agent=SimpleNamespace(), agile=_Agile(), agile_reviewer=_Agile(),
                    gh_builder=gh_stub, gh_reviewer=gh_stub, review_app_id=6105695, uat_url="http://127.0.0.1:18999",
                    enable_phase3_recovery=True, base_branch="trial/recovery-20261214",
                    deploy_config_override={"environment": "disp", "deploy_cmd": ["/bin/true"], "smoke_cmd": ["/bin/true"], "deploy_timeout_s": 5.0, "smoke_timeout_s": 5.0},
                    recover_pr_fn=lambda *_a, **_k: None,
                    author_fn=lambda s, **kw: {"ok": True, "branch": "story/st-rev-1", "base_branch": kw["base_branch"], "commit_sha": "a" * 40, "pr_number": 55, "review_id": "rev-55", "rounds": 1},
                    ship_fn=fake_ship, oracle_fn=lambda **_k: {"ok": True, "passed": True},
                    review_fn=lambda _r=review_result, **_k: dict(_r),
                    verify_checks_fn=lambda runs, required_checks: (True, []),
                    prior_delivery_fn=lambda *_a: None,
                ))
                with mock.patch.object(qr.DBOS, "set_event"):
                    res = qr.run_sprint_workflow.__wrapped__("CANARY", "sp-qa-rev", 2, True, False)
                self.assertFalse(res["ok"])
                self.assertTrue(res["paused"])
                self.assertEqual(res["reason"], expected_reason)
                self.assertEqual(ship_calls, 0)

    def test_unattended_operator_accounting_distinguishes_autonomous_assisted_and_unknown(self) -> None:
        stories = [{"id": "s1", "status": "verified"}]

        class _AgileClean:
            def rpc(self, method: str, **kw):
                return {"evidence": [], "deliveries": [{"id": "d1", "status": "verified"}], "reviews": [{"id": "r1", "status": "approved"}]}

        class _AgileAssisted:
            def rpc(self, method: str, **kw):
                return {
                    "evidence": [{"kind": "intervention", "summary": '{"resume_key":"rk-1","reason":"operator resume"}'}],
                    "deliveries": [{"id": "d1", "status": "verified"}], "reviews": [{"id": "r1", "status": "approved"}],
                }

        class _AgileError:
            def rpc(self, method: str, **kw):
                raise RuntimeError("agile_unreachable")

        rep_auto = build_sprint_autonomy_from_agile(_AgileClean(), "sp-1", stories)
        self.assertEqual(rep_auto["autonomy_status"], "autonomous")
        self.assertIs(rep_auto["is_assisted_sprint"], False)
        self.assertEqual(rep_auto["accounting_status"], "complete")

        rep_asst = build_sprint_autonomy_from_agile(_AgileAssisted(), "sp-1", stories)
        self.assertEqual(rep_asst["autonomy_status"], "assisted")
        self.assertIs(rep_asst["is_assisted_sprint"], True)
        self.assertEqual(rep_asst["assisted_episode_count"], 1)

        # Failed/missing history MUST report unknown (never falsely claim verified unattended!)
        rep_unk = build_sprint_autonomy_from_agile(_AgileError(), "sp-1", stories)
        self.assertEqual(rep_unk["autonomy_status"], "unknown")
        self.assertIsNone(rep_unk["is_assisted_sprint"])
        self.assertEqual(rep_unk["accounting_status"], "unknown")


if __name__ == "__main__":
    unittest.main()
