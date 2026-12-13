"""Real-DBOS Hands-Off Graduation Test: CI failure vs timeout, review retry telemetry & durable crash recovery."""
from __future__ import annotations

import json
import os
import subprocess
import sys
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
        self.ci_runs: dict[str, list[dict[str, Any]]] = {}
        self.labels: list[tuple[int, list[str]]] = []

    def list_check_runs(self, _o: str, _s: str, sha: str) -> list[dict[str, Any]]:
        return list(self.ci_runs.get(sha) or [{"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}])

    def add_labels(self, _o: str, _s: str, pr_number: int, labels: list[str]) -> None:
        self.labels.append((pr_number, list(labels)))


def _verify_checks(runs: list[dict[str, Any]], *, required_checks: dict[str, set[int]]) -> tuple[bool, list[str]]:
    missing = [
        name for name, app_ids in required_checks.items()
        if not any(
            r.get("name") == name and r.get("app_id") in app_ids
            and r.get("status") == "completed" and r.get("conclusion") == "success"
            for r in runs
        )
    ]
    return not missing, missing


_CRASH_WORKER = """
import json, os, sys
from pathlib import Path
from dbos import DBOS, DBOSConfig, SetWorkflowID
from sov_workflow import qa_runner

mode, db_path, log_path, wf_id = sys.argv[1:5]
events_file = Path(log_path)

def log(ev):
    with events_file.open("a", encoding="utf-8") as fh:
        fh.write(ev + "\\n")

class DiskAgile:
    def rpc(self, method, **kw):
        if method == "list_sprint_stories":
            return [{"id": "grad-s3", "title": "GRAD-03: Durable crash story", "body": "AC", "status": "ready"}]
        if method in ("lint_story", "transition_story", "pause_sprint"):
            if method == "transition_story":
                log(f"transition:{kw.get('new_status')}")
            return {"ok": True}
        return {"ok": True}

class StubGH:
    def list_check_runs(self, *_a, **_kw):
        return [{"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]
    def add_labels(self, *_a, **_kw):
        pass

def author_fn(_story, **_kw):
    if mode == "recover":
        raise AssertionError("author_step_must_replay_from_dbos_journal")
    log("author")
    return {"ok": True, "pr_number": 3, "commit_sha": "c" * 40, "review_id": "rev-3", "rounds": 1}

def review_fn(**_kw):
    if mode == "recover":
        raise AssertionError("review_step_must_replay_from_dbos_journal")
    log("review")
    return {"ok": True, "approved": True, "author_family": "openai"}

def ship_fn(**_kw):
    if mode == "crash":
        log("crash_before_ship")
        os._exit(99)
    log("ship")
    return {"ok": True, "delivered": True, "merge_sha": "c" * 40, "delivery_id": "del-3"}

def oracle_fn(**_kw):
    log("oracle")
    return {"ok": True, "passed": True}

def verify_checks(runs, *, required_checks):
    return True, []

ctx = qa_runner.QARuntimeContext(
    repo_slug="sovereignworks/grad", owner="sovereignworks", short="grad",
    mirror_dir=events_file.parent, push_url="https://example.invalid/grad.git",
    enrolled={"owner": "sovereignworks", "external_product_repos": ["grad"]},
    agent=object(), reviewer_agent=object(), agile=DiskAgile(), agile_reviewer=DiskAgile(),
    gh_builder=StubGH(), gh_reviewer=StubGH(), review_app_id=6105695, uat_url="http://127.0.0.1:9",
    ci_timeout_s=1.0, max_story_attempts=2, require_bwrap=False,
    author_fn=author_fn, review_fn=review_fn, ship_fn=ship_fn, oracle_fn=oracle_fn,
    verify_checks_fn=verify_checks, prior_delivery_fn=lambda *_a, **_kw: None, recover_pr_fn=lambda *_a, **_kw: None,
    program_code="GRAD",
)
qa_runner.set_qa_runtime(ctx)
DBOS.destroy(destroy_registry=False)
DBOS(config=DBOSConfig(name="qa-grad-durable", system_database_url=f"sqlite:///{db_path}"))
DBOS.launch()
try:
    if mode == "crash":
        with SetWorkflowID(wf_id):
            qa_runner.run_sprint_workflow("GRAD", "sp-durable", max_story_attempts=2, has_uat=True)
    else:
        res = DBOS.retrieve_workflow(wf_id).get_result()
        print(json.dumps(res))
finally:
    DBOS.destroy(destroy_registry=False)
"""


class TestQARunnerGraduation(unittest.TestCase):
    def test_graduation_ci_failure_repairs_ci_timeout_pauses_and_review_retries_counted(self) -> None:
        stories = [
            {"id": "grad-s1", "title": "GRAD-01: Clean first-pass", "body": "AC", "status": "ready"},
            {"id": "grad-s2", "title": "GRAD-02: Real CI failure repair", "body": "AC", "status": "ready"},
            {"id": "grad-s3", "title": "GRAD-03: Real CI timeout", "body": "AC", "status": "ready"},
        ]
        agile = _GraduationAgile(stories)
        gh = _GraduationGH()
        author_calls: list[tuple[str, str]] = []
        review_calls: list[int] = []
        shipped_prs: list[int] = []

        def _author_fn(story: dict[str, Any], *, pr_number: int | None = None, initial_feedback: str = "", **_kw: Any) -> dict[str, Any]:
            sid = str(story["id"])
            author_calls.append((sid, initial_feedback))
            attempt_n = sum(1 for s, _ in author_calls if s == sid)
            pr_num = pr_number or (1 if sid == "grad-s1" else (2 if sid == "grad-s2" else 3))
            sha = f"{pr_num}{attempt_n}" * 20
            if sid == "grad-s2" and attempt_n == 1:
                # Completed CI failure whose output mentions "timed out" MUST trigger a repair attempt (NOT ci_timeout).
                gh.ci_runs[sha] = [{
                    "id": 20, "name": "test", "app_id": 15368, "status": "completed",
                    "conclusion": "failure", "output_summary": "AssertionError: test_s2 timed out",
                }]
            elif sid == "grad-s3":
                # Still in-progress CI -> real ci_timeout (MUST pause without re-calling author).
                gh.ci_runs[sha] = [{"id": 30, "name": "test", "app_id": 15368, "status": "in_progress", "conclusion": None}]
            else:
                gh.ci_runs[sha] = [{"id": 10, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]
            return {"ok": True, "pr_number": pr_num, "commit_sha": sha, "review_id": f"rev-{sid}", "rounds": 1}

        def _review_fn(*, pr_number: int, **_kw: Any) -> dict[str, Any]:
            review_calls.append(pr_number)
            # First review on PR #2 suffers a retryable infra failure, second succeeds -> must count 2 model calls!
            if pr_number == 2 and review_calls.count(2) == 1:
                return {"ok": False, "approved": False, "retryable": True, "reason": "reviewer_infra_failure"}
            return {"ok": True, "approved": True, "author_family": "openai"}

        def _ship_fn(*, pr_number: int, story_id: str, **_kw: Any) -> dict[str, Any]:
            shipped_prs.append(pr_number)
            return {"ok": True, "delivered": True, "merge_sha": f"{pr_number}" * 40, "delivery_id": f"del-{story_id}"}

        with tempfile.TemporaryDirectory(prefix="sov-wf-grad-") as td:
            ctx = qa_runner.QARuntimeContext(
                repo_slug="sovereignworks/grad", owner="sovereignworks", short="grad",
                mirror_dir=Path(td), push_url="https://example.invalid/grad.git",
                enrolled={"owner": "sovereignworks", "external_product_repos": ["grad"]},
                agent=object(), reviewer_agent=object(), agile=agile, agile_reviewer=agile,
                gh_builder=gh, gh_reviewer=gh, review_app_id=6105695, uat_url="http://127.0.0.1:9",
                ci_timeout_s=0.05, max_story_attempts=2, require_bwrap=False,
                author_fn=_author_fn, review_fn=_review_fn, ship_fn=_ship_fn,
                oracle_fn=lambda **_kw: {"ok": True, "passed": True},
                verify_checks_fn=_verify_checks,
                prior_delivery_fn=lambda *_a, **_kw: None,
                recover_pr_fn=lambda *_a, **_kw: None,
                program_code="GRAD",
            )
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="qa-grad-ci", system_database_url=f"sqlite:///{Path(td) / 'grad.sqlite'}"))
            DBOS.launch()
            try:
                qa_runner.set_qa_runtime(ctx)
                with mock.patch.object(qa_runner.time, "sleep"):
                    res = qa_runner.run_sprint_workflow("GRAD", "sp-grad", max_story_attempts=2, has_uat=True)
            finally:
                DBOS.destroy(destroy_registry=False)

        self.assertFalse(res["ok"], res)
        self.assertEqual(res["reason"], "ci_timeout")
        self.assertEqual(res["story_id"], "grad-s3")
        # Story 2 failed CI with "timed out" in output -> retried with exact feedback and succeeded!
        s2_calls = [fb for sid, fb in author_calls if sid == "grad-s2"]
        self.assertEqual(len(s2_calls), 2, f"Expected 2 attempts on grad-s2, got {author_calls}")
        self.assertIn("test_s2 timed out", s2_calls[1])
        # Story 3 hit real CI timeout -> paused after 1 author call with zero needs-mark label!
        s3_calls = [fb for sid, fb in author_calls if sid == "grad-s3"]
        self.assertEqual(len(s3_calls), 1)
        self.assertEqual(gh.labels, [])
        self.assertEqual(shipped_prs, [1, 2])
        tel = res["sprint_telemetry"]
        self.assertEqual(tel["autonomous_completions"], 2)
        self.assertEqual(tel["auto_recovered_failures"], 1)
        self.assertEqual(tel["escalations_paused"], 1)
        # Review ran once on PR #1 + twice (1 retryable + 1 approve) on PR #2 = 3 actual calls!
        self.assertEqual(len(review_calls), 3)
        self.assertEqual(tel["model_calls"], {"author": 4, "review": 3, "oracle": 2})

    def test_graduation_durable_dbos_recovery_replays_from_sqlite_across_process_crash(self) -> None:
        repo_root = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "PYTHONPATH": repo_root}
        with tempfile.TemporaryDirectory(prefix="sov-wf-grad-crash-") as td:
            db_path = Path(td) / "durable.sqlite"
            log_path = Path(td) / "events.log"
            wf_id = f"wf-grad-durable-{os.getpid()}"

            p1 = subprocess.run(
                [sys.executable, "-c", _CRASH_WORKER, "crash", str(db_path), str(log_path), wf_id],
                env=env, capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(p1.returncode, 99, p1.stderr)
            self.assertEqual(log_path.read_text(encoding="utf-8").splitlines(), ["author", "review", "crash_before_ship"])

            # Fresh process recovers wf_id from durable.sqlite: author & review MUST replay (NOT re-execute!).
            p2 = subprocess.run(
                [sys.executable, "-c", _CRASH_WORKER, "recover", str(db_path), str(log_path), wf_id],
                env=env, capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            res = json.loads(p2.stdout.strip().splitlines()[-1])
            self.assertTrue(res["ok"], res)
            events = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(events.count("author"), 1)
            self.assertEqual(events.count("review"), 1)
            self.assertEqual(events.count("ship"), 1)
            self.assertEqual(events.count("oracle"), 1)
            self.assertIn("transition:verified", events)


if __name__ == "__main__":
    unittest.main()
