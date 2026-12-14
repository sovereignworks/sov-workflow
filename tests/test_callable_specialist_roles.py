"""Local-only synthetic proof of callable read-only SOV-AGENT specialist roles (FakeBroker vs Real RouterStore + DBOS)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from sov_workflow.runtime import launch_service_dbos
from sov_workflow.specialist_roles import (
    READ_ONLY_SPECIALIST_ROLES,
    build_specialist_request,
    configure_specialist_caller,
    invoke_specialist_role,
)

try:
    from sov_agent_lite.router import LaneSpec, RouterStore
except ImportError:
    LaneSpec = None  # type: ignore[assignment]
    RouterStore = None  # type: ignore[assignment]


class FakeBrokerDBOSProofTest(unittest.TestCase):
    """Real DBOS SQLite persistence paired with a synthetic fake broker handler."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fake_broker_dbos.sqlite"
        self.dsn = f"sqlite:///{self.db_path}"
        self.runtime = launch_service_dbos("sov-specialist-fake", dsn=self.dsn, schema="wf_specialist", app_version="poc-v1")

    def tearDown(self) -> None:
        configure_specialist_caller(None)
        self.runtime.shutdown()
        self.tmp.cleanup()

    def test_tool_free_role_evidence_duplicate_conflict_and_policy_change_before_replay(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_broker(req: dict[str, Any]) -> dict[str, Any]:
            calls.append(req)
            self.assertEqual(req["execution_mode"], "tool_free")
            self.assertEqual(req["workspace_mode"], "none")
            self.assertFalse(req["writable_workspace"])
            self.assertEqual(req["allowed_tools"], [])
            return {
                "state": "done",
                "call_id": "call_toolfree_001",
                "lane_key": "codex/openai-sub/gpt-6.3-astra",
                "family": "openai",
                "session_id": "sess_toolfree_001",
                "answer": "Verified from host-validated snippet.",
                "evidence": [{"file": "sov_qa/ast_metrics.py", "line": 171, "claim": "fail-closed repo match"}],
                "attestation": {"id": "call_toolfree_001", "caller": req["caller"], "state": "done"},
            }

        configure_specialist_caller(fake_broker)
        bundle = ({"path": "sov_qa/ast_metrics.py", "content": "def _same_pr_repo(pr): return bool(h and b and h == b)\n"},)

        r1 = invoke_specialist_role(
            caller="sovworks_architect", role_id="code_auditor", request_id="req-001",
            task="Audit _same_pr_repo", host_evidence=bundle,
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["duplicate"])
        self.assertEqual(r1["workspace_mode"], "none")
        self.assertEqual(r1["host_evidence_manifest"][0]["path"], "sov_qa/ast_metrics.py")
        self.assertEqual(len(calls), 1)

        # Exact duplicate returns persisted DBOS result with 0 second broker calls
        r2 = invoke_specialist_role(
            caller="sovworks_architect", role_id="code_auditor", request_id="req-001",
            task="Audit _same_pr_repo", host_evidence=bundle,
        )
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["call_id"], "call_toolfree_001")
        self.assertEqual(len(calls), 1)

        # Negative test 1: same request_id with changed input after completion -> idempotency_conflict
        with self.assertRaisesRegex(RuntimeError, "idempotency_conflict"):
            invoke_specialist_role(
                caller="sovworks_architect", role_id="code_auditor", request_id="req-001",
                task="CHANGED TASK AFTER COMPLETION", host_evidence=bundle,
            )
        self.assertEqual(len(calls), 1)

        # Negative test 2: policy change before replay -> policy_changed_before_replay (0 broker calls)
        tightened = {
            **READ_ONLY_SPECIALIST_ROLES,
            "code_auditor": replace(READ_ONLY_SPECIALIST_ROLES["code_auditor"], max_timeout_s=120.0),
        }
        with self.assertRaisesRegex(RuntimeError, "policy_changed_before_replay"):
            invoke_specialist_role(
                caller="sovworks_architect", role_id="code_auditor", request_id="req-001",
                task="Audit _same_pr_repo", host_evidence=bundle, roles=tightened,
            )
        self.assertEqual(len(calls), 1)

    def test_denies_disallowed_role_tools_unenforced_adapter_and_unsafe_evidence_paths(self) -> None:
        calls: list[dict[str, Any]] = []
        configure_specialist_caller(lambda req: (calls.append(req) or {"state": "done"}))

        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_role"):
            invoke_specialist_role(caller="neon", role_id="root_admin", request_id="b1", task="check")
        # Tool-free role rejects any model tool request
        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_tool:read_file"):
            invoke_specialist_role(caller="neon", role_id="code_auditor", request_id="b2", task="check", requested_tools=("read_file",))
        # Adapter that cannot enforce exact tool subset declines fail-closed (never assumes ro-bind restricts tools)
        with self.assertRaisesRegex(PermissionError, "adapter_cannot_enforce_tool_subset"):
            invoke_specialist_role(
                caller="neon", role_id="architecture_reviewer", request_id="b3", task="check",
                requested_tools=("read_file",), adapter_enforces_tool_subset=False,
            )
        # Even with an enforcing adapter, disallowed tools (bash/write_file) are denied
        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_tool:bash"):
            invoke_specialist_role(
                caller="neon", role_id="architecture_reviewer", request_id="b4", task="check",
                requested_tools=("read_file", "bash"), adapter_enforces_tool_subset=True,
            )
        # Host evidence path traversal or shell metacharacters denied
        with self.assertRaisesRegex(ValueError, "invalid_host_evidence_path"):
            build_specialist_request(
                caller="neon", role_id="code_auditor", request_id="b5", task="check",
                host_evidence=({"path": "../etc/sovworks/token", "content": "x"},),
            )
        self.assertEqual(calls, [])

    def test_continuation_blocks_unrelated_principal_and_allows_owner_principal(self) -> None:
        seen_resume: list[str | None] = []

        def fake_broker(req: dict[str, Any]) -> dict[str, Any]:
            seen_resume.append(req.get("resume_session_id"))
            return {"state": "done", "call_id": f"c_{len(seen_resume)}", "session_id": "sess_owner_777", "answer": "ok"}

        configure_specialist_caller(fake_broker)
        first = invoke_specialist_role(caller="alice_po", role_id="code_auditor", request_id="turn-1", task="Step 1")
        self.assertEqual(seen_resume, [None])

        # Negative test 3: unrelated principal attempting continuation -> denied before broker
        with self.assertRaisesRegex(PermissionError, "continuation_principal_mismatch"):
            invoke_specialist_role(
                caller="bob_other", role_id="code_auditor", request_id="turn-2",
                task="Hijack turn", continue_workflow_id=first["workflow_id"],
            )
        self.assertEqual(len(seen_resume), 1)

        # Same principal + same role succeeds and receives prior session_id
        second = invoke_specialist_role(
            caller="alice_po", role_id="code_auditor", request_id="turn-2",
            task="Step 2", continue_workflow_id=first["workflow_id"],
        )
        self.assertTrue(second["ok"])
        self.assertEqual(seen_resume, [None, "sess_owner_777"])

    def test_ambiguous_in_doubt_completion_replays_without_second_broker_call_across_restart(self) -> None:
        broker_calls = 0

        def ambiguous_broker(req: dict[str, Any]) -> dict[str, Any]:
            nonlocal broker_calls
            broker_calls += 1
            return {"state": "in_doubt", "call_id": f"call_ambig_{broker_calls}", "error": "startup_orphan_reaped"}

        configure_specialist_caller(ambiguous_broker)
        first = invoke_specialist_role(
            caller="sovworks_architect", role_id="code_auditor", request_id="req-indoubt-1",
            task="Check uncertain completion",
        )
        self.assertFalse(first["ok"])
        self.assertEqual(first["state"], "in_doubt")
        self.assertEqual(broker_calls, 1)

        # Real DBOS SQLite restart + replay MUST return persisted in_doubt with ZERO second broker call
        self.runtime.shutdown()
        self.runtime = launch_service_dbos("sov-specialist-fake", dsn=self.dsn, schema="wf_specialist", app_version="poc-v1")
        configure_specialist_caller(ambiguous_broker)

        replayed = invoke_specialist_role(
            caller="sovworks_architect", role_id="code_auditor", request_id="req-indoubt-1",
            task="Check uncertain completion",
        )
        self.assertFalse(replayed["ok"])
        self.assertTrue(replayed["duplicate"])
        self.assertEqual(replayed["state"], "in_doubt")
        self.assertEqual(replayed["call_id"], "call_ambig_1")
        self.assertEqual(broker_calls, 1)


