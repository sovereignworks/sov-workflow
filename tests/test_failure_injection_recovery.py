"""Sprint 2 Failure-Injection Crash-Recovery Proof for DBOS durable qa_runner."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner

_SIGKILL_WORKER = r"""
import json, os, sys, time
from pathlib import Path
from dbos import DBOS, DBOSConfig, SetWorkflowID
from sov_workflow import qa_runner

mode, db_path, log_dir, wf_id = sys.argv[1], sys.argv[2], Path(sys.argv[3]), sys.argv[4]
sid = "st-sigkill99"

def _log(name: str) -> None:
    with (log_dir / f"{name}.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\n")

class StubAgile:
    def rpc(self, op, **kw):
        if op == "list_sprint_stories":
            return [{"id": sid, "title": "[S09] SIGKILL mid-ship", "status": "ready"}]
        if op == "lint_story":
            return {"ok": True}
        if op == "transition_story":
            _log(f"transition_{kw.get('new_status')}")
        return {"ok": True}

class StubGh:
    def add_labels(self, *_a, **_kw):
        pass

    def list_check_runs(self, *_a, **_kw):
        return [{"name": "test", "status": "completed", "conclusion": "success"}]

def fake_author(*_a, **_kw):
    _log("author")
    return {"ok": True, "pr_number": 99, "commit_sha": "c" * 40, "review_id": "rev-99", "author_family": "openai"}

def fake_review(*_a, **_kw):
    _log("review")
    return {"ok": True, "approved": True, "author_family": "openai", "reviewer_families": ["anthropic"]}

def fake_ship(*_a, **_kw):
    if (log_dir / "pause_before_ship").exists():
        (log_dir / "ready_to_kill").write_text("1", encoding="utf-8")
        time.sleep(30.0)
    _log("ship")
    return {"ok": True, "delivered": True, "merge_sha": "d" * 40, "delivery_id": "del-99"}

def fake_oracle(*_a, **_kw):
    _log("oracle")
    return {"ok": True, "passed": True}

qa_runner.set_qa_runtime(qa_runner.QARuntimeContext(
    repo_slug="sov-canary", owner="sovereignworks", short="sov-canary",
    mirror_dir=log_dir, push_url="https://example.invalid/r.git",
    enrolled={"owner": "sovereignworks", "external_product_repos": ["sov-canary"]},
    agent=object(), reviewer_agent=object(), agile=StubAgile(), agile_reviewer=StubAgile(),
    gh_builder=StubGh(), gh_reviewer=StubGh(), review_app_id=6105695,
    author_fn=fake_author, review_fn=fake_review, ship_fn=fake_ship,
    verify_checks_fn=lambda *_a, **_kw: (True, "ok"), oracle_fn=fake_oracle,
    prior_delivery_fn=lambda *_a, **_kw: None, recover_pr_fn=lambda *_a, **_kw: None,
    program_code="CANARY",
))
DBOS.destroy(destroy_registry=False)
DBOS(config=DBOSConfig(name="fi-sigkill-qa", system_database_url=f"sqlite:///{db_path}", application_version="fi-v1"))
DBOS.launch()
try:
    if mode == "start":
        with SetWorkflowID(wf_id):
            res = qa_runner.run_sprint_workflow("CANARY", "sp-sigkill", max_story_attempts=2, has_uat=True)
        print(json.dumps(res))
    else:
        res = DBOS.retrieve_workflow(wf_id).get_result()
        print(json.dumps(res))
finally:
    DBOS.destroy(destroy_registry=False)
