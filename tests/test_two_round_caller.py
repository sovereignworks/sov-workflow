"""Deterministic zero-model tests for two-round review caller propagation in sov_workflow.qa_runner."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner

SHA1 = "a" * 40
SHA2 = "b" * 40


class _StubGH:
    def __init__(self) -> None:
        self.labels: list[tuple[int, list[str]]] = []

    def list_check_runs(self, _o: str, _s: str, _sha: str) -> list[dict[str, Any]]:
        return [{"name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]

    def add_labels(self, _o: str, _s: str, pr_num: int, labels: list[str]) -> None:
        self.labels.append((pr_num, list(labels)))


class _StubAgile:
    def __init__(self, sid: str, *, status: str = "ready") -> None:
        self.sid = sid
        self.status = status
        self.pauses: list[tuple[str, str]] = []

    def rpc(self, op: str, **kw: Any) -> Any:
        if op == "list_sprint_stories":
            return [{"id": self.sid, "title": "S01 Two-round caller test", "status": self.status}]
        if op == "lint_story":
            return {"ok": True}
        if op == "pause_sprint":
            self.pauses.append((str(kw.get("sprint_id")), str(kw.get("reason"))))
        return {"ok": True}


class TestTwoRoundCallerPropagation(unittest.TestCase):
    def test_propagates_stable_key_expected_head_stops_author_and_surfaces_one_decision(self) -> None:
        sid = "st-two-round-01"
        author_calls: list[dict[str, Any]] = []
        review_calls: list[dict[str, Any]] = []
        decision_payload = {
            "next_owner": "architect",
            "reason": "round_2_needs_more_work",
            "task_key": f"sovereignworks/sov-canary:story:{sid}",
            "pr_key": "sovereignworks/sov-canary#12",
            "head_sha": SHA2,
            "prior_sha": SHA1,
            "round_number": 2,
            "max_rounds": 2,
            "findings": ["app.py:12 missing edge check"],
            "dissent": [{"round": 1}, {"round": 2}],
            "stop_automatic_calls": True,
        }

        def fake_author(story: dict[str, Any], **kw: Any) -> dict[str, Any]:
            author_calls.append({"story": story, **kw})
            sha = SHA1 if len(author_calls) == 1 else SHA2
            return {"ok": True, "pr_number": 12, "commit_sha": sha, "review_id": f"rev-{len(author_calls)}", "branch": "story/st-two-round"}

        def fake_review(
            *,
            repo_slug: str,
            pr_number: int,
            enrolled: dict[str, Any],
            gh: Any,
            agent: Any,
            agile: Any,
            review_id: str | None,
            reviewer_id: str,
            ledger_path: Path | None,
            task_key: str | None = None,
            expected_head_sha: str | None = None,
            review_profile: str = "standard",
        ) -> dict[str, Any]:
            review_calls.append({
                "repo_slug": repo_slug,
                "pr_number": pr_number,
                "task_key": task_key,
                "expected_head_sha": expected_head_sha,
                "review_profile": review_profile,
                "ledger_path": ledger_path,
            })
            if len(review_calls) == 1:
                return {"ok": True, "approved": False, "reason": "changes_requested", "seats": [{"verdict": "CHANGES_REQUESTED", "findings": ["app.py:10 bug"]}]}
            return {
                "ok": True,
                "approved": False,
                "reason": "round_2_needs_more_work",
                "stop_automatic_calls": True,
                "escalate_to_architect": True,
                "next_owner": "architect",
                "architect_decision": decision_payload,
                "retryable": True,  # Even if retryable were set, stop_automatic_calls must NOT retry!
                "seats": [{"verdict": "CHANGES_REQUESTED", "findings": ["app.py:12 missing edge check"]}],
            }

        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "review_ledger.json"
            agile = _StubAgile(sid)
            gh = _StubGH()
            ctx = qa_runner.QARuntimeContext(
                repo_slug="sovereignworks/sov-canary",
                owner="sovereignworks",
                short="sov-canary",
                mirror_dir=Path(td),
                push_url="https://example.invalid/r.git",
                enrolled={"owner": "sovereignworks", "external_product_repos": ["sov-canary"]},
                agent=object(),
                reviewer_agent=object(),
                agile=agile,
                agile_reviewer=agile,
                gh_builder=gh,
                gh_reviewer=gh,
                review_app_id=6105695,
                ledger_path=ledger,
                review_profile="standard",
                verify_checks_fn=lambda runs, **_kw: (True, []),
                author_fn=fake_author,
                review_fn=fake_review,
                ship_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("must_not_ship")),
                oracle_fn=lambda **_kw: (_ for _ in ()).throw(AssertionError("must_not_oracle")),
                prior_delivery_fn=lambda *_a, **_kw: None,
                recover_pr_fn=lambda *_a, **_kw: None,
                program_code="CANARY",
            )
            qa_runner.set_qa_runtime(ctx)
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="qa-two-round-caller-test", system_database_url=f"sqlite:///{Path(td) / 'dbos.sqlite'}"))
            DBOS.launch()
            try:
                # max_story_attempts=4 proves stop_automatic_calls stops after R2 with ZERO 3rd/4th author calls.
                res = qa_runner.run_sprint_workflow("CANARY", "sp-2r", max_story_attempts=4, has_uat=True)
            finally:
                DBOS.destroy(destroy_registry=False)

            self.assertFalse(res["ok"])
            self.assertTrue(res["paused"])
            self.assertEqual(len(author_calls), 2)
            self.assertEqual(len(review_calls), 2)
            self.assertEqual(review_calls[0]["task_key"], f"sovereignworks/sov-canary:story:{sid}")
            self.assertEqual(review_calls[0]["expected_head_sha"], SHA1)
            self.assertEqual(review_calls[1]["task_key"], f"sovereignworks/sov-canary:story:{sid}")
            self.assertEqual(review_calls[1]["expected_head_sha"], SHA2)
            self.assertEqual(review_calls[1]["ledger_path"], ledger)
            self.assertEqual(res["reason"], "round_2_needs_more_work")
            self.assertEqual(res["blocker"]["next_owner"], "architect")
            self.assertEqual(res["architect_decision"], decision_payload)
            self.assertEqual(len(agile.pauses), 1)

    def test_backward_compat_with_pinned_review_fn_without_new_kwargs(self) -> None:
        seen: list[dict[str, Any]] = []

        def legacy_review(
            *,
            repo_slug: str,
            pr_number: int,
            enrolled: dict[str, Any],
            gh: Any,
            agent: Any,
            agile: Any,
            review_id: str | None,
            reviewer_id: str,
            ledger_path: Path | None,
        ) -> dict[str, Any]:
            seen.append({"repo_slug": repo_slug, "pr_number": pr_number, "ledger_path": ledger_path})
            return {"ok": True, "approved": True, "seats": []}

        ctx = qa_runner.QARuntimeContext(
            repo_slug="sovereignworks/sov-canary",
            owner="sovereignworks",
            short="sov-canary",
            enrolled={},
            gh_reviewer=object(),
            reviewer_agent=object(),
            agile_reviewer=object(),
            review_fn=legacy_review,
        )
        kwargs = qa_runner._review_call_kwargs(ctx, pr_number=7, review_id="r-1", task_key="tk-1", expected_head_sha=SHA1)
        self.assertNotIn("task_key", kwargs)
        self.assertNotIn("expected_head_sha", kwargs)
        res = legacy_review(**kwargs)
        self.assertTrue(res["approved"])
        self.assertEqual(len(seen), 1)

    def test_oracle_repair_review_architect_escalation_preserved_in_pause(self) -> None:
        sid = "st-oracle-esc"
        decision_payload = {
            "next_owner": "architect",
            "reason": "round_2_needs_more_work",
            "task_key": f"sovereignworks/sov-canary:story:{sid}",
            "head_sha": SHA2,
            "stop_automatic_calls": True,
        }
        with tempfile.TemporaryDirectory() as td:
            agile = _StubAgile(sid, status="in_review")
            gh = _StubGH()
            ctx = qa_runner.QARuntimeContext(
                repo_slug="sovereignworks/sov-canary",
                owner="sovereignworks",
                short="sov-canary",
                mirror_dir=Path(td),
                push_url="https://example.invalid/r.git",
                enrolled={"owner": "sovereignworks", "external_product_repos": ["sov-canary"]},
                agent=object(),
                reviewer_agent=object(),
                agile=agile,
                agile_reviewer=agile,
                gh_builder=gh,
                gh_reviewer=gh,
                review_app_id=6105695,
                ledger_path=Path(td) / "review_ledger.json",
                enable_phase3_recovery=True,
                verify_checks_fn=lambda *_a, **_kw: (True, []),
                author_fn=lambda *_a, **_kw: {"ok": True, "pr_number": 8, "commit_sha": SHA2, "review_id": "rev-rep", "rounds": 1},
                review_fn=lambda *_a, **_kw: {"ok": True, "approved": False, "reason": "round_2_needs_more_work", "stop_automatic_calls": True, "escalate_to_architect": True, "next_owner": "architect", "architect_decision": decision_payload, "seats": []},
                ship_fn=lambda *_a, **_kw: {"ok": True, "delivered": True, "merge_sha": SHA1, "delivery_id": "del-1"},
                oracle_fn=lambda *_a, **_kw: {"ok": False, "passed": False, "reason": "oracle_failed", "failed_checks": [{"name": "c1"}]},
                classify_oracle_fn=lambda _r: ("app_defect", True, "failed_check"),
                prior_delivery_fn=lambda *_a, **_kw: {"merge_sha": SHA1, "delivery_id": "del-1", "author_family": "google"},
                recover_pr_fn=lambda *_a, **_kw: None,
                program_code="CANARY",
            )
            qa_runner.set_qa_runtime(ctx)
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="qa-oracle-esc-test", system_database_url=f"sqlite:///{Path(td) / 'dbos.sqlite'}"))
            DBOS.launch()
            try:
                res = qa_runner.run_sprint_workflow("CANARY", "sp-orc", max_story_attempts=2, has_uat=True)
            finally:
                DBOS.destroy(destroy_registry=False)

            self.assertFalse(res["ok"])
            self.assertTrue(res["paused"])
            self.assertEqual(res["blocker"]["next_owner"], "architect")
            self.assertEqual(res["architect_decision"], decision_payload)
            self.assertEqual(res["oracle"]["repair_review"]["architect_decision"], decision_payload)


if __name__ == "__main__":
    unittest.main()
