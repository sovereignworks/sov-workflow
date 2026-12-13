"""P0 Multi-Product DBOS Isolation & Concurrent Crash/Restart Recovery Tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sov_workflow import qa_runner


_CONCURRENT_WORKER = """
import json, os, sys, time
from pathlib import Path
from dbos import DBOS, DBOSConfig, SetWorkflowID
from sov_workflow import qa_runner

mode, program, repo_slug, db_url, log_path, wf_id = sys.argv[1:7]
events = Path(log_path)
prefix = program.lower()
stories = [
    {"id": f"{prefix}-s1", "title": f"{program}-01: First", "body": "AC", "status": "ready"},
    {"id": f"{prefix}-s2", "title": f"{program}-02: Second", "body": "AC", "status": "ready"},
    {"id": f"{prefix}-s3", "title": f"{program}-03: Third", "body": "AC", "status": "ready"},
]

def record(kind, sid, repo):
    with events.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"program": program, "kind": kind, "story_id": sid, "repo": repo, "mode": mode}) + "\\n")

class ProductAgile:
    def rpc(self, method, **kw):
        if method == "list_sprint_stories":
            return [dict(s) for s in stories]
        if method == "lint_story":
            return {"ok": True}
        if method == "transition_story":
            record("transition:" + str(kw.get("new_status")), str(kw.get("story_id")), repo_slug)
            return {"ok": True}
        return {"ok": True}

