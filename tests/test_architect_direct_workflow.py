"""Isolated DBOS tests for architect_direct cold-read brief, reviewer outage pause, stop_before_merge, and crash recovery."""
from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from typing import Any

from dbos import DBOS

from sov_workflow import qa_runner
from sov_workflow.runtime import (
    apply_execution_binding,
    launch_service_dbos,
    load_execution_binding,
    make_queue,
)


class _StubAgile:
    def __init__(self, stories: list[dict[str, Any]]) -> None:
        self.stories = [dict(s) for s in stories]
        self.evidence: dict[str, list[dict[str, Any]]] = {}
        self.paused: list[tuple[str, str]] = []
        self.transitions: list[tuple[str, str]] = []

    def rpc(self, op: str, **kwargs: Any) -> Any:
        if op == "list_sprint_stories":
            return list(self.stories)
        if op == "lint_story":
            return {"ok": True, "findings": []}
        if op == "transition_story":
            self.transitions.append((str(kwargs["story_id"]), str(kwargs["new_status"])))
            return {"ok": True}
        if op == "record_evidence":
            self.evidence.setdefault(str(kwargs["story_id"]), []).append(dict(kwargs))
            return {"id": f"ev-{len(self.evidence)}"}
        if op == "story_history":
            sid = str(kwargs["story_id"])
            return {"story": {"id": sid}, "evidence": list(self.evidence.get(sid, []))}
        if op == "pause_sprint":
            self.paused.append((str(kwargs["sprint_id"]), str(kwargs["reason"])))
            return {"ok": True}
        return {"ok": True}


