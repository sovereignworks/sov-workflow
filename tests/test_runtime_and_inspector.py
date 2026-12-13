"""Unit & real-DBOS tests for sov_workflow runtime, signals, council fan-out, QA runner, and inspector."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from dbos import DBOS

from sov_workflow.council import configure_council_handlers, run_council_deliberation
from sov_workflow.inspector import (
    WorkflowInspector,
    render_workflow_detail_html,
    render_workflows_index_html,
)
from sov_workflow.qa_runner import (
    QARuntimeContext,
    refresh_github_clients,
    run_sprint_workflow,
    set_qa_runtime,
)
from sov_workflow.runtime import (
    enqueue_partitioned,
    launch_service_dbos,
    make_queue,
    scrub_dsn,
    scrub_secrets_obj,
    send_signal,
    validate_schema_name,
    wait_signal,
)

TEST_SIGNAL_QUEUE_NAME = "test_signals"


@DBOS.step()
def _demo_step(label: str) -> dict[str, Any]:
    return {"done": label}


@DBOS.workflow()
def _approval_demo_workflow(item: str) -> dict[str, Any]:
    s1 = _demo_step(f"prep:{item}")
    decision = wait_signal("approval", timeout_seconds=10.0)
    return {"prep": s1, "decision": decision}


class _FakeAgile:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def rpc(self, op: str, **kwargs: Any) -> Any:
        self.calls.append((op, kwargs))
        if op == "list_sprint_stories":
            return [{"id": "story-111", "title": "CODEX-04a Scene cards", "status": "ready"}]
        if op == "lint_story":
            return {"ok": True}
        if op == "transition_story":
            return {"ok": True, "status": kwargs.get("new_status")}
        return {"ok": True}


class _FakeGH:
    def list_check_runs(self, _o: str, _s: str, _sha: str) -> list[dict[str, Any]]:
        return [{"name": "test", "app_id": 15368, "status": "completed", "conclusion": "success"}]

    def add_labels(self, *_a: Any, **_kw: Any) -> None:
        return None


class RuntimeHelpersTest(unittest.TestCase):
    def test_schema_validation_and_scrubbing(self) -> None:
        self.assertEqual(validate_schema_name("wf_control"), "wf_control")
        with self.assertRaises(ValueError):
            validate_schema_name("bad; DROP TABLE users")
        with self.assertRaises(ValueError):
            validate_schema_name("UPPER")

        scrubbed = scrub_dsn("postgresql://sov_wf_control:supersecret99@127.0.0.1:5432/sov_workflows")
        self.assertNotIn("supersecret99", scrubbed)
        self.assertIn("sov_wf_control:***@", scrubbed)

        obj = scrub_secrets_obj({"program": "CODEX", "api_key": "sk-123", "nested": {"password": "pw", "url": "postgresql://u:p@h/d"}})
        self.assertEqual(obj["program"], "CODEX")
        self.assertEqual(obj["api_key"], "<redacted>")
        self.assertEqual(obj["nested"]["password"], "<redacted>")
        self.assertNotIn(":p@", obj["nested"]["url"])

    def test_qa_runner_reloads_rotated_github_tokens(self) -> None:
        class _TokGH:
            def __init__(self, token: str) -> None:
                self.token = token

        with tempfile.TemporaryDirectory() as td:
            b_file = Path(td) / "gh_builder"
            r_file = Path(td) / "gh_reviewer"
            b_file.write_text("tok_b_v1\n", encoding="utf-8")
            r_file.write_text("tok_r_v1\n", encoding="utf-8")
            ctx = QARuntimeContext(
                repo_slug="sovereignworks/demo",
                owner="sovereignworks",
                short="demo",
                mirror_dir=Path(td),
                push_url="https://example.invalid/demo.git",
                enrolled={},
                agent=object(),
                reviewer_agent=object(),
                agile=object(),
                agile_reviewer=object(),
                gh_builder=_TokGH("tok_b_v1"),
                gh_reviewer=_TokGH("tok_r_v1"),
                review_app_id=6105695,
                builder_github_token_file=b_file,
                reviewer_github_token_file=r_file,
                token_loader=lambda p: Path(p).read_text(encoding="utf-8").strip(),
                gh_client_factory=_TokGH,
            )
            b_file.write_text("tok_b_v2\n", encoding="utf-8")
            r_file.write_text("tok_r_v2\n", encoding="utf-8")
            refresh_github_clients(ctx)
            self.assertEqual(ctx.gh_builder.token, "tok_b_v2")
            self.assertEqual(ctx.gh_reviewer.token, "tok_r_v2")


class DBOSRuntimeAndFlowsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_dbos.sqlite"
        self.dsn = f"sqlite:///{self.db_path}"
        self.runtime = launch_service_dbos("sov-workflow-test", dsn=self.dsn, schema="wf_test", app_version="test-v1")
        make_queue(TEST_SIGNAL_QUEUE_NAME, partition_concurrency=1)

    def tearDown(self) -> None:
        self.runtime.shutdown()
        self.tmp.cleanup()

    def test_signal_pause_resume_and_inspector_html(self) -> None:
        wf_id = f"approval_demo_{os.getpid()}"
        handle = enqueue_partitioned(
            TEST_SIGNAL_QUEUE_NAME,
            _approval_demo_workflow,
            "CODEX-Sprint-3",
            partition_key="CODEX",
            workflow_id=wf_id,
        )

        def _deliver() -> None:
            time.sleep(0.3)
            send_signal(wf_id, "approval", {"decision": "approve", "by": "mark"})

        t = threading.Thread(target=_deliver, daemon=True)
        t.start()
        result = handle.get_result()
        t.join(timeout=5.0)
        self.assertEqual(result["decision"]["decision"], "approve")

        inspector = WorkflowInspector(self.dsn, schemas=("wf_test", "wf_uninit"))
        try:
            snap = inspector.list_all_workflows(limit_per_schema=10)
            self.assertGreaterEqual(snap["counts"]["succeeded"], 1)
            index_html = render_workflows_index_html(snap, gallery_base_url="http://sov-factory:18786")
            self.assertIn(wf_id, index_html)
            self.assertIn("SovWorks Durable Workflows", index_html)

            detail = inspector.get_workflow_detail("wf_test", wf_id)
            assert detail is not None
            self.assertEqual(detail["status"], "SUCCESS")
            self.assertGreaterEqual(len(detail["steps"]), 1)
            detail_html = render_workflow_detail_html(detail, gallery_base_url="http://sov-factory:18786")
            self.assertIn("_demo_step", detail_html)
        finally:
            inspector.close()

    def test_council_fanout_workflow(self) -> None:
        configure_council_handlers(
            member_fn=lambda member, topic, prompt: {"member": member, "vote": f"yes:{topic}", "len": len(prompt)},
            synthesizer_fn=lambda topic, resps: {"topic": topic, "consensus": len(resps)},
        )
        res = run_council_deliberation("outline-format", "Pick best story outline", ["claude", "gemini", "codex"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["synthesis"]["consensus"], 3)
        self.assertEqual(len(res["responses"]), 3)

    def test_qa_runner_durable_sprint_workflow(self) -> None:
        agile = _FakeAgile()
        ctx = QARuntimeContext(
            repo_slug="sovereignworks/the-infinite-codex",
            owner="sovereignworks",
            short="the-infinite-codex",
            mirror_dir=Path(self.tmp.name),
            push_url="https://example.invalid/repo.git",
            enrolled={},
            agent=object(),
            reviewer_agent=object(),
            agile=agile,
            agile_reviewer=agile,
            gh_builder=_FakeGH(),
            gh_reviewer=_FakeGH(),
            review_app_id=6105695,
            uat_url="http://sov-apps:8091",
            author_fn=lambda *_a, **_kw: {"ok": True, "pr_number": 42, "commit_sha": "abc1234", "review_id": "rev-1"},
            review_fn=lambda *_a, **_kw: {"approved": True, "author_family": "anthropic"},
            ship_fn=lambda *_a, **_kw: {"delivered": True, "merge_sha": "def5678", "delivery_id": "del-1"},
            oracle_fn=lambda *_a, **_kw: {"ok": True, "passed": True, "defects": []},
            verify_checks_fn=lambda _runs, **_kw: (True, []),
            program_code="CODEX",
        )
        set_qa_runtime(ctx)
        res = run_sprint_workflow("CODEX", "sprint-demo-1", 2, True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["completed_count"], 1)
        self.assertIn(("transition_story", {"story_id": "story-111", "new_status": "verified"}), agile.calls)


if __name__ == "__main__":
    unittest.main()
