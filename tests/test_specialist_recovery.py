"""HQ Operations recovery against a persistent SQLite DBOS system database."""
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from dbos import DBOS, SetWorkflowID

from sov_workflow.runtime import launch_service_dbos
from sov_workflow.specialist_roles import (
    _specialist_role_workflow,
    build_specialist_request,
    configure_specialist_caller,
    get_specialist_result,
    invoke_hq_ops_triage,
    invoke_specialist_role,
    load_hq_ops_pack,
)

FIXTURES = Path(__file__).resolve().parents[1] / "docs" / "hq_ops_fixtures"
TASK = {"job_id": "job-1", "owner": "worker", "heartbeat_age_s": 5, "progress_age_s": 420}


class TestSpecialistRecovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pack = Path(directory.name) / "active.json"
        self.pack.write_bytes((FIXTURES / "hq_ops_triage_m1.json").read_bytes())
        self.dsn = f"sqlite:///{directory.name}/recovery.sqlite"
        self.launch()
        self.addCleanup(lambda: self.runtime.shutdown())
        self.addCleanup(configure_specialist_caller, None)

    def launch(self):
        self.runtime = launch_service_dbos("hq-recovery", dsn=self.dsn, schema="wf_hq_ops", app_version="v1")
        configure_specialist_caller(None, authenticated_caller="alice", adapter_enforces_tool_subset=True)

    def rotate(self):
        raw = json.loads((FIXTURES / "hq_ops_triage_m2.json").read_text())
        raw["memory_snapshot"][0]["revision"] = 2
        raw["skill"]["instructions"] = "Use the new scheduler and stall threshold."
        raw["skill"]["stall_after_s_default"] = 600
        self.pack.write_text(json.dumps(raw))
        return load_hq_ops_pack(self.pack)

    def invoke(self, request_id="one", task=TASK, **kwargs):
        return invoke_hq_ops_triage(request_id=request_id, triage_input=task, pack_path=self.pack, **kwargs)

    def test_rotation_and_restart_recover_exact_admission(self):
        first = self.invoke()
        self.assertFalse(first["duplicate"])
        self.assertEqual(first["deterministic_triage"]["state"], "stalled")
        self.assertEqual(first["next_owner"], "HQ")
        before = DBOS.get_workflow_status(first["workflow_id"])
        self.rotate()
        self.assertEqual(self.invoke(), {**first, "duplicate": True})
        self.runtime.shutdown()
        self.launch()
        self.assertEqual(self.invoke(wait=False), {**first, "duplicate": True})
        after = DBOS.get_workflow_status(first["workflow_id"])
        self.assertEqual(after.input, before.input)
        self.assertEqual(after.recovery_attempts, before.recovery_attempts)
        self.assertEqual(after.updated_at, before.updated_at)

    def test_fresh_request_pins_rotated_pack(self):
        first = self.invoke()
        current = self.rotate()
        second = self.invoke("two")
        self.assertFalse(second["duplicate"])
        for key in ("memory_id", "memory_revision", "memory_digest", "pack_sha256"):
            self.assertNotEqual(second[key], first[key])
            self.assertEqual(second[key], current[key])
        self.assertEqual(second["deterministic_triage"]["state"], "progressing")

    def test_changed_input_and_explanation_fail_closed(self):
        self.invoke()
        self.rotate()
        for change in ({"owner": "other"}, {"progress_age_s": 421}, {"stall_after_s": 600}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "^idempotency_conflict$"):
                self.invoke(task={**TASK, **change})
        with self.assertRaisesRegex(RuntimeError, "^(authority|policy)_changed_before_replay$"):
            self.invoke(include_explanation=True)

    def test_verified_caller_isolation(self):
        first = self.invoke()
        self.rotate()
        configure_specialist_caller(None, authenticated_caller="bob")
        with self.assertRaisesRegex(PermissionError, "caller_identity_mismatch"):
            self.invoke(caller="alice")
        with self.assertRaisesRegex(PermissionError, "specialist_result_principal_mismatch"):
            get_specialist_result(first["workflow_id"], caller="bob")
        with self.assertRaisesRegex(PermissionError, "specialist_result_principal_mismatch"):
            get_specialist_result(first["workflow_id"], caller="alice")
        other = self.invoke()
        self.assertFalse(other["duplicate"])
        self.assertNotEqual(other["workflow_id"], first["workflow_id"])
        self.assertEqual((other["caller"], other["memory_revision"]), ("bob", "2"))

    def test_admission_before_replay_digests(self):
        pack = load_hq_ops_pack(self.pack)
        args = {
            "caller": "alice", "request_id": "old", "role_id": "hq_ops",
            "task": "Inspect job", "roles": {"hq_ops": pack["spec"]},
            "memory_meta": {
                "pack_sha256": pack["pack_sha256"], "memory_id": pack["memory_id"],
                "triage_input": TASK, "include_explanation": False, "no_autonomous_actions": True,
                "deterministic_triage": {"state": "stalled", "next_owner": "HQ"},
            },
        }
        # Admit the previous wire format through DBOS, including its original hash.
        old = build_specialist_request(**args)
        for key in ("authority_digest", "task_digest", "request_hash"):
            del old[key]
        wire = json.dumps(old, sort_keys=True, separators=(",", ":"))
        old["request_hash"] = hashlib.sha256(wire.encode()).hexdigest()
        with SetWorkflowID(old["workflow_id"]):
            first = DBOS.start_workflow(_specialist_role_workflow, old).get_result()
        current = self.rotate()
        args["roles"] = {"hq_ops": current["spec"]}
        args["memory_meta"].update(pack_sha256=current["pack_sha256"], memory_id=current["memory_id"])
        self.assertEqual(invoke_specialist_role(**args), {**first, "completed": True, "duplicate": True})
        with self.assertRaisesRegex(RuntimeError, "^idempotency_conflict$"):
            invoke_specialist_role(**{**args, "task": "Inspect another job"})

    def test_direct_invocation_checks_task_and_effective_authority(self):
        def submit(pack, task="Inspect job", alias="local_only", **changes):
            return invoke_specialist_role(
                role_id="hq_ops", request_id="direct", task=task,
                roles={"hq_ops": replace(pack["spec"], allowed_aliases=("local_only", "other"), **changes)},
                requested_alias=alias,
                host_evidence=pack["host_evidence"],
                memory_meta={
                    "pack_sha256": pack["pack_sha256"],
                    "memory_revision": pack["memory_revision"],
                    "triage_input": TASK,
                    "deterministic_triage": {"state": "stalled", "next_owner": pack["scheduler_owner"]},
                    "include_explanation": False,
                    "no_autonomous_actions": True,
                },
            )

        first = submit(load_hq_ops_pack(self.pack))
        current = self.rotate()
        self.assertEqual(submit(current), {**first, "duplicate": True})
        with self.assertRaisesRegex(RuntimeError, "^idempotency_conflict$"):
            submit(current, task="Inspect different job")
        with self.assertRaisesRegex(RuntimeError, "^(authority|policy)_changed_before_replay$"):
            submit(current, execution_mode="enforced_subset", allowed_tools=("read_file",))
        with self.assertRaisesRegex(RuntimeError, "^(authority|policy)_changed_before_replay$"):
            submit(current, alias="other")