class _StubGH:
    def __init__(self) -> None:
        self.labels: list[tuple[int, list[str]]] = []

    def list_check_runs(self, owner: str, repo: str, sha: str) -> list[dict[str, Any]]:
        return [{"id": 101, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]

    def add_labels(self, owner: str, repo: str, pr_number: int, labels: list[str]) -> None:
        self.labels.append((pr_number, list(labels)))


def _make_ctx(
    agile: _StubAgile,
    gh: _StubGH,
    *,
    author_fn: Any,
    review_fn: Any,
    ship_fn: Any,
    execution_mode: str = "architect_direct",
    stop_before_merge: bool = True,
) -> qa_runner.QARuntimeContext:
    return qa_runner.QARuntimeContext(
        repo_slug="sovereignworks/sov-canary",
        owner="sovereignworks",
        short="sov-canary",
        mirror_dir=Path("/tmp"),
        push_url="https://github.com/sovereignworks/sov-canary.git",
        enrolled={"owner": "sovereignworks", "external_product_repos": ("sov-canary",)},
        agent=object(),
        reviewer_agent=object(),
        agile=agile,
        agile_reviewer=agile,
        gh_builder=gh,
        gh_reviewer=gh,
        review_app_id=6105695,
        verify_checks_fn=lambda runs, required_checks: (True, []),
        author_fn=author_fn,
        review_fn=review_fn,
        ship_fn=ship_fn,
        oracle_fn=lambda **kw: {"ok": True, "passed": True},
        prior_delivery_fn=lambda *a, **kw: None,
        recover_pr_fn=lambda *a, **kw: None,
        program_code="CANARY",
        execution_mode=execution_mode,
        stop_before_merge=stop_before_merge,
    )


class TestArchitectDirectWorkflow(unittest.TestCase):
    def tearDown(self) -> None:
        with contextlib.suppress(Exception):
            DBOS.destroy()

    def test_cold_read_brief_persistence_and_stop_before_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sov-wf-brief-") as td:
            dsn = f"sqlite:///{Path(td) / 'wf.sqlite'}"
            agile = _StubAgile([
                {"id": "st-1", "title": "CAN-1 First story", "status": "ready"},
                {"id": "st-2", "title": "CAN-2 Second story", "status": "ready"},
            ])
            gh = _StubGH()
            seen_briefs: list[str] = []
            ship_calls = 0

            def fake_author(story: dict[str, Any], **kw: Any) -> dict[str, Any]:
                seen_briefs.append(str(kw.get("decision_brief") or ""))
                brief = f"- Intent: completed {story['id']}\n- Constraints: zero merge"
                agile.rpc("record_evidence", story_id=story["id"], kind="brief", passed=True, summary=brief)
                return {
                    "ok": True, "pr_number": 10 + len(seen_briefs), "pr_url": "https://example/pr",
                    "commit_sha": "a" * 40, "review_id": f"rev-{story['id']}", "rounds": 1,
                    "execution_mode": kw.get("execution_mode"), "decision_brief": brief,
                    "usage": [{"call_id": f"c-{story['id']}", "family": "openai", "input_tokens": 100, "output_tokens": 25}],
                }

            def fake_review(**kw: Any) -> dict[str, Any]:
                return {
                    "ok": True, "approved": True, "reviewer_families": ["anthropic"], "author_family": "openai",
                    "seats": [{"call_id": "rev-c1", "family": "anthropic", "verdict": "APPROVE", "input_tokens": 80, "output_tokens": 20}],
                }

            def fake_ship(**kw: Any) -> dict[str, Any]:
                nonlocal ship_calls
                ship_calls += 1
                return {"ok": True, "delivered": True, "merge_sha": "b" * 40}

            qa_runner.set_qa_runtime(_make_ctx(agile, gh, author_fn=fake_author, review_fn=fake_review, ship_fn=fake_ship))
            rt = launch_service_dbos("sov-qa-canary-test", dsn=dsn, schema="wf_qa_canary", app_version="v1")
            try:
                res = qa_runner.run_sprint_workflow("CANARY", "spr-1", 2, False, True)
            finally:
                rt.shutdown()

            self.assertTrue(res["ok"], res)
            self.assertTrue(res["stopped_before_merge"])
            self.assertEqual(res["completed_count"], 2)
            self.assertEqual(ship_calls, 0)
            self.assertEqual(seen_briefs[0], "")
            self.assertIn("Intent: completed st-1", seen_briefs[1])
            tel = res["sprint_telemetry"]
            self.assertEqual(tel["execution_mode"], "architect_direct")
            self.assertEqual(len(tel["usage"]), 4)
            self.assertIn("review_done_at", tel["stage_timestamps"])

    def test_reviewer_outage_pauses_without_approval_or_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sov-wf-outage-") as td:
            dsn = f"sqlite:///{Path(td) / 'wf.sqlite'}"
            agile = _StubAgile([{"id": "st-out", "title": "CAN-3 Outage check", "status": "ready"}])
            gh = _StubGH()
            ship_calls = 0

            def fake_author(story: dict[str, Any], **kw: Any) -> dict[str, Any]:
                return {"ok": True, "pr_number": 99, "commit_sha": "c" * 40, "review_id": "rev-out", "rounds": 1}

            def fake_review(**kw: Any) -> dict[str, Any]:
                return {
                    "ok": False, "approved": False, "retryable": True,
                    "reason": "reviewer_infra_failure", "seats": [],
                }

            def fake_ship(**kw: Any) -> dict[str, Any]:
                nonlocal ship_calls
                ship_calls += 1
                return {"ok": True, "delivered": True}

            qa_runner.set_qa_runtime(_make_ctx(agile, gh, author_fn=fake_author, review_fn=fake_review, ship_fn=fake_ship))
            rt = launch_service_dbos("sov-qa-outage-test", dsn=dsn, schema="wf_qa_canary", app_version="v1")
            try:
                res = qa_runner.run_sprint_workflow("CANARY", "spr-out", 2, False, True)
            finally:
                rt.shutdown()

            self.assertFalse(res["ok"])
            self.assertTrue(res["paused"])
            self.assertEqual(res["reason"], "reviewer_infra_failure")
            self.assertEqual(res["blocker"]["next_owner"], "architect")
            self.assertEqual(ship_calls, 0)
            self.assertEqual(gh.labels, [(99, ["needs-mark"])])
            self.assertEqual(len(agile.paused), 1)

    def test_crash_recovery_replays_completed_author_step_without_duplicate_pr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sov-wf-crash-") as td:
            dsn = f"sqlite:///{Path(td) / 'wf.sqlite'}"
            agile = _StubAgile([{"id": "st-rec", "title": "CAN-4 Recovery", "status": "ready"}])
            gh = _StubGH()
            author_calls = 0
            review_calls = 0

            def fake_author(story: dict[str, Any], **kw: Any) -> dict[str, Any]:
                nonlocal author_calls
                author_calls += 1
                return {"ok": True, "pr_number": 77, "commit_sha": "d" * 40, "review_id": "rev-rec", "rounds": 1}

            class _SimulatedCrash(BaseException):
                pass

            def crash_on_first_review(**kw: Any) -> dict[str, Any]:
                nonlocal review_calls
                review_calls += 1
                if review_calls == 1:
                    raise _SimulatedCrash("simulated_worker_kill")
                return {"ok": True, "approved": True, "reviewer_families": ["anthropic"], "author_family": "openai", "seats": []}

            qa_runner.set_qa_runtime(
                _make_ctx(agile, gh, author_fn=fake_author, review_fn=crash_on_first_review, ship_fn=lambda **kw: {})
            )
            rt1 = launch_service_dbos("sov-qa-crash-test", dsn=dsn, schema="wf_qa_canary", app_version="v1")
            make_queue("qa_sprints_canary", partition_concurrency=1)
            wf_id = "wf-crash-recovery-1"
            try:
                with self.assertRaises(_SimulatedCrash):
                    from dbos import SetWorkflowID
                    with SetWorkflowID(wf_id):
                        qa_runner.run_sprint_workflow("CANARY", "spr-rec", 1, False, True)
            finally:
                rt1.shutdown()

            self.assertEqual(author_calls, 1)
            # Relaunch fresh DBOS instance against the same durable SQLite system DB; completed author step must NOT re-run.
            rt2 = launch_service_dbos("sov-qa-crash-test", dsn=dsn, schema="wf_qa_canary", app_version="v1")
            make_queue("qa_sprints_canary", partition_concurrency=1)
            try:
                res = DBOS.retrieve_workflow(wf_id).get_result()
            finally:
                rt2.shutdown()

            self.assertTrue(res["ok"], res)
            self.assertTrue(res["stopped_before_merge"])
            self.assertEqual(author_calls, 1)
            self.assertEqual(review_calls, 2)

    def test_execution_binding_honors_mode_and_stop_before_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sov-wf-bind-") as td:
            bpath = Path(td) / "canary.json"
            bpath.write_text(
                json.dumps({
                    "schema_version": "sov.sprint.binding@1",
                    "program": "CANARY",
                    "sprint_id": "spr-canary-1",
                    "execution_mode": "architect_direct",
                    "stop_before_merge": True,
                }),
                encoding="utf-8",
            )
            loaded = load_execution_binding(bpath, expected_program="CANARY")
            self.assertEqual(loaded["execution_mode"], "architect_direct")
            args = Namespace(
                sprint_id=None, execution_binding=str(bpath), program="CANARY",
                oracle_contract=None, execution_mode="autonomous_sprint", stop_before_merge=False,
            )
            sid = apply_execution_binding(args)
            self.assertEqual(sid, "spr-canary-1")
            self.assertEqual(args.execution_mode, "architect_direct")
            self.assertTrue(args.stop_before_merge)

            bpath.write_text(
                json.dumps({
                    "schema_version": "sov.sprint.binding@1",
                    "program": "CANARY",
                    "sprint_id": "spr-canary-1",
                    "execution_mode": "bogus_mode",
                }),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_execution_binding(bpath, expected_program="CANARY")


if __name__ == "__main__":
    unittest.main()
