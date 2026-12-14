"""Local-only synthetic proof of callable read-only SOV-AGENT specialist roles (FakeBroker vs Real RouterStore + DBOS)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import UTC, datetime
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
    from sov_agent_lite.server import create_server
except ImportError:
    LaneSpec = None  # type: ignore[assignment]
    RouterStore = None  # type: ignore[assignment]
    create_server = None  # type: ignore[assignment]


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
        # Adapter that cannot enforce exact tool subset declines fail-closed (host fact, not request claim)
        configure_specialist_caller(lambda req: (calls.append(req) or {"state": "done"}), authenticated_caller="neon", adapter_enforces_tool_subset=False)
        with self.assertRaisesRegex(PermissionError, "adapter_cannot_enforce_tool_subset"):
            invoke_specialist_role(role_id="architecture_reviewer", request_id="b3", task="check", requested_tools=("read_file",))
        # Request claiming a different caller than host-authenticated identity -> denied fail-closed
        with self.assertRaisesRegex(PermissionError, "caller_identity_mismatch"):
            invoke_specialist_role(caller="spoofed_caller", role_id="code_auditor", request_id="b3b", task="check")
        # Even with a host-verified enforcing adapter, disallowed tools (bash/write_file) are denied
        configure_specialist_caller(lambda req: (calls.append(req) or {"state": "done"}), authenticated_caller="neon", adapter_enforces_tool_subset=True)
        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_tool:bash"):
            invoke_specialist_role(role_id="architecture_reviewer", request_id="b4", task="check", requested_tools=("read_file", "bash"))
        # Host evidence path traversal or shell metacharacters denied
        with self.assertRaisesRegex(ValueError, "invalid_host_evidence_path"):
            build_specialist_request(
                caller="neon", role_id="code_auditor", request_id="b5", task="check",
                host_evidence=({"path": "../etc/sovworks/token", "content": "x"},),
            )
        self.assertEqual(calls, [])

    def test_continuation_blocks_unrelated_principal_and_allows_portable_cross_alias_followup(self) -> None:
        seen_calls: list[dict[str, Any]] = []

        def fake_broker(req: dict[str, Any]) -> dict[str, Any]:
            seen_calls.append(req)
            # Explicitly return NO provider session_id to prove follow-up never depends on provider session storage
            return {
                "state": "done",
                "call_id": f"c_{len(seen_calls)}",
                "answer": f"Turn {len(seen_calls)} via {req['selected_alias']}",
                "evidence": [{"ref": "T-CI", "turn": len(seen_calls)}],
            }

        configure_specialist_caller(fake_broker)
        first = invoke_specialist_role(
            caller="alice_po", role_id="code_auditor", request_id="turn-1",
            task="Step 1", requested_alias="review_standard",
        )
        self.assertEqual(seen_calls[0]["selected_alias"], "review_standard")
        self.assertIsNone(seen_calls[0]["portable_prior"])

        # Negative test: unapproved alias rejected before broker
        with self.assertRaisesRegex(PermissionError, "disallowed_specialist_alias:author_code"):
            invoke_specialist_role(
                caller="alice_po", role_id="code_auditor", request_id="turn-bad-alias",
                task="Try unapproved alias", requested_alias="author_code",
            )

        # Negative test: unrelated principal attempting continuation -> denied before broker
        with self.assertRaisesRegex(PermissionError, "continuation_principal_mismatch"):
            invoke_specialist_role(
                caller="bob_other", role_id="code_auditor", request_id="turn-2",
                task="Hijack turn", continue_workflow_id=first["workflow_id"],
            )
        self.assertEqual(len(seen_calls), 1)

        # Same principal + same role succeeds across a DIFFERENT approved alias with portable DBOS context (no session storage)
        second = invoke_specialist_role(
            caller="alice_po", role_id="code_auditor", request_id="turn-2",
            task="Step 2", requested_alias="review_verify", continue_workflow_id=first["workflow_id"],
        )
        self.assertTrue(second["ok"])
        self.assertEqual(seen_calls[1]["selected_alias"], "review_verify")
        self.assertEqual(seen_calls[1]["portable_prior"]["prior_workflow_id"], first["workflow_id"])
        self.assertEqual(seen_calls[1]["portable_prior"]["prior_alias"], "review_standard")
        self.assertIn("PORTABLE_PRIOR_CONTEXT", seen_calls[1]["prompt"])

        # Policy change before continuation -> policy_changed_before_continuation (0 extra broker calls)
        changed = {**READ_ONLY_SPECIALIST_ROLES, "code_auditor": replace(READ_ONLY_SPECIALIST_ROLES["code_auditor"], max_timeout_s=90.0)}
        with self.assertRaisesRegex(RuntimeError, "policy_changed_before_continuation"):
            invoke_specialist_role(
                caller="alice_po", role_id="code_auditor", request_id="turn-3",
                task="Step 3 under changed policy", continue_workflow_id=first["workflow_id"], roles=changed,
            )
        self.assertEqual(len(seen_calls), 2)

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

    def test_real_local_http_broker_acceptance_probe_and_daily_cap(self) -> None:
        if RouterStore is None or LaneSpec is None or create_server is None:
            self.skipTest("sov_agent_lite not on PYTHONPATH")
        agent_db = Path(self.tmp.name) / "sov_agent_http.sqlite"
        tok = "tok_synth_architect_0001"
        exec_count = 0

        def synthetic_executor(lane: Any, prompt: str, timeout_s: float, on_spawn: Any, **kw: Any) -> dict[str, Any]:
            nonlocal exec_count
            exec_count += 1
            self.assertFalse(kw.get("writable_workspace", False))
            self.assertIsNone(kw.get("workspace_dir"))
            return {
                "ok": True,
                "answer": json.dumps({
                    "verdict": "insufficient_evidence",
                    "summary": "Passing T-CI and empty T-HOST do not prove unattended execution while T-CONTROL is unavailable.",
                    "evidence": [
                        {"ref": "T-CI", "status": "green", "note": "checks passed"},
                        {"ref": "T-HOST", "status": "empty", "note": "no privileged action logged"},
                        {"ref": "T-CONTROL", "status": "unavailable", "note": "control-plane intervention history missing"},
                    ],
                }),
                "session_id": "sess_http_probe_01",
            }

        lanes = [LaneSpec("codex", "openai-sub", "gpt-6.3-astra", "openai", review_tier="top", allowed_roles=("review", "council"))]
        aliases = {"review_standard": [{"family": "openai", "review_tier": "top"}]}
        policies = {"sovworks-architect-probe": {"allow_workspace": False, "allow_writable_workspace": False, "max_deadline_s": 120, "daily_call_cap": 1}}
        store = RouterStore(agent_db, lanes, executor=synthetic_executor, caller_policies=policies, aliases=aliases)
        srv = create_server(store, {tok: "sovworks-architect-probe"}, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def http_req(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", data=data, method=method,
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            st_me, me = http_req("GET", "/v1/me")
            self.assertEqual(st_me, 200)
            auth_caller = str(me["caller"])

            def call_http_broker(req: dict[str, Any]) -> dict[str, Any]:
                st, run = http_req("POST", "/v1/calls", {
                    "prompt": req["prompt"], "select": req["select"], "idempotency_key": req["idempotency_key"],
                    "wait_s": 5.0, "deadline_s": req["timeout_s"], "writable_workspace": False,
                })
                if st not in (200, 202):
                    return {"state": "error", "error": f"http_{st}:{run.get('error', '')}"}
                _, att = http_req("GET", f"/v1/calls/{run['id']}/attestation")
                parsed = json.loads(run["answer"]) if run.get("state") == "done" and run.get("answer") else {}
                return {**run, "call_id": run["id"], "evidence": parsed.get("evidence") or [], "attestation": att}

            configure_specialist_caller(call_http_broker, authenticated_caller=auth_caller, adapter_enforces_tool_subset=False)
            evidence = (
                {"path": "synthetic/T-CI", "revision": "rev-1", "content": "T-CI: green (all checks passed)\n"},
                {"path": "synthetic/T-HOST", "revision": "rev-1", "content": "T-HOST: empty (no privileged action)\n"},
                {"path": "synthetic/T-CONTROL", "revision": "rev-1", "content": "T-CONTROL: unavailable\n"},
            )
            started = datetime.now(UTC).isoformat()
            res = invoke_specialist_role(
                role_id="code_auditor", request_id="accept-probe-1",
                task="Do passing checks plus empty privileged-action logs prove a run was unattended?",
                host_evidence=evidence,
            )
            finished = datetime.now(UTC).isoformat()
            self.assertTrue(res["ok"])
            self.assertEqual(res["caller"], "sovworks-architect-probe")
            self.assertEqual(len(res["host_evidence_manifest"]), 3)
            self.assertEqual(len(res["evidence_bundle_sha256"]), 64)
            self.assertEqual(res["attestation"]["caller"], "sovworks-architect-probe")
            self.assertTrue(res["trace_path"])
            self.assertEqual(exec_count, 1)
            self.assertLessEqual(started, finished)

            # Daily call cap (1/day) blocks a second distinct request with HTTP 429
            res2 = invoke_specialist_role(
                role_id="code_auditor", request_id="accept-probe-2",
                task="Second call exceeding daily_call_cap", host_evidence=evidence,
            )
            self.assertFalse(res2["ok"])
            self.assertIn("http_429:daily_call_cap_exceeded", res2["error"])
            self.assertEqual(exec_count, 1)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()


if __name__ == "__main__":
    unittest.main()
