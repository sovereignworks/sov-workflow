"""Real-DBOS Hands-Off Graduation Test: CI timeout preservation, self-healing retry, restart recovery & telemetry."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner


class _GraduationAgile:
    def __init__(self, stories: list[dict[str, Any]]) -> None:
        self.stories = [dict(s) for s in stories]
        self.paused_reasons: list[str] = []

    def rpc(self, method: str, **kwargs: Any) -> Any:
        if method == "list_sprint_stories":
            return [dict(s) for s in self.stories]
        if method == "lint_story":
            return {"ok": True}
        if method == "transition_story":
            for s in self.stories:
                if s["id"] == kwargs["story_id"]:
                    s["status"] = str(kwargs["new_status"])
            return {"ok": True}
        if method == "pause_sprint":
            self.paused_reasons.append(str(kwargs.get("reason") or ""))
            return {"ok": True}
        return {"ok": True}


class _GraduationGH:
    def __init__(self) -> None:
        self.ci_mode: dict[str, str] = {}
        self.labels: list[tuple[int, list[str]]] = []

    def list_check_runs(self, _o: str, _s: str, sha: str) -> list[dict[str, Any]]:
        if self.ci_mode.get(sha) == "timeout":
            return [{"id": 1, "name": "test", "app_id": 15368, "status": "in_progress", "conclusion": None}]
        return [{"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]

    def add_labels(self, _o: str, _s: str, pr_number: int, labels: list[str]) -> None:
        self.labels.append((pr_number, list(labels)))


def _verify_checks(runs: list[dict[str, Any]], *, required_checks: dict[str, set[int]]) -> tuple[bool, list[str]]:
    missing: list[str] = []
    for name, app_ids in required_checks.items():
        if not any(
            r.get("name") == name and r.get("app_id") in app_ids
            and r.get("status") == "completed" and r.get("conclusion") == "success"
            for r in runs
        ):
            missing.append(name)
    return not missing, missing


class TestQARunnerGraduation(unittest.TestCase):
    def test_hands_off_graduation_ci_timeout_and_worker_restart_on_real_dbos(self) -> None:
        stories = [
            {"id": "grad-s1", "title": "GRAD-01: Clean first-pass", "body": "AC", "status": "ready"},
            {"id": "grad-s2", "title": "GRAD-02: Self-heal round 2", "body": "AC", "status": "ready"},
            {"id": "grad-s3", "title": "GRAD-03: CI delay + worker restart", "body": "AC", "status": "ready"},
        ]
        agile = _GraduationAgile(stories)
        gh = _GraduationGH()
        author_calls: list[str] = []
        open_prs: dict[str, dict[str, Any]] = {}
        shipped_prs: list[int] = []

        def _author_fn(story: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            sid = str(story["id"])
            author_calls.append(sid)
            pr_num = len(author_calls)
            sha = f"{pr_num}" * 40
            rec = {
                "ok": True, "pr_number": pr_num, "commit_sha": sha,
                "review_id": f"rev-{sid}", "rounds": 2 if sid == "grad-s2" else 1,
            }
            open_prs[sid] = rec
            agile.rpc("transition_story", story_id=sid, new_status="in_review")
            if sid == "grad-s3":
                gh.ci_mode[sha] = "timeout"
            return rec

        def _recover_pr(_gh: Any, _ag: Any, _o: str, _s: str, sid: str) -> dict[str, Any] | None:
            rec = open_prs.get(sid)
            return {**rec, "merged": False} if rec else None

        def _ship_fn(*, pr_number: int, story_id: str, **_kw: Any) -> dict[str, Any]:
            shipped_prs.append(pr_number)
            open_prs.pop(story_id, None)
            return {"ok": True, "delivered": True, "merge_sha": f"{pr_number}" * 40, "delivery_id": f"del-{story_id}"}

        with tempfile.TemporaryDirectory(prefix="sov-wf-grad-") as td:
            db_url = f"sqlite:///{Path(td) / 'dbos.sqlite'}"
            ctx = qa_runner.QARuntimeContext(
                repo_slug="sovereignworks/grad", owner="sovereignworks", short="grad",
                mirror_dir=Path(td), push_url="https://example.invalid/grad.git",
                enrolled={"owner": "sovereignworks", "external_product_repos": ["grad"]},
                agent=object(), reviewer_agent=object(), agile=agile, agile_reviewer=agile,
                gh_builder=gh, gh_reviewer=gh, review_app_id=6105695, uat_url="http://127.0.0.1:9",
                ci_timeout_s=0.05, max_story_attempts=3, require_bwrap=False,
                author_fn=_author_fn,
                review_fn=lambda **_kw: {"ok": True, "approved": True, "author_family": "openai"},
                ship_fn=_ship_fn,
                oracle_fn=lambda **_kw: {"ok": True, "passed": True},
                verify_checks_fn=_verify_checks,
                prior_delivery_fn=lambda *_a, **_kw: None,
                recover_pr_fn=_recover_pr,
            )

            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="qa-graduation-test", system_database_url=db_url))
            DBOS.launch()
            try:
                qa_runner.set_qa_runtime(ctx)
                with mock.patch.object(qa_runner.time, "sleep"):
                    run1 = qa_runner.run_sprint_workflow("GRAD", "sp-grad", max_story_attempts=3, has_uat=True)
                self.assertFalse(run1["ok"], run1)
                self.assertEqual(run1["reason"], "ci_timeout")
                self.assertEqual(run1["story_id"], "grad-s3")
                self.assertEqual(len(run1["processed"]), 2)
                self.assertEqual(author_calls, ["grad-s1", "grad-s2", "grad-s3"])
                self.assertEqual(gh.labels, [], "CI timeout must not add needs-mark or rewrite code")
                t1 = run1["sprint_telemetry"]
                self.assertEqual(t1["autonomous_completions"], 2)
                self.assertEqual(t1["auto_recovered_failures"], 1)
                self.assertEqual(t1["escalations_paused"], 1)
                self.assertEqual(t1["model_calls"], {"author": 4, "review": 2, "oracle": 2})
            finally:
                DBOS.destroy(destroy_registry=False)

            # Simulate real worker restart (brand-new DBOS instance on same durable DB) after CI unblocks.
            gh.ci_mode["3" * 40] = "pass"
            DBOS(config=DBOSConfig(name="qa-graduation-test", system_database_url=db_url))
            DBOS.launch()
            try:
                qa_runner.set_qa_runtime(ctx)
                run2 = qa_runner.run_sprint_workflow("GRAD", "sp-grad", max_story_attempts=3, has_uat=True)
                self.assertTrue(run2["ok"], run2)
                self.assertEqual(run2["completed_count"], 1)
                self.assertEqual(author_calls, ["grad-s1", "grad-s2", "grad-s3"], "Must NOT re-author on resume")
                self.assertEqual(shipped_prs, [1, 2, 3])
                self.assertEqual([s["status"] for s in agile.stories], ["verified", "verified", "verified"])
                t2 = run2["sprint_telemetry"]
                self.assertEqual(t2["autonomous_completions"], 1)
                self.assertEqual(t2["auto_recovered_failures"], 1)
                self.assertEqual(t2["neon_interventions"], 0)
                self.assertEqual(t2["human_interventions"], 0)
                self.assertEqual(t2["model_calls"], {"author": 0, "review": 1, "oracle": 1})
            finally:
                DBOS.destroy(destroy_registry=False)


if __name__ == "__main__":
    unittest.main()