"""


class _StubGh:
    def __init__(self) -> None:
        self.labeled: list[tuple[int, list[str]]] = []

    def add_labels(self, _o: str, _s: str, pr_number: int, labels: list[str]) -> None:
        self.labeled.append((pr_number, list(labels)))

    def list_check_runs(self, *_a: object, **_kw: object) -> list[dict]:
        return [{"name": "test", "status": "completed", "conclusion": "success"}]


def _make_ctx(td: str, agile: object, gh: object | None = None, **overrides: object) -> qa_runner.QARuntimeContext:
    stub_gh = gh or _StubGh()
    defaults: dict = {
        "repo_slug": "sov-canary",
        "owner": "sovereignworks",
        "short": "sov-canary",
        "mirror_dir": Path(td),
        "push_url": "https://example.invalid/r.git",
        "enrolled": {"owner": "sovereignworks", "external_product_repos": ["sov-canary"]},
        "agent": object(),
        "reviewer_agent": object(),
        "agile": agile,
        "agile_reviewer": agile,
        "gh_builder": stub_gh,
        "gh_reviewer": stub_gh,
        "review_app_id": 6105695,
        "author_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected_author")),
        "review_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected_review")),
        "ship_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected_ship")),
        "verify_checks_fn": lambda *_a, **_kw: (True, "ok"),
        "oracle_fn": lambda **_kw: {"ok": True, "passed": True},
        "prior_delivery_fn": lambda *_a, **_kw: None,
        "recover_pr_fn": lambda *_a, **_kw: None,
        "program_code": "CANARY",
    }
    defaults.update(overrides)
    return qa_runner.QARuntimeContext(**defaults)


class Sprint2DBOSFailureInjectionTests(unittest.TestCase):
    def test_post_deploy_prior_delivery_skips_author_review_ship_and_verifies_once(self) -> None:
        sid = "st-postdeploy01"
        transitions: list[str] = []
        oracle_calls = 0

        class StubAgile:
            def rpc(self, op, **kw):
                if op == "list_sprint_stories":
                    return [{"id": sid, "title": "[S01] Post-deploy recovery", "status": "in_review"}]
                if op == "lint_story":
                    return {"ok": True}
                if op == "transition_story":
                    transitions.append(str(kw.get("new_status")))
                return {"ok": True}

        def fake_oracle(**_kw):
            nonlocal oracle_calls
            oracle_calls += 1
            return {"ok": True, "passed": True}

        with tempfile.TemporaryDirectory() as td:
            qa_runner.set_qa_runtime(
                _make_ctx(
                    td,
                    StubAgile(),
                    prior_delivery_fn=lambda *_a, **_kw: {
                        "delivery_id": "del-existing",
                        "merge_sha": "a" * 40,
                        "author_family": "openai",
                    },
                    oracle_fn=fake_oracle,
                )
            )
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="fi-postdeploy", system_database_url=f"sqlite:///{Path(td) / 'd.sqlite'}"))
            DBOS.launch()
            try:
                res = qa_runner.run_sprint_workflow("CANARY", "sp-fi1", max_story_attempts=2, has_uat=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(oracle_calls, 1)
                self.assertEqual(transitions, ["verified"])
            finally:
                DBOS.destroy(destroy_registry=False)

    def test_mid_review_429_pauses_then_resume_recovers_pr_and_ambiguous_ship_pauses(self) -> None:
        sid = "st-review42902"
        state = {"status": "ready", "merged": False}
        counts = {"author": 0, "review": 0, "ship": 0, "oracle": 0}
        transitions: list[str] = []
        pauses: list[str] = []

        class StubAgile:
            def rpc(self, op, **kw):
                if op == "list_sprint_stories":
                    return [{"id": sid, "title": "[S02] Review failover", "status": state["status"]}]
                if op == "lint_story":
                    return {"ok": True}
                if op == "transition_story":
                    transitions.append(str(kw.get("new_status")))
                if op == "pause_sprint":
                    pauses.append(str(kw.get("reason") or ""))
                return {"ok": True}

        def fake_author(*_a, **_kw):
            counts["author"] += 1
            state["status"] = "in_review"
            return {"ok": True, "pr_number": 91, "commit_sha": "a" * 40, "review_id": "rev-91", "author_family": "openai"}

        def fake_recover(_gh, _ag, _o, _s, _sid):
            return {
                "ok": True,
                "pr_number": 91,
                "commit_sha": "a" * 40,
                "review_id": "rev-91",
                "merged": state["merged"],
                "author_family": "openai",
            }

        def fake_review(*_a, **_kw):
            counts["review"] += 1
            if counts["review"] <= 2:
                return {"ok": False, "approved": False, "retryable": True, "reason": "reviewer_infra_failure"}
            return {"ok": True, "approved": True, "author_family": "openai", "reviewer_families": ["anthropic"]}

        def fake_ship(*_a, **_kw):
            counts["ship"] += 1
            if counts["ship"] == 1:
                return {"ok": False, "delivered": False, "reason": "deploy_timeout_ambiguous"}
            return {"ok": True, "delivered": True, "merge_sha": "b" * 40, "delivery_id": "del-91"}

        def fake_oracle(*_a, **_kw):
            counts["oracle"] += 1
            return {"ok": True, "passed": True}

        with tempfile.TemporaryDirectory() as td:
            gh = _StubGh()
            qa_runner.set_qa_runtime(
                _make_ctx(
                    td,
                    StubAgile(),
                    gh=gh,
                    author_fn=fake_author,
                    review_fn=fake_review,
                    ship_fn=fake_ship,
                    oracle_fn=fake_oracle,
                    recover_pr_fn=fake_recover,
                )
            )
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="fi-review-ambig", system_database_url=f"sqlite:///{Path(td) / 'd2.sqlite'}"))
            DBOS.launch()
            try:
                # 1. Mid-review 429/outage: retries once inside step_review_pr, then pauses without re-authoring or marking verified
                r1 = qa_runner.run_sprint_workflow("CANARY", "sp-fi2", max_story_attempts=2, has_uat=True)
                self.assertFalse(r1["ok"], r1)
                self.assertEqual(r1["reason"], "reviewer_infra_failure")
                self.assertEqual(counts["author"], 1)
                self.assertEqual(counts["review"], 2)
                self.assertNotIn("verified", transitions)

                # 2. Resume after outage: recovers PR #91 (zero re-author!), review approves, ambiguous ship pauses!
                r2 = qa_runner.run_sprint_workflow("CANARY", "sp-fi2", max_story_attempts=2, has_uat=True)
                self.assertFalse(r2["ok"], r2)
                self.assertEqual(r2["reason"], "deploy_timeout_ambiguous")
                self.assertEqual(counts["author"], 1)
                self.assertEqual(counts["review"], 3)
                self.assertEqual(counts["ship"], 1)
                self.assertNotIn("verified", transitions)

                # 3. Resume after PR #91 merged on GitHub: skips author & review, reconciles ship -> Oracle -> verified!
                state["merged"] = True
                r3 = qa_runner.run_sprint_workflow("CANARY", "sp-fi2", max_story_attempts=2, has_uat=True)
                self.assertTrue(r3["ok"], r3)
                self.assertEqual(counts, {"author": 1, "review": 3, "ship": 2, "oracle": 1})
                self.assertEqual(transitions, ["verified"])
                self.assertEqual(len(pauses), 2)
            finally:
                DBOS.destroy(destroy_registry=False)


    def test_sigkill_mid_workflow_recovers_same_workflow_id_without_duplicating_steps(self) -> None:
        wf_id = f"wf-sigkill-{os.getpid()}-{int(time.time())}"
        repo_root = str(Path(__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as td:
            mdir = Path(td)
            db_path = mdir / "dbos_crash.sqlite"
            (mdir / "pause_before_ship").write_text("1", encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": repo_root}
            proc1 = subprocess.Popen(
                [sys.executable, "-c", _SIGKILL_WORKER, "start", str(db_path), str(mdir), wf_id],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline and not (mdir / "ready_to_kill").exists():
                    if proc1.poll() is not None:
                        _, err = proc1.communicate(timeout=5)
                        self.fail(f"worker1 exited early ({proc1.returncode}): {err}")
                    time.sleep(0.1)
                self.assertTrue((mdir / "ready_to_kill").exists(), "worker1 did not reach pre-ship crash boundary")
                os.kill(proc1.pid, signal.SIGKILL)
                proc1.wait(timeout=10)
            finally:
                if proc1.poll() is None:
                    proc1.kill()
                    proc1.wait(timeout=5)
                for stream in (proc1.stdout, proc1.stderr):
                    if stream is not None:
                        stream.close()

            (mdir / "pause_before_ship").unlink(missing_ok=True)
            proc2 = subprocess.run(
                [sys.executable, "-c", _SIGKILL_WORKER, "recover", str(db_path), str(mdir), wf_id],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, f"worker2 failed: {proc2.stderr}")
            res = json.loads([ln for ln in proc2.stdout.splitlines() if ln.strip()][-1])
            self.assertTrue(res["ok"], res)
            for name in ("author", "review", "ship", "oracle", "transition_verified"):
                runs = (mdir / f"{name}.log").read_text(encoding="utf-8").strip().splitlines()
                self.assertEqual(len(runs), 1, f"{name} must execute exactly once across SIGKILL recovery; got {runs}")


if __name__ == "__main__":
    unittest.main()