class StubGH:
    def list_check_runs(self, *_a, **_kw):
        return [{"id": 1, "name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]
    def add_labels(self, *_a, **_kw):
        pass

def author_fn(story, **kw):
    sid = str(story["id"])
    actual_repo = str(kw["repo_slug"])
    if mode == "recover" and sid in (f"{prefix}-s1", f"{prefix}-s2"):
        raise AssertionError(f"completed_author_step_reexecuted:{sid}")
    record("author", sid, actual_repo)
    time.sleep(0.05)
    return {"ok": True, "pr_number": int(sid[-1]), "commit_sha": sid[-1] * 40, "review_id": f"rev-{sid}", "rounds": 1}

def review_fn(**kw):
    pr_num = int(kw["pr_number"])
    sid = f"{prefix}-s{pr_num}"
    if mode == "recover" and sid in (f"{prefix}-s1", f"{prefix}-s2"):
        raise AssertionError(f"completed_review_step_reexecuted:{sid}")
    record("review", sid, str(kw["repo_slug"]))
    return {"ok": True, "approved": True, "author_family": "openai"}

def ship_fn(**kw):
    pr_num = int(kw["pr_number"])
    sid = str(kw["story_id"])
    if mode == "crash_s2" and sid == f"{prefix}-s2":
        record("crash_before_ship", sid, str(kw["repo_slug"]))
        os._exit(99)
    record("ship", sid, str(kw["repo_slug"]))
    time.sleep(0.04)
    return {"ok": True, "delivered": True, "merge_sha": str(pr_num) * 40, "delivery_id": f"del-{sid}"}

def oracle_fn(**kw):
    record("oracle", str(kw["story_id"]), str(kw["repo_slug"]))
    return {"ok": True, "passed": True}

owner, short = repo_slug.split("/", 1)
db_schema, svc_name, queue_name, app_ver = qa_runner.program_dbos_identity(program)
ctx = qa_runner.QARuntimeContext(
    repo_slug=repo_slug, owner=owner, short=short, mirror_dir=events.parent,
    push_url=f"https://example.invalid/{repo_slug}.git",
    enrolled={"owner": owner, "external_product_repos": [short]},
    agent=object(), reviewer_agent=object(), agile=ProductAgile(), agile_reviewer=ProductAgile(),
    gh_builder=StubGH(), gh_reviewer=StubGH(), review_app_id=6105695, uat_url="http://127.0.0.1:9",
    ci_timeout_s=1.0, max_story_attempts=2, require_bwrap=False,
    author_fn=author_fn, review_fn=review_fn, ship_fn=ship_fn, oracle_fn=oracle_fn,
    verify_checks_fn=lambda *_a, **_kw: (True, []),
    prior_delivery_fn=lambda *_a, **_kw: None, recover_pr_fn=lambda *_a, **_kw: None,
    program_code=program,
)
qa_runner.set_qa_runtime(ctx)
DBOS.destroy(destroy_registry=False)
cfg = DBOSConfig(name=svc_name, application_version=app_ver, system_database_url=db_url)
if db_url.startswith("postgres"):
    cfg["dbos_system_schema"] = db_schema
DBOS(config=cfg)
DBOS.launch()
qa_runner.make_queue(queue_name, partition_concurrency=1)
try:
    if mode == "recover":
        res = DBOS.retrieve_workflow(wf_id).get_result()
    else:
        handle = qa_runner.enqueue_partitioned(
            queue_name, qa_runner.run_sprint_workflow, program, f"sp-{prefix}", 2, True,
            partition_key=program, workflow_id=wf_id,
        )
        res = handle.get_result()
    print(json.dumps({"schema": db_schema, "service": svc_name, "queue": queue_name, "res": res}))
finally:
    DBOS.destroy(destroy_registry=False)
"""


class TestMultiProductIsolation(unittest.TestCase):
    def test_program_dbos_identity_derives_isolated_namespaces(self) -> None:
        c_schema, c_svc, c_q, c_ver = qa_runner.program_dbos_identity("CODEX", "wf_qa")
        f_schema, f_svc, f_q, f_ver = qa_runner.program_dbos_identity("FILM", "wf_qa")
        self.assertEqual((c_schema, c_svc, c_q, c_ver), ("wf_qa_codex", "sov-qa-loop-codex", "qa_sprints_codex", "sov-qa-codex-v1"))
        self.assertEqual((f_schema, f_svc, f_q, f_ver), ("wf_qa_film", "sov-qa-loop-film", "qa_sprints_film", "sov-qa-film-v1"))
        self.assertNotEqual(c_schema, f_schema)
        self.assertNotEqual(c_svc, f_svc)
        self.assertNotEqual(c_q, f_q)
        self.assertNotEqual(c_ver, f_ver)
        self.assertEqual(qa_runner.program_dbos_identity("FILM", "wf_qa_custom")[0], "wf_qa_custom")
        # Non-canonical characters (e.g. hyphenated A-B) are rejected fail-closed so slug mapping is strictly injective!
        for bad_prog in ("   ", "A-B", "123", "a/b"):
            with self.assertRaises(ValueError):
                qa_runner.program_dbos_identity(bad_prog)

    def test_runtime_guard_fails_closed_on_program_mismatch_without_touching_repo(self) -> None:
        touched: list[str] = []

        class GuardAgile:
            def rpc(self, method: str, **_kw: Any) -> Any:
                touched.append(f"agile:{method}")
                return []

        ctx = qa_runner.QARuntimeContext(
            repo_slug="sovereignworks/the-infinite-codex", owner="sovereignworks", short="the-infinite-codex",
            mirror_dir=Path("/tmp"), push_url="https://example.invalid/codex.git",
            enrolled={"owner": "sovereignworks", "external_product_repos": ["the-infinite-codex"]},
            agent=object(), reviewer_agent=object(), agile=GuardAgile(), agile_reviewer=GuardAgile(),
            gh_builder=object(), gh_reviewer=object(), review_app_id=6105695,
            author_fn=lambda *_a, **_kw: touched.append("author"),
            program_code="CODEX",
        )
        qa_runner.set_qa_runtime(ctx)
        with self.assertRaisesRegex(PermissionError, "qa_runtime_program_mismatch:CODEX!=FILM"):
            qa_runner._require_ctx("FILM")
        # Unbound context (empty program_code) MUST also fail closed!
        qa_runner.set_qa_runtime(qa_runner.QARuntimeContext(
            repo_slug="sovereignworks/the-infinite-codex", owner="sovereignworks", short="the-infinite-codex",
            mirror_dir=Path("/tmp"), push_url="https://example.invalid/codex.git",
            enrolled={"owner": "sovereignworks", "external_product_repos": ["the-infinite-codex"]},
            agent=object(), reviewer_agent=object(), agile=GuardAgile(), agile_reviewer=GuardAgile(),
            gh_builder=object(), gh_reviewer=object(), review_app_id=6105695,
        ))
        with self.assertRaisesRegex(PermissionError, "qa_runtime_program_mismatch:<unbound>!=FILM"):
            qa_runner._require_ctx("FILM")
        self.assertEqual(touched, [])

    def _run_concurrent_crash_pair(self, codex_url: str, film_url: str) -> None:
        repo_root = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "PYTHONPATH": repo_root}
        with tempfile.TemporaryDirectory(prefix="sov-multi-prod-") as td:
            root = Path(td)
            codex_log, film_log = root / "codex.jsonl", root / "film.jsonl"
            wf_codex, wf_film = f"wf-codex-{os.getpid()}-{id(self)}", f"wf-film-{os.getpid()}-{id(self)}"

            # Start Product A (CODEX, crashes mid-Story 2) and Product B (FILM, runs uninterrupted) CONCURRENTLY!
            p_codex_1 = subprocess.Popen(
                [sys.executable, "-c", _CONCURRENT_WORKER, "crash_s2", "CODEX", "sovereignworks/the-infinite-codex", codex_url, str(codex_log), wf_codex],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p_film = subprocess.Popen(
                [sys.executable, "-c", _CONCURRENT_WORKER, "normal", "FILM", "sovereignworks/filmstudio", film_url, str(film_log), wf_film],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p_codex_2: subprocess.Popen[str] | None = None
            try:
                c1_out, c1_err = p_codex_1.communicate(timeout=35)
                self.assertEqual(p_codex_1.returncode, 99, f"Expected hard crash on CODEX s2: {c1_out}\n{c1_err}")
                p_codex_2 = subprocess.Popen(
                    [sys.executable, "-c", _CONCURRENT_WORKER, "recover", "CODEX", "sovereignworks/the-infinite-codex", codex_url, str(codex_log), wf_codex],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                f_out, f_err = p_film.communicate(timeout=35)
                c2_out, c2_err = p_codex_2.communicate(timeout=35)
            finally:
                for proc in (p_codex_1, p_film, p_codex_2):
                    if proc is not None:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)
                        for s in (proc.stdout, proc.stderr):
                            if s is not None:
                                s.close()
            self.assertEqual(p_film.returncode, 0, f"FILM worker failed: {f_err}")
            self.assertEqual(p_codex_2.returncode, 0, f"CODEX recovery worker failed: {c2_err}")

            film_res = json.loads(f_out.strip().splitlines()[-1])["res"]
            codex_res = json.loads(c2_out.strip().splitlines()[-1])["res"]
            self.assertTrue(film_res["ok"] and film_res["completed_count"] == 3, film_res)
            self.assertTrue(codex_res["ok"] and codex_res["completed_count"] == 3, codex_res)

            codex_events = [json.loads(line) for line in codex_log.read_text(encoding="utf-8").splitlines()]
            film_events = [json.loads(line) for line in film_log.read_text(encoding="utf-8").splitlines()]

            # Verify 6/6 stories executed strictly against their own repo with zero cross-product bleed!
            self.assertEqual({e["repo"] for e in codex_events}, {"sovereignworks/the-infinite-codex"})
            self.assertEqual({e["repo"] for e in film_events}, {"sovereignworks/filmstudio"})
            self.assertEqual([e["story_id"] for e in codex_events if e["kind"] == "author"], ["codex-s1", "codex-s2", "codex-s3"])
            self.assertEqual([e["story_id"] for e in film_events if e["kind"] == "author"], ["film-s1", "film-s2", "film-s3"])
            self.assertEqual([e["story_id"] for e in codex_events if e["kind"] == "transition:verified"], ["codex-s1", "codex-s2", "codex-s3"])
            self.assertEqual([e["story_id"] for e in film_events if e["kind"] == "transition:verified"], ["film-s1", "film-s2", "film-s3"])
            self.assertEqual(sum(1 for e in codex_events if e["kind"] == "crash_before_ship" and e["story_id"] == "codex-s2"), 1)
            return {e["repo"] for e in codex_events}, {e["repo"] for e in film_events}

    def test_concurrent_two_products_crash_and_restart_preserve_repo_and_program_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sov-multi-sqlite-") as td:
            root = Path(td)
            codex_repos, film_repos = self._run_concurrent_crash_pair(
                f"sqlite:///{root / 'wf_qa_codex.sqlite'}", f"sqlite:///{root / 'wf_qa_film.sqlite'}",
            )
            self.assertEqual(codex_repos, {"sovereignworks/the-infinite-codex"})
            self.assertEqual(film_repos, {"sovereignworks/filmstudio"})

    @unittest.skipUnless(os.environ.get("SOV_WORKFLOW_TEST_DSN"), "SOV_WORKFLOW_TEST_DSN not set")
    def test_concurrent_two_products_same_pg17_db_isolated_schemas_with_crash_restart(self) -> None:
        from sov_workflow.inspector import WorkflowInspector

        dsn = os.environ["SOV_WORKFLOW_TEST_DSN"]
        codex_repos, film_repos = self._run_concurrent_crash_pair(dsn, dsn)
        self.assertEqual(codex_repos, {"sovereignworks/the-infinite-codex"})
        self.assertEqual(film_repos, {"sovereignworks/filmstudio"})
        # Default Gallery WorkflowInspector must automatically discover both per-product wf_qa_* schemas
        # even if an unrelated invalidly-named schema like "wf_qa_Archive" exists in PostgreSQL!
        import psycopg

        with psycopg.connect(dsn) as conn:
            conn.execute('CREATE SCHEMA IF NOT EXISTS "wf_qa_Archive"')
            conn.commit()
        insp = WorkflowInspector(dsn)
        listing = insp.list_all_workflows()
        discovered = {s["schema"] for s in listing["schemas"] if s.get("initialized")}
        self.assertTrue({"wf_qa_codex", "wf_qa_film"} <= discovered, listing["schemas"])
        wf_schemas = {w["schema"] for w in listing["workflows"]}
        self.assertTrue({"wf_qa_codex", "wf_qa_film"} <= wf_schemas, listing["workflows"])


if __name__ == "__main__":
    unittest.main()