class RealRouterStoreDBOSProofTest(unittest.TestCase):
    """Real DBOS SQLite persistence paired with real local sov_agent_lite RouterStore (synthetic executor, zero live calls)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "real_router_dbos.sqlite"
        self.dsn = f"sqlite:///{self.db_path}"
        self.runtime = launch_service_dbos("sov-specialist-router", dsn=self.dsn, schema="wf_specialist_r", app_version="poc-v1")

    def tearDown(self) -> None:
        configure_specialist_caller(None)
        self.runtime.shutdown()
        self.tmp.cleanup()

    def test_real_router_store_tool_free_call_restart_replay_and_orphan_in_doubt(self) -> None:
        if RouterStore is None or LaneSpec is None:
            self.skipTest("sov_agent_lite not on PYTHONPATH")
        agent_db = Path(self.tmp.name) / "sov_agent_real.sqlite"
        exec_count = 0

        def synthetic_executor(lane: Any, prompt: str, timeout_s: float, on_spawn: Any, **kw: Any) -> dict[str, Any]:
            nonlocal exec_count
            exec_count += 1
            self.assertFalse(kw.get("writable_workspace", False))
            self.assertIsNone(kw.get("workspace_dir"))
            return {
                "ok": True,
                "answer": json.dumps({
                    "summary": "Verified host evidence",
                    "evidence": [{"file": "sov_agent_lite/router.py", "line": 342, "claim": "idempotent submit_call"}],
                }),
                "session_id": "sess_router_0001",
            }

        lanes = [LaneSpec("codex", "openai-sub", "gpt-6.3-astra", "openai", review_tier="top", allowed_roles=("review", "council"))]
        aliases = {"review_standard": [{"family": "openai", "review_tier": "top"}]}
        policies = {"sovworks-review": {"allow_workspace": False, "allow_writable_workspace": False, "max_deadline_s": 300}}
        store = RouterStore(agent_db, lanes, executor=synthetic_executor, caller_policies=policies, aliases=aliases)

        def call_real_store(req: dict[str, Any]) -> dict[str, Any]:
            _, run = store.submit_call(
                "sovworks-review", req["prompt"], select=req["select"],
                idempotency_key=req["idempotency_key"], wait_s=5.0, timeout_s=req["timeout_s"],
                writable_workspace=False,
            )
            parsed = json.loads(run["answer"]) if run.get("state") == "done" and run.get("answer") else {}
            return {**run, "call_id": run["id"], "evidence": parsed.get("evidence") or [], "attestation": store.get_run_attestation(run["id"]) or {}}

        try:
            configure_specialist_caller(call_real_store)
            bundle = ({"path": "sov_agent_lite/router.py", "content": "def submit_call(...): ...\n"},)
            res = invoke_specialist_role(
                caller="sovworks-review", role_id="code_auditor", request_id="router-e2e-1",
                task="Check submit_call idempotency", host_evidence=bundle,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["workspace_mode"], "none")
            self.assertEqual(res["attestation"]["caller"], "sovworks-review")
            self.assertEqual(exec_count, 1)

            # Real DBOS restart -> persisted replay without invoking RouterStore executor a second time
            self.runtime.shutdown()
            self.runtime = launch_service_dbos("sov-specialist-router", dsn=self.dsn, schema="wf_specialist_r", app_version="poc-v1")
            configure_specialist_caller(call_real_store)
            replayed = invoke_specialist_role(
                caller="sovworks-review", role_id="code_auditor", request_id="router-e2e-1",
                task="Check submit_call idempotency", host_evidence=bundle,
            )
            self.assertTrue(replayed["duplicate"])
            self.assertEqual(replayed["call_id"], res["call_id"])
            self.assertEqual(exec_count, 1)

            # Real RouterStore orphan reap -> in_doubt without re-execution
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
