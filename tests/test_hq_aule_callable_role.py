"""Deterministic DBOS + simulated-broker tests for opt-in hq_aule / ops_triage.v1 callable role."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from sov_workflow.runtime import launch_service_dbos
from sov_workflow.specialist_roles import (
    HQ_AULE_LOCAL_SELECTOR,
    configure_specialist_caller,
    evaluate_ops_triage_rules,
    get_specialist_result,
    invoke_hq_aule_triage,
    load_hq_aule_pack,
    validate_ops_triage_input,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "docs" / "hq_aule_fixtures"


class TestHQAuleCallableRole(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "hq_aule_dbos.sqlite"
        self.dsn = f"sqlite:///{self.db_path}"
        self.runtime = launch_service_dbos("sov-hq-aule-test", dsn=self.dsn, schema="wf_hq_aule", app_version="hq-v1")

    def tearDown(self) -> None:
        configure_specialist_caller(None)
        self.runtime.shutdown()
        self.tmp.cleanup()

    def test_ops_triage_rules_and_pack_validation(self) -> None:
        p1 = load_hq_aule_pack(FIXTURES_DIR / "hq_aule_ops_triage_m1.json")
        p2 = load_hq_aule_pack(FIXTURES_DIR / "hq_aule_ops_triage_m2.json")
        self.assertEqual((p1["role_id"], p1["skill_version"], p1["memory_revision"], p1["scheduler_owner"]), ("hq_aule", "ops_triage.v1", "m1", "HQ"))
        self.assertEqual((p2["memory_revision"], p2["scheduler_owner"]), ("m2", "Neon"))
        self.assertNotEqual(p1["memory_digest"], p2["memory_digest"])
        self.assertNotEqual(p1["spec"].policy_digest(), p2["spec"].policy_digest())

        cases = [
            ({"job_id": "j-1", "owner": "scheduler", "heartbeat_age_s": 12, "progress_age_s": 420}, "stalled"),
            ({"job_id": "j-2", "owner": "scheduler", "heartbeat_age_s": 60, "progress_age_s": 301}, "stalled"),
            ({"job_id": "j-3", "owner": "scheduler", "heartbeat_age_s": 61, "progress_age_s": 420}, "unknown"),
            ({"job_id": "j-4", "owner": "scheduler", "heartbeat_age_s": None, "progress_age_s": 420}, "unknown"),
            ({"job_id": "j-5", "owner": "scheduler", "heartbeat_age_s": 10, "progress_age_s": None}, "unknown"),
            ({"job_id": "j-6", "owner": "scheduler", "heartbeat_age_s": 10, "progress_age_s": 300}, "progressing"),
        ]
        for raw, expected in cases:
            v = evaluate_ops_triage_rules(validate_ops_triage_input(raw), scheduler_owner="HQ")
            self.assertEqual((v["status"], v["next_action_owner"], v["no_autonomous_actions"]), (expected, "HQ", True))

        with self.assertRaisesRegex(ValueError, "unexpected_triage_fields"):
            validate_ops_triage_input({"job_id": "j-bad", "owner": "scheduler", "heartbeat_age_s": 5, "progress_age_s": 10, "scheduler_owner": "attacker"})

    def test_detached_submit_duplicate_conflict_principal_isolation_and_m1_to_m2_restart(self) -> None:
        calls: list[dict[str, Any]] = []
        started = threading.Event()
        release = threading.Event()

        def fake_broker(req: dict[str, Any]) -> dict[str, Any]:
            calls.append(req)
            self.assertEqual(req["select"], HQ_AULE_LOCAL_SELECTOR)
            self.assertFalse(req["writable_workspace"])
            self.assertEqual(req["allowed_tools"], [])
            if req["request_id"] == "req-m1":
                started.set()
                release.wait(timeout=5.0)
            verdict = evaluate_ops_triage_rules(req["triage_input"], scheduler_owner=req["scheduler_owner"])
            ans = {
                **verdict,
                "skill_version": req["skill_version"],
                "memory_id": req["memory_id"],
                "memory_revision": req["memory_revision"],
                "evidence_refs": req["evidence_refs"],
            }
            return {"state": "done", "call_id": f"call-{len(calls)}", "family": "local", "lane_key": "local/aule-llama/qwen4-35b-a3b", "answer": json.dumps(ans), "attestation": {"id": f"call-{len(calls)}", "family": "local", "state": "done"}}

        configure_specialist_caller(fake_broker)
        active_pack = Path(self.tmp.name) / "active_pack.json"
        active_pack.write_text((FIXTURES_DIR / "hq_aule_ops_triage_m1.json").read_text(encoding="utf-8"), encoding="utf-8")
        stalled_in = {"job_id": "sched-99", "owner": "scheduler", "heartbeat_age_s": 15, "progress_age_s": 420, "stall_after_s": 300}

        # 1. Detached non-blocking submit returns PENDING immediately before broker completes.
        sub = invoke_hq_aule_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=False)
        self.assertTrue(sub["accepted"])
        self.assertFalse(sub["completed"])
        self.assertEqual((sub["memory_revision"], sub["scheduler_owner"]), ("m1", "HQ"))
        wf_m1 = sub["workflow_id"]
        self.assertTrue(started.wait(timeout=3.0))

        # 2. In-flight duplicate replay returns PENDING with ZERO extra broker calls; changed payload & other caller denied!
        dup_pending = invoke_hq_aule_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=False)
        self.assertTrue(dup_pending["duplicate"])
        self.assertEqual(len(calls), 1)
        with self.assertRaisesRegex(RuntimeError, "idempotency_conflict"):
            invoke_hq_aule_triage(caller="hq_caller", request_id="req-m1", triage_input={**stalled_in, "progress_age_s": 500}, pack_path=active_pack, wait=False)
        with self.assertRaisesRegex(PermissionError, "specialist_result_principal_mismatch"):
            get_specialist_result(wf_m1, caller="other_caller")

        # 3. Release broker, poll until completed, verify immutable m1 result + duplicate replay after completion.
        release.set()
        res_m1: dict[str, Any] = {}
        for _ in range(50):
            res_m1 = get_specialist_result(wf_m1, caller="hq_caller")
            if res_m1.get("completed"):
                break
            time.sleep(0.05)
        self.assertTrue(res_m1.get("completed") and res_m1.get("ok"))
        self.assertEqual((res_m1["memory_revision"], res_m1["scheduler_owner"], res_m1["no_autonomous_actions"]), ("m1", "HQ", True))
        self.assertEqual(json.loads(res_m1["answer"])["status"], "stalled")
        self.assertEqual(json.loads(res_m1["answer"])["next_action_owner"], "HQ")
        dup_done = invoke_hq_aule_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=True)
        self.assertTrue(dup_done["duplicate"])
        self.assertEqual(len(calls), 1)
        with self.assertRaisesRegex(PermissionError, "specialist_result_principal_mismatch"):
            get_specialist_result(wf_m1, caller="other_caller")

        # 4. Restart DBOS with approved m2 pack superseding m1 -> new request uses m2, prior result retains m1!
        self.runtime.shutdown()
        active_pack.write_text((FIXTURES_DIR / "hq_aule_ops_triage_m2.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.runtime = launch_service_dbos("sov-hq-aule-test", dsn=self.dsn, schema="wf_hq_aule", app_version="hq-v1")
        configure_specialist_caller(fake_broker)

        prior_after_restart = get_specialist_result(wf_m1, caller="hq_caller")
        self.assertEqual((prior_after_restart["memory_revision"], prior_after_restart["scheduler_owner"]), ("m1", "HQ"))
        self.assertEqual(json.loads(prior_after_restart["answer"])["next_action_owner"], "HQ")
        self.assertEqual(len(calls), 1)

        res_m2 = invoke_hq_aule_triage(caller="hq_caller", request_id="req-m2", triage_input=stalled_in, pack_path=active_pack, wait=True)
        self.assertTrue(res_m2["ok"] and not res_m2["duplicate"])
        self.assertEqual((res_m2["memory_revision"], res_m2["scheduler_owner"]), ("m2", "Neon"))
        self.assertEqual(json.loads(res_m2["answer"])["next_action_owner"], "Neon")
        self.assertEqual(len(calls), 2)
