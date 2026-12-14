"""Synthetic local-only tests proving headless read-only callable SOV-AGENT specialist roles."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dbos import DBOS

from sov_workflow.runtime import launch_service_dbos
from sov_workflow.specialist_roles import (
    build_specialist_request,
    configure_specialist_caller,
    invoke_specialist_role,
)

try:
    from sov_agent_lite.router import LaneSpec, RouterStore
except ImportError:
    LaneSpec = None  # type: ignore[assignment]
    RouterStore = None  # type: ignore[assignment]


class CallableSpecialistRolesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "specialist_dbos.sqlite"
        self.dsn = f"sqlite:///{self.db_path}"
        self.runtime = launch_service_dbos("sov-specialist-poc", dsn=self.dsn, schema="wf_specialist", app_version="poc-v1")

    def tearDown(self) -> None:
        configure_specialist_caller(None)
        self.runtime.shutdown()
        self.tmp.cleanup()

    def test_headless_read_only_role_returns_evidence_and_handles_duplicate_and_conflict(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_broker(req: dict[str, Any]) -> dict[str, Any]:
            calls.append(req)
            self.assertFalse(req["writable_workspace"])
            self.assertEqual(req["select"], {"alias": "review_standard"})
            return {
                "state": "done",
                "call_id": "call_headless_001",
                "lane_key": "codex/openai-sub/gpt-6.3-astra",
                "family": "openai",
                "session_id": "sess_readonly_001",
                "answer": "Verified gate rule in ast_metrics.py.",
                "evidence": [{"file": "sov_qa/ast_metrics.py", "line": 171, "claim": "fail-closed repo match"}],
                "attestation": {"id": "call_headless_001", "caller": req["caller"], "state": "done"},
            }

        configure_specialist_caller(fake_broker)

        # 1. Headless read-only call succeeds without any open interactive session
        r1 = invoke_specialist_role(
            caller="sovworks_architect",
            role_id="code_auditor",
            request_id="req-001",
            task="Audit _same_pr_repo fail-closed behavior",
            workspace_repos=("sovereignworks/sov-qa",),
            requested_tools=("read_file", "grep_search"),
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["duplicate"])
        self.assertFalse(r1["writable_workspace"])
        self.assertEqual(r1["call_id"], "call_headless_001")
        self.assertEqual(r1["evidence"][0]["file"], "sov_qa/ast_metrics.py")
        self.assertEqual(r1["attestation"]["id"], "call_headless_001")
        self.assertEqual(len(calls), 1)

        # 2. Exact duplicate request returns persisted DBOS result with ZERO second broker call
        r2 = invoke_specialist_role(
            caller="sovworks_architect",
            role_id="code_auditor",
            request_id="req-001",
            task="Audit _same_pr_repo fail-closed behavior",
            workspace_repos=("sovereignworks/sov-qa",),
            requested_tools=("read_file", "grep_search"),
        )
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["call_id"], "call_headless_001")
        self.assertEqual(len(calls), 1)

        # 3. Same request_id with changed payload fails closed with idempotency_conflict
        with self.assertRaisesRegex(RuntimeError, "idempotency_conflict"):
            invoke_specialist_role(
                caller="sovworks_architect",
                role_id="code_auditor",
                request_id="req-001",
                task="DIFFERENT TASK PAYLOAD",
                workspace_repos=("sovereignworks/sov-qa",),
                requested_tools=("read_file", "grep_search"),
            )
        self.assertEqual(len(calls), 1)

    def test_disallowed_role_disallowed_tool_and_shell_injection_denied_before_broker(self) -> None:
        calls: list[dict[str, Any]] = []
        configure_specialist_caller(lambda req: (calls.append(req) or {"state": "done"}))

        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_role"):
            invoke_specialist_role(caller="neon", role_id="root_shell_admin", request_id="r-bad-1", task="check")
        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_tool:bash"):
            invoke_specialist_role(caller="neon", role_id="code_auditor", request_id="r-bad-2", task="check", requested_tools=("read_file", "bash"))
        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_tool:write_file"):
            invoke_specialist_role(caller="neon", role_id="code_auditor", request_id="r-bad-3", task="check", requested_tools=("write_file",))
        with self.assertRaisesRegex(ValueError, "invalid_workspace_repo"):
            build_specialist_request(caller="neon", role_id="code_auditor", request_id="r-bad-4", task="check", workspace_repos=("sov-qa; rm -rf /",))
        with self.assertRaisesRegex(ValueError, "specialist_timeout_exceeds_role_limit"):
            build_specialist_request(caller="neon", role_id="code_auditor", request_id="r-bad-5", task="check", timeout_s=9999.0)
        self.assertEqual(calls, [])

    def test_restart_persistence_and_mid_flight_in_doubt_recovery(self) -> None:
        broker_invocations = 0

        def broker_after_start(req: dict[str, Any]) -> dict[str, Any]:
            nonlocal broker_invocations
            broker_invocations += 1
            return {
                "state": "done",
                "call_id": f"call_persisted_{broker_invocations}",
                "lane_key": "claude/anthropic-sub/claude-opus-5-5",
                "family": "anthropic",
                "answer": "Persisted across DBOS restart.",
                "evidence": [{"file": "sov_workflow/council.py", "line": 65, "claim": "DBOS durable workflow"}],
                "attestation": {"id": f"call_persisted_{broker_invocations}", "state": "done"},
            }

        configure_specialist_caller(broker_after_start)
        first = invoke_specialist_role(
            caller="sovworks_architect",
            role_id="architecture_reviewer",
            request_id="req-restart-1",
            task="Verify restart durability",
        )
        self.assertTrue(first["ok"])
        self.assertEqual(broker_invocations, 1)

        # Real DBOS process restart against the exact same SQLite database
        self.runtime.shutdown()
        self.runtime = launch_service_dbos("sov-specialist-poc", dsn=self.dsn, schema="wf_specialist", app_version="poc-v1")
        configure_specialist_caller(broker_after_start)

        replayed = invoke_specialist_role(
            caller="sovworks_architect",
            role_id="architecture_reviewer",
            request_id="req-restart-1",
            task="Verify restart durability",
        )
        self.assertTrue(replayed["ok"])
        self.assertTrue(replayed["duplicate"])
        self.assertEqual(replayed["call_id"], "call_persisted_1")
        self.assertEqual(broker_invocations, 1)

        # Mid-flight broker crash -> broker marks run in_doubt -> surfaced cleanly (not fabricated ok=True)
        configure_specialist_caller(lambda req: {"state": "in_doubt", "call_id": "call_orphan_1", "error": "startup_orphan_reaped"})
        orphaned = invoke_specialist_role(
            caller="sovworks_architect",
            role_id="architecture_reviewer",
            request_id="req-orphan-1",
            task="Simulate broker restart mid-call",
        )
        self.assertFalse(orphaned["ok"])
        self.assertEqual(orphaned["state"], "in_doubt")
        self.assertEqual(orphaned["error"], "startup_orphan_reaped")
        status = DBOS.get_workflow_status(orphaned["workflow_id"])
        self.assertIsNotNone(status)
        self.assertEqual(status.status, "SUCCESS")

    def test_end_to_end_with_real_local_sov_agent_router_store_and_restart_orphan_reap(self) -> None:
        if RouterStore is None or LaneSpec is None:
            self.skipTest("sov_agent_lite not on PYTHONPATH")
        agent_db = Path(self.tmp.name) / "sov_agent_poc.sqlite"
        exec_count = 0

        def synthetic_executor(lane: Any, prompt: str, timeout_s: float, on_spawn: Any, **kw: Any) -> dict[str, Any]:
            nonlocal exec_count
            exec_count += 1
            self.assertFalse(kw.get("writable_workspace", False))
            return {
                "ok": True,
                "answer": json.dumps({
                    "summary": "Headless synthetic audit OK",
                    "evidence": [{"file": "sov_agent_lite/router.py", "line": 342, "claim": "idempotent submit_call"}],
                }),
                "session_id": "sess_synth_0001",
            }

        lanes = [LaneSpec("codex", "openai-sub", "gpt-6.3-astra", "openai", review_tier="top", allowed_roles=("review", "council"))]
        aliases = {"review_standard": [{"family": "openai", "review_tier": "top"}]}
        policies = {"sovworks-review": {"allow_writable_workspace": False, "max_deadline_s": 300}}
        store = RouterStore(agent_db, lanes, executor=synthetic_executor, caller_policies=policies, aliases=aliases)

        def call_local_store(req: dict[str, Any]) -> dict[str, Any]:
            _, run = store.submit_call(
                "sovworks-review",
                req["prompt"],
                select=req["select"],
                idempotency_key=req["idempotency_key"],
                wait_s=5.0,
                timeout_s=req["timeout_s"],
                writable_workspace=req["writable_workspace"],
            )
            att = store.get_run_attestation(run["id"]) or {}
            parsed = json.loads(run["answer"]) if run.get("state") == "done" and run.get("answer") else {}
            return {
                **run,
                "call_id": run["id"],
                "evidence": parsed.get("evidence") or [],
                "attestation": att,
            }

        try:
            configure_specialist_caller(call_local_store)
            res = invoke_specialist_role(
                caller="sovworks-review",
                role_id="code_auditor",
                request_id="router-e2e-1",
                task="Check submit_call idempotency",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["family"], "openai")
            self.assertEqual(res["session_id"], "sess_synth_0001")
            self.assertEqual(res["attestation"]["caller"], "sovworks-review")
            self.assertEqual(res["evidence"][0]["file"], "sov_agent_lite/router.py")
            self.assertEqual(exec_count, 1)

            # Simulate broker crash with an in-flight running row -> reap_orphans marks it in_doubt
            conn = sqlite3.connect(agent_db)
            conn.execute(
                "INSERT INTO runs (id, caller, idempotency_key, request_hash, lane_key, family, review_tier, state, attempt_id, lease_until, created_at, updated_at) "
                "VALUES ('orphan-run-1', 'sovworks-review', 'k-orphan', 'h-orphan', ?, 'openai', 'top', 'running', 'att-1', 9999999999, 1, 1)",
                (lanes[0].key,),
            )
            conn.commit()
            conn.close()
            self.assertEqual(store.reap_orphans(force_all=True), 1)
            reaped = store.get_run("orphan-run-1", caller="sovworks-review")
            assert reaped is not None
            self.assertEqual(reaped["state"], "in_doubt")
            self.assertEqual(reaped["error"], "startup_orphan_reaped")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
