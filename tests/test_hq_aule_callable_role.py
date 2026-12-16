"""Deterministic DBOS + simulated-broker tests for portable HQ Operations (hq_ops / ops_triage.v1) callable role."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from dbos import DBOS

from sov_workflow.runtime import launch_service_dbos
from sov_workflow.specialist_roles import (
    HQ_AULE_LOCAL_SELECTOR,
    _reconcile_deterministic_triage,
    configure_specialist_caller,
    evaluate_ops_triage_rules,
    get_specialist_result,
    invoke_hq_ops_triage,
    load_hq_ops_pack,
    validate_ops_triage_input,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "docs" / "hq_ops_fixtures"
M1_EXPECTED_SHA = "feaee3f89949e7ce959400827896ff252d55f6e4a2271b5d7088aedbf9c5b9bf"
M2_EXPECTED_SHA = "04d2312beb44970c3c36ae621ccfcd22269e800173ad38820a41597a8aa1a81e"


class TestHQOpsCallableRole(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "hq_ops_dbos.sqlite"
        self.dsn = f"sqlite:///{self.db_path}"
        self.runtime = launch_service_dbos("sov-hq-ops-test", dsn=self.dsn, schema="wf_hq_ops", app_version="hq-v1")

    def tearDown(self) -> None:
        configure_specialist_caller(None)
        self.runtime.shutdown()
        self.tmp.cleanup()

    def test_verified_hq_ops_pack_digests_and_exact_triage_rules(self) -> None:
        p1 = load_hq_ops_pack(FIXTURES_DIR / "hq_ops_triage_m1.json")
        p2 = load_hq_ops_pack(FIXTURES_DIR / "hq_ops_triage_m2.json")
        self.assertEqual(p1["pack_sha256"], M1_EXPECTED_SHA)
        self.assertEqual(p2["pack_sha256"], M2_EXPECTED_SHA)
        self.assertEqual((p1["role_id"], p1["display_name"], p1["legacy_role_ids"], p1["memory_id"], p1["memory_revision"], p1["scheduler_owner"], p1["evidence_refs"]), ("hq_ops", "HQ Operations", ["hq_aule"], "m1", "1", "HQ", ["synthetic:decision-0001"]))
        self.assertEqual((p2["role_id"], p2["memory_id"], p2["memory_revision"], p2["scheduler_owner"], p2["evidence_refs"]), ("hq_ops", "m2", "1", "Neon", ["synthetic:decision-0002"]))

        # Verify exact classification + next_owner rules (including R1 direct-helper reproductions).
        cases = [
            ({"job_id": "trial", "owner": "worker", "heartbeat_age_s": 0, "progress_age_s": 10, "stall_after_s": 300}, "progressing", "worker"),
            ({"job_id": "trial", "owner": "worker", "heartbeat_age_s": 0, "progress_age_s": float("nan"), "stall_after_s": 300}, "unknown", "HQ"),
            ({"job_id": "j-1", "owner": "worker-7", "heartbeat_age_s": 12, "progress_age_s": 420}, "stalled", "HQ"),
            ({"job_id": "j-2", "owner": "worker-7", "heartbeat_age_s": 60, "progress_age_s": 301}, "stalled", "HQ"),
            ({"job_id": "j-3", "owner": "worker-7", "heartbeat_age_s": 61, "progress_age_s": 420}, "unknown", "HQ"),
            ({"job_id": "j-4", "owner": "worker-7", "heartbeat_age_s": None, "progress_age_s": 420}, "unknown", "HQ"),
            ({"job_id": "j-5", "owner": "worker-7", "heartbeat_age_s": -5, "progress_age_s": 420}, "unknown", "HQ"),
            ({"job_id": "j-6", "owner": "worker-7", "heartbeat_age_s": True, "progress_age_s": 420}, "unknown", "HQ"),
            ({"job_id": "j-7", "owner": "worker-7", "heartbeat_age_s": "bad", "progress_age_s": 420}, "unknown", "HQ"),
            ({"job_id": "j-8", "owner": "worker-7", "heartbeat_age_s": float("nan"), "progress_age_s": 420}, "unknown", "HQ"),
            ({"job_id": "j-9", "owner": "worker-7", "heartbeat_age_s": 10, "progress_age_s": None}, "unknown", "HQ"),
            ({"job_id": "j-10", "owner": "worker-7", "heartbeat_age_s": 10, "progress_age_s": -1}, "unknown", "HQ"),
            ({"job_id": "j-11", "owner": "worker-7", "heartbeat_age_s": 10, "progress_age_s": 300}, "progressing", "worker-7"),
        ]
        for raw, exp_state, exp_owner in cases:
            v_direct = evaluate_ops_triage_rules(raw, scheduler_owner="HQ")
            v_valid = evaluate_ops_triage_rules(validate_ops_triage_input(raw), scheduler_owner="HQ")
            self.assertEqual((v_direct["state"], v_direct["next_owner"], v_direct["no_autonomous_actions"]), (exp_state, exp_owner, True), raw)
            self.assertEqual((v_valid["state"], v_valid["next_owner"], v_valid["no_autonomous_actions"]), (exp_state, exp_owner, True), raw)

        # Invalid or explicit null stall_after_s MUST refuse both in validate_ops_triage_input AND direct evaluate_ops_triage_rules; omitted key defaults to 300.
        self.assertEqual(validate_ops_triage_input({"job_id": "j-def", "owner": "w", "heartbeat_age_s": 5, "progress_age_s": 10})["stall_after_s"], 300.0)
        for bad_stall in (None, 0, -10, True, False, float("inf"), float("nan"), "300"):
            bad_in = {"job_id": "trial", "owner": "worker", "heartbeat_age_s": 0, "progress_age_s": 720, "stall_after_s": bad_stall}
            with self.assertRaisesRegex(ValueError, "invalid_triage_field:stall_after_s"):
                validate_ops_triage_input(bad_in)
            with self.assertRaisesRegex(ValueError, "invalid_triage_field:stall_after_s"):
                evaluate_ops_triage_rules(bad_in, scheduler_owner="HQ")

        # Direct _reconcile_deterministic_triage check: broker failure MUST keep ok=False, state="failed", while preserving verified verdict!
        v_stalled = evaluate_ops_triage_rules({"job_id": "trial", "owner": "worker", "heartbeat_age_s": 0, "progress_age_s": 420}, scheduler_owner="HQ")
        reconciled_fail = _reconcile_deterministic_triage({"deterministic_triage": v_stalled}, {"state": "failed", "ok": False, "error": "unavailable"})
        self.assertEqual(
            (reconciled_fail["state"], reconciled_fail["ok"], reconciled_fail["error"], reconciled_fail["explanation_ok"], reconciled_fail["explanation_status"], reconciled_fail["explanation_error"], reconciled_fail["verdict_ok"], reconciled_fail["state_classification"], reconciled_fail["next_owner"]),
            ("failed", False, "unavailable", False, "failed", "unavailable", True, "stalled", "HQ"),
        )

        # Caller override fields MUST refuse.
        with self.assertRaisesRegex(ValueError, "unexpected_triage_fields"):
            validate_ops_triage_input({"job_id": "j-bad", "owner": "w", "heartbeat_age_s": 5, "progress_age_s": 10, "scheduler_owner": "attacker"})

        # Invalid/non-finite pack thresholds MUST refuse at load time.
        raw_m1 = json.loads((FIXTURES_DIR / "hq_ops_triage_m1.json").read_text(encoding="utf-8"))
        for field, bad_val in (("heartbeat_current_s", "NaN"), ("heartbeat_current_s", -1), ("heartbeat_current_s", True), ("stall_after_s_default", "NaN"), ("stall_after_s_default", 0), ("stall_after_s_default", True)):
            bad_pack = {**raw_m1, "skill": {**raw_m1["skill"], field: bad_val}}
            bp = Path(self.tmp.name) / f"bad_{field}.json"
            bp.write_text(json.dumps(bad_pack), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid_hq_ops_pack_thresholds"):
                load_hq_ops_pack(bp)

    def test_deterministic_verdict_overrides_disagreeing_model_prose_detached_and_m1_to_m2_cold_restart(self) -> None:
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
                # Deliberately return WRONG disagreeing model prose to prove deterministic DBOS verdict stands!
                wrong = {"state": "progressing", "next_owner": "wrong_actor", "reason": "Model prose mistakenly disagreed."}
                return {"state": "done", "call_id": f"call-{len(calls)}", "family": "local", "lane_key": "local/aule-llama/qwen4-35b-a3b", "answer": json.dumps(wrong), "attestation": {"id": f"call-{len(calls)}", "family": "local", "state": "done"}}
            if req["request_id"] == "req-m2-fail":
                return {"state": "failed", "call_id": f"call-{len(calls)}", "family": "local", "lane_key": "local/aule-llama/qwen4-35b-a3b", "answer": "", "error": "unavailable", "attestation": {}}
            if req["request_id"] == "req-m2-exc":
                raise RuntimeError("broker_unavailable")
            verdict = evaluate_ops_triage_rules(req["triage_input"], scheduler_owner=req["scheduler_owner"])
            ans = {**verdict, "skill_version": req["skill_version"], "memory_id": req["memory_id"], "memory_revision": req["memory_revision"], "evidence_refs": req["evidence_refs"]}
            return {"state": "done", "call_id": f"call-{len(calls)}", "family": "local", "lane_key": "local/aule-llama/qwen4-35b-a3b", "answer": json.dumps(ans), "attestation": {"id": f"call-{len(calls)}", "family": "local", "state": "done"}}

        configure_specialist_caller(fake_broker)
        active_pack = Path(self.tmp.name) / "active_pack.json"
        active_pack.write_text((FIXTURES_DIR / "hq_ops_triage_m1.json").read_text(encoding="utf-8"), encoding="utf-8")
        stalled_in = {"job_id": "sched-99", "owner": "worker-alpha", "heartbeat_age_s": 15, "progress_age_s": 420, "stall_after_s": 300}

        # 0. Routine triage default (include_explanation=False) is rules-only: ZERO broker calls!
        res_rules = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m1-rules", triage_input=stalled_in, pack_path=active_pack, wait=True)
        self.assertEqual((res_rules["ok"], res_rules["state"], res_rules["verdict_ok"], res_rules["state_classification"], res_rules["next_owner"], res_rules["explanation_requested"], res_rules["explanation_status"], res_rules["pack_sha256"], len(calls)), (True, "done", True, "stalled", "HQ", False, "skipped", M1_EXPECTED_SHA, 0))

        # 1. Explicit include_explanation=True detached submit returns durable workflow_id BEFORE completion.
        sub = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=False, include_explanation=True)
        self.assertTrue(sub["accepted"] and not sub["completed"])
        self.assertEqual((sub["role_id"], sub["memory_id"], sub["scheduler_owner"], sub["pack_sha256"]), ("hq_ops", "m1", "HQ", M1_EXPECTED_SHA))
        wf_m1 = sub["workflow_id"]
        self.assertTrue(started.wait(timeout=3.0))
        wf_status = DBOS.get_workflow_status(wf_m1)
        self.assertIsNotNone(wf_status)
        assert wf_status is not None
        self.assertEqual(wf_status.workflow_timeout_ms, 180000)
        self.assertIsNotNone(wf_status.workflow_deadline_epoch_ms)

        # 1b. Concurrent detached submissions with same request_id + different payload MUST NOT both succeed.
        barrier = threading.Barrier(2)
        race_outcomes: list[tuple[str, Any]] = []

        def _race_submit(prog_val: int) -> None:
            barrier.wait(timeout=3.0)
            try:
                out = invoke_hq_ops_triage(caller="hq_caller", request_id="req-race", triage_input={**stalled_in, "progress_age_s": prog_val}, pack_path=active_pack, wait=False, include_explanation=True)
                race_outcomes.append(("ok", out))
            except RuntimeError as exc:
                race_outcomes.append(("err", str(exc)))

        t1 = threading.Thread(target=_race_submit, args=(10,))
        t2 = threading.Thread(target=_race_submit, args=(500,))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        ok_races = [v for kind, v in race_outcomes if kind == "ok"]
        err_races = [v for kind, v in race_outcomes if kind == "err"]
        self.assertEqual((len(ok_races), len(err_races)), (1, 1), race_outcomes)
        self.assertIn("idempotency_conflict", err_races[0])
        # Wait for the winning race workflow to complete before checking call counts below.
        for _ in range(50):
            if get_specialist_result(ok_races[0]["workflow_id"], caller="hq_caller").get("completed"):
                break
            time.sleep(0.05)

        # 2. In-flight duplicate -> 0 extra calls; changed payload & other caller denied; sync duplicate wait does NOT block unrelated requests!
        calls_before_dup = len(calls)
        dup_pending = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=False, include_explanation=True)
        self.assertTrue(dup_pending["duplicate"])
        self.assertEqual(len(calls), calls_before_dup)
        entering_wait = threading.Event()
        dup_wait_result: list[dict[str, Any]] = []
        real_retrieve = DBOS.retrieve_workflow

        def _spy_retrieve(wid: str) -> Any:
            h = real_retrieve(wid)
            orig_get = h.get_result

            def _wrapped_get() -> Any:
                entering_wait.set()
                return orig_get()

            h.get_result = _wrapped_get  # type: ignore[method-assign]
            return h

        with patch.object(DBOS, "retrieve_workflow", side_effect=_spy_retrieve):
            t_dup_wait = threading.Thread(
                target=lambda: dup_wait_result.append(
                    invoke_hq_ops_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=True, include_explanation=True)
                )
            )
            t_dup_wait.start()
            self.assertTrue(entering_wait.wait(timeout=2.0))
        t0 = time.monotonic()
        indep = invoke_hq_ops_triage(caller="hq_caller", request_id="req-indep-while-dup-waiting", triage_input=stalled_in, pack_path=active_pack, wait=False)
        elapsed = time.monotonic() - t0
        self.assertTrue(indep["accepted"] and not indep["duplicate"])
        self.assertLess(elapsed, 2.0)
        self.assertTrue(t_dup_wait.is_alive())
        with self.assertRaisesRegex(RuntimeError, "idempotency_conflict"):
            invoke_hq_ops_triage(caller="hq_caller", request_id="req-m1", triage_input={**stalled_in, "progress_age_s": 500}, pack_path=active_pack, wait=False, include_explanation=True)
        with self.assertRaisesRegex(PermissionError, "specialist_result_principal_mismatch"):
            get_specialist_result(wf_m1, caller="other_caller")

        # 3. Release broker -> model prose disagreed, yet deterministic verdict (stalled / HQ) STANDS!
        release.set()
        t_dup_wait.join(timeout=5.0)
        self.assertEqual(len(dup_wait_result), 1)
        self.assertTrue(dup_wait_result[0]["duplicate"] and dup_wait_result[0]["completed"])
        res_m1: dict[str, Any] = {}
        for _ in range(50):
            res_m1 = get_specialist_result(wf_m1, caller="hq_caller")
            if res_m1.get("completed"):
                break
            time.sleep(0.05)
        self.assertTrue(res_m1.get("completed") and res_m1.get("ok"))
        self.assertEqual((res_m1["state_classification"], res_m1["next_owner"], res_m1["model_prose_agreed"], res_m1["explanation_ok"], res_m1["verdict_ok"], res_m1["no_autonomous_actions"]), ("stalled", "HQ", False, True, True, True))
        self.assertEqual(res_m1["triage_verdict"]["memory_id"], "m1")
        self.assertEqual(res_m1["triage_verdict"]["evidence_refs"], ["synthetic:decision-0001"])
        self.assertEqual(res_m1["model_disagreement"]["model_next_owner"], "wrong_actor")

        # 4. Duplicate replay after completion -> frozen m1 returned, 0 extra calls; other caller denied.
        dup_done = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m1", triage_input=stalled_in, pack_path=active_pack, wait=True, include_explanation=True)
        self.assertTrue(dup_done["duplicate"])
        self.assertEqual(len(calls), calls_before_dup)
        with self.assertRaisesRegex(PermissionError, "specialist_result_principal_mismatch"):
            get_specialist_result(wf_m1, caller="other_caller")

        # 5. Cold DBOS restart with verified m2 pack -> prior result retains m1 (HQ), new request uses m2 (Neon), progressing -> job owner!
        self.runtime.shutdown()
        active_pack.write_text((FIXTURES_DIR / "hq_ops_triage_m2.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.runtime = launch_service_dbos("sov-hq-ops-test", dsn=self.dsn, schema="wf_hq_ops", app_version="hq-v1")
        configure_specialist_caller(fake_broker)

        prior_cold = get_specialist_result(wf_m1, caller="hq_caller")
        self.assertEqual((prior_cold["memory_id"], prior_cold["scheduler_owner"], prior_cold["next_owner"], prior_cold["pack_sha256"]), ("m1", "HQ", "HQ", M1_EXPECTED_SHA))
        self.assertEqual(len(calls), calls_before_dup)

        res_m2 = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m2", triage_input=stalled_in, pack_path=active_pack, wait=True, include_explanation=True)
        self.assertEqual((res_m2["memory_id"], res_m2["scheduler_owner"], res_m2["state_classification"], res_m2["next_owner"], res_m2["pack_sha256"], res_m2["model_prose_agreed"]), ("m2", "Neon", "stalled", "Neon", M2_EXPECTED_SHA, True))
        self.assertEqual(len(calls), calls_before_dup + 1)

        # Routine progressing triage (default rules-only) -> 0 extra broker calls, retains job owner!
        res_prog = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m2-prog", triage_input={"job_id": "sched-100", "owner": "worker-beta", "heartbeat_age_s": 10, "progress_age_s": 120, "stall_after_s": 300}, pack_path=active_pack, wait=True)
        self.assertEqual((res_prog["state_classification"], res_prog["next_owner"], res_prog["explanation_status"], len(calls)), ("progressing", "worker-beta", "skipped", calls_before_dup + 1))

        # 6. Invalid telemetry through full DBOS workflow -> unknown + scheduler_owner (Neon); invalid/null stall_after_s refused before dispatch.
        res_nan = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m2-nan", triage_input={"job_id": "trial", "owner": "worker", "heartbeat_age_s": 0, "progress_age_s": float("nan"), "stall_after_s": 300}, pack_path=active_pack, wait=True)
        self.assertEqual((res_nan["state_classification"], res_nan["next_owner"], len(calls)), ("unknown", "Neon", calls_before_dup + 1))
        for bad_s in (float("inf"), None):
            with self.assertRaisesRegex(ValueError, "invalid_triage_field:stall_after_s"):
                invoke_hq_ops_triage(caller="hq_caller", request_id="req-m2-bad-s", triage_input={"job_id": "trial", "owner": "worker", "heartbeat_age_s": 0, "progress_age_s": 720, "stall_after_s": bad_s}, pack_path=active_pack, wait=True)
        self.assertEqual(len(calls), calls_before_dup + 1)

        # 7. Optional explanation failure (failed status OR exception) -> preserves ok=False/state="failed" AND keeps verified verdict!
        res_fail = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m2-fail", triage_input=stalled_in, pack_path=active_pack, wait=True, include_explanation=True)
        self.assertEqual((res_fail["ok"], res_fail["state"], res_fail["error"], res_fail["explanation_ok"], res_fail["explanation_error"], res_fail["verdict_ok"], res_fail["state_classification"], res_fail["next_owner"]), (False, "failed", "unavailable", False, "unavailable", True, "stalled", "Neon"))
        res_exc = invoke_hq_ops_triage(caller="hq_caller", request_id="req-m2-exc", triage_input=stalled_in, pack_path=active_pack, wait=True, include_explanation=True)
        self.assertEqual((res_exc["ok"], res_exc["state"], res_exc["explanation_ok"], res_exc["verdict_ok"], res_exc["state_classification"], res_exc["next_owner"]), (False, "failed", False, True, "stalled", "Neon"))
        self.assertIn("broker_unavailable", res_exc["explanation_error"])
        self.assertEqual(len(calls), calls_before_dup + 3)
