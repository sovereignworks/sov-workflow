"""OP0 synthetic tests: isolated household durability, crash recovery, upgrade safety, and missed-run detection."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sov_workflow.household_runtime import (
    DEFAULT_HOUSEHOLD_SCHEMA,
    HOUSEHOLD_QUEUE_NAME,
    ExpectedOccurrence,
    FileHouseholdStore,
    FileIdempotentInbox,
    build_redacted_health,
    detect_missed_runs,
    execute_occurrence,
    reconcile_overdue_jobs,
    register_expected_occurrence,
    validate_household_isolation,
)


class TestHouseholdRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.store = FileHouseholdStore(self.td / "household_state")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_isolation_rejects_factory_schemas_and_queues(self) -> None:
        self.assertEqual(
            validate_household_isolation(DEFAULT_HOUSEHOLD_SCHEMA, HOUSEHOLD_QUEUE_NAME),
            (DEFAULT_HOUSEHOLD_SCHEMA, HOUSEHOLD_QUEUE_NAME),
        )
        for bad_schema in ("dbos_qa", "dbos_factory", "dbos_sov_control", "public", "wf_qa_abc", "dbos_qa_x"):
            with self.assertRaises(ValueError):
                validate_household_isolation(bad_schema, HOUSEHOLD_QUEUE_NAME)
        for bad_queue in ("qa_sprints", "qa_sprints_abc", "council_models", "callable_roles", ""):
            with self.assertRaises(ValueError):
                validate_household_isolation(DEFAULT_HOUSEHOLD_SCHEMA, bad_queue)

    def test_reminder_and_sync_survive_crash_before_and_after_receipt_without_repeat_effect(self) -> None:
        rem = ExpectedOccurrence(
            occurrence_id="occ-rem-1", kind="reminder", due_at="2026-12-19T10:00:00Z",
            source_revision="rev-1", meta={"private_note": "MUST_NOT_LEAK_TO_HEALTH"},
        )
        sync = ExpectedOccurrence(
            occurrence_id="occ-sync-1", kind="sync", due_at="2026-12-19T10:05:00Z",
            source_revision="rev-1", meta={"account": "SECRET_ACCT_123"},
        )
        register_expected_occurrence(self.store, rem)
        register_expected_occurrence(self.store, sync)
        # Re-registering same revision is idempotent.
        register_expected_occurrence(self.store, rem)

        effects: list[str] = []
        inbox_path = self.td / "household_state" / "inbox.json"
        inbox1 = FileIdempotentInbox(inbox_path)

        # 1. Crash BEFORE receipt persistence on reminder using persisted idempotent inbox:
        # reopen store + inbox, reconcile, and retry -> STRICTLY ONE observable effect.
        with self.assertRaisesRegex(RuntimeError, "simulated_crash_before_receipt"):
            execute_occurrence(
                self.store, "occ-rem-1",
                inbox=inbox1,
                effect_fn=lambda e: effects.append(f"rem:{e['effect_id']}"),
                now_utc="2026-12-19T10:01:00Z",
                simulate_crash_before_receipt=True,
            )
        reopened = FileHouseholdStore(self.td / "household_state")
        inbox2 = FileIdempotentInbox(inbox_path)
        rec_after_crash1 = reconcile_overdue_jobs(
            reopened, now_utc="2026-12-19T10:10:00Z", runtime_version="2",
            reconcile_effect_fn=lambda eid: "delivered" if inbox2.has_delivered(eid) else "unknown",
        )
        self.assertTrue(rec_after_crash1["upgraded"])
        self.assertEqual(rec_after_crash1["completed_from_receipt"], ["occ-rem-1"])
        self.assertEqual(rec_after_crash1["requeued"], ["occ-sync-1"])
        res_rem = execute_occurrence(
            reopened, "occ-rem-1",
            inbox=inbox2,
            effect_fn=lambda e: effects.append(f"rem_dup:{e['effect_id']}"),
            now_utc="2026-12-19T10:11:00Z",
        )
        self.assertTrue(res_rem["deduplicated"])
        self.assertEqual(len([e for e in effects if e.startswith("rem:")]), 1)
        self.assertEqual([e for e in effects if e.startswith("rem_dup:")], [])
        self.assertEqual(len(inbox2.load()), 1)

        # 2. Crash AFTER receipt persistence on sync: reopen sees receipt and NEVER repeats effect.
        with self.assertRaisesRegex(RuntimeError, "simulated_crash_after_receipt"):
            execute_occurrence(
                reopened, "occ-sync-1",
                inbox=inbox2,
                effect_fn=lambda e: effects.append(f"sync:{e['effect_id']}"),
                now_utc="2026-12-19T10:12:00Z",
                simulate_crash_after_receipt=True,
            )
        reopened2 = FileHouseholdStore(self.td / "household_state")
        rec_after_crash2 = reconcile_overdue_jobs(reopened2, now_utc="2026-12-19T10:15:00Z", runtime_version="3")
        self.assertEqual(rec_after_crash2["completed_from_receipt"], ["occ-sync-1"])
        self.assertEqual(rec_after_crash2["requeued"], [])
        res_sync_replay = execute_occurrence(
            reopened2, "occ-sync-1",
            inbox=inbox2,
            effect_fn=lambda e: effects.append(f"sync_repeat:{e['effect_id']}"),
            now_utc="2026-12-19T10:16:00Z",
        )
        self.assertTrue(res_sync_replay["deduplicated"])
        self.assertEqual(len([e for e in effects if e.startswith("sync:")]), 1)
        self.assertEqual([e for e in effects if e.startswith("sync_repeat:")], [])

        # 3. Redacted health emits counts only — zero private notes or account secrets.
        health = build_redacted_health(reopened2, now_utc="2026-12-19T10:16:00Z")
        self.assertTrue(health["ok"])
        self.assertEqual((health["completed_count"], health["overdue_count"], health["deduplicated_count"]), (2, 0, 2))
        blob = json.dumps(health)
        self.assertNotIn("MUST_NOT_LEAK_TO_HEALTH", blob)
        self.assertNotIn("SECRET_ACCT_123", blob)

    def test_crash_before_receipt_without_inbox_enters_reconciliation_hold(self) -> None:
        occ = ExpectedOccurrence(occurrence_id="occ-unk", kind="reminder", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        register_expected_occurrence(self.store, occ)
        fired: list[str] = []
        with self.assertRaisesRegex(RuntimeError, "simulated_crash_before_receipt"):
            execute_occurrence(self.store, "occ-unk", effect_fn=lambda e: fired.append(e["effect_id"]), now_utc="2026-12-19T10:01:00Z", simulate_crash_before_receipt=True)
        reopened = FileHouseholdStore(self.td / "household_state")
        rec = reconcile_overdue_jobs(reopened, now_utc="2026-12-19T10:05:00Z", runtime_version="2")
        self.assertEqual(rec["held_unknown_effect"], ["occ-unk"])
        self.assertEqual(rec["requeued"], [])
        res = execute_occurrence(reopened, "occ-unk", effect_fn=lambda e: fired.append("DUP"), now_utc="2026-12-19T10:06:00Z")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "reconciliation_hold")
        self.assertEqual(len(fired), 1)

    def test_r1_reconcile_persists_receipt_failed_effect_retries_and_concurrent_registration_preserved(self) -> None:
        # 1. Reconcile confirming "delivered" persists receipt so subsequent execution never repeats.
        occ = ExpectedOccurrence(occurrence_id="occ-rec", kind="reminder", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        register_expected_occurrence(self.store, occ)
        fired: list[str] = []
        with self.assertRaisesRegex(RuntimeError, "simulated_crash_before_receipt"):
            execute_occurrence(self.store, "occ-rec", effect_fn=lambda e: fired.append(e["effect_id"]), now_utc="2026-12-19T10:01:00Z", simulate_crash_before_receipt=True)
        rec = reconcile_overdue_jobs(self.store, now_utc="2026-12-19T10:05:00Z", runtime_version="2", reconcile_effect_fn=lambda _eid: "delivered")
        self.assertEqual(rec["completed_from_receipt"], ["occ-rec"])
        self.assertIn(occ.effect_id, self.store.load_receipts())
        replay = execute_occurrence(self.store, "occ-rec", effect_fn=lambda e: fired.append("DUP"), now_utc="2026-12-19T10:06:00Z")
        self.assertTrue(replay["deduplicated"])
        self.assertEqual(len(fired), 1)

        # 2. Failed effect callback does not poison inbox, so clean retry runs once.
        occ2 = ExpectedOccurrence(occurrence_id="occ-fail", kind="sync", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        register_expected_occurrence(self.store, occ2)
        inbox = FileIdempotentInbox(self.td / "household_state" / "retry_inbox.json")
        with self.assertRaises(ValueError):
            execute_occurrence(self.store, "occ-fail", inbox=inbox, effect_fn=lambda _e: (_ for _ in ()).throw(ValueError("boom")), now_utc="2026-12-19T10:01:00Z")
        self.assertFalse(inbox.has_delivered(occ2.effect_id))
        retried: list[str] = []
        ok_res = execute_occurrence(self.store, "occ-fail", inbox=inbox, effect_fn=lambda e: retried.append(e["effect_id"]), reconcile_effect_fn=lambda _eid: "not_delivered", now_utc="2026-12-19T10:02:00Z")
        self.assertTrue(ok_res["ok"] and not ok_res["deduplicated"])
        self.assertEqual(len(retried), 1)

        # 3. Registering occurrence B inside A's callback is preserved on A's final state save.
        occ_a = ExpectedOccurrence(occurrence_id="occ-a", kind="reminder", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        occ_b = ExpectedOccurrence(occurrence_id="occ-b", kind="sync", due_at="2026-12-19T11:00:00Z", source_revision="r1")
        register_expected_occurrence(self.store, occ_a)
        execute_occurrence(self.store, "occ-a", effect_fn=lambda _e: register_expected_occurrence(self.store, occ_b), now_utc="2026-12-19T10:03:00Z")
        self.assertIn("occ-b", self.store.load_state()["occurrences"])

    def test_r2_concurrent_lock_and_replacement_revision_preserved(self) -> None:
        import threading

        # 1. Controlled interleaving: thread registering B cannot be erased by A's completion write.
        occ_a = ExpectedOccurrence(occurrence_id="occ-int-a", kind="reminder", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        occ_b = ExpectedOccurrence(occurrence_id="occ-int-b", kind="sync", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        register_expected_occurrence(self.store, occ_a)
        orig_save = self.store.save_state
        entered = threading.Event()
        release = threading.Event()
        paused = {"done": False}

        def gated_save(payload: dict) -> None:
            if not paused["done"] and payload["occurrences"].get("occ-int-a", {}).get("status") == "completed":
                paused["done"] = True
                entered.set()
                release.wait(timeout=5.0)
            orig_save(payload)

        self.store.save_state = gated_save  # type: ignore[method-assign]
        t_a = threading.Thread(target=lambda: execute_occurrence(self.store, "occ-int-a", effect_fn=lambda _e: None, now_utc="2026-12-19T10:01:00Z"))
        t_a.start()
        self.assertTrue(entered.wait(timeout=5.0))
        reg_done = threading.Event()
        t_b = threading.Thread(target=lambda: (register_expected_occurrence(self.store, occ_b), reg_done.set()))
        t_b.start()
        # B waits on state_lock instead of racing between A's reload and save.
        self.assertFalse(reg_done.wait(timeout=0.05))
        release.set()
        t_a.join(timeout=5.0)
        t_b.join(timeout=5.0)
        self.store.save_state = orig_save  # type: ignore[method-assign]
        self.assertEqual(set(self.store.load_state()["occurrences"].keys()), {"occ-int-a", "occ-int-b"})

        # 2. Callback registering replacement revision (rev-2) inside rev-1's callback is NEVER marked completed.
        r1 = ExpectedOccurrence(occurrence_id="occ-rev", kind="reminder", due_at="2026-12-19T10:00:00Z", source_revision="r1")
        r2 = ExpectedOccurrence(occurrence_id="occ-rev", kind="reminder", due_at="2026-12-19T10:00:00Z", source_revision="r2")
        register_expected_occurrence(self.store, r1)
        execute_occurrence(self.store, "occ-rev", effect_fn=lambda _e: register_expected_occurrence(self.store, r2), now_utc="2026-12-19T10:02:00Z")
        cur_r2 = self.store.load_state()["occurrences"]["occ-rev"]
        self.assertEqual((cur_r2["source_revision"], cur_r2["status"], cur_r2["attempt_count"]), ("r2", "expected", 0))
        self.assertIn(r1.effect_id, self.store.load_receipts())
        self.assertNotIn(r2.effect_id, self.store.load_receipts())
        rec = reconcile_overdue_jobs(self.store, now_utc="2026-12-19T10:05:00Z", runtime_version="2")
        self.assertIn("occ-rev", rec["requeued"])

    def test_upgrade_preserves_future_queued_work_and_independent_missed_run_detector(self) -> None:
        future_occ = ExpectedOccurrence(
            occurrence_id="occ-future", kind="reminder", due_at="2026-12-19T15:00:00Z", source_revision="r1",
        )
        overdue_occ = ExpectedOccurrence(
            occurrence_id="occ-late", kind="sync", due_at="2026-12-19T10:00:00Z", source_revision="r1",
        )
        register_expected_occurrence(self.store, future_occ)
        register_expected_occurrence(self.store, overdue_occ)
        reconcile_overdue_jobs(self.store, now_utc="2026-12-19T10:01:00Z", runtime_version="2")
        st = self.store.load_state()
        self.assertEqual(st["occurrences"]["occ-future"]["runtime_version"], "2")
        self.assertTrue(st["occurrences"]["occ-future"]["reconciled_after_upgrade"])
        self.assertNotEqual(st["occurrences"]["occ-future"]["status"], "cancelled")

        # Independent detector flags both missed overdue occurrence and stale worker heartbeat.
        det = detect_missed_runs(self.store.state_dir, now_utc="2026-12-19T10:30:00Z", grace_s=300.0, heartbeat_max_age_s=600.0)
        self.assertFalse(det["ok"])
        self.assertTrue(det["worker_heartbeat_stale"])
        self.assertEqual([m["occurrence_id"] for m in det["missed_occurrences"]], ["occ-late"])

        # Missing snapshot directory fails closed.
        missing = detect_missed_runs(self.td / "does_not_exist", now_utc="2026-12-19T10:30:00Z")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason"], "snapshot_missing")


if __name__ == "__main__":
    unittest.main()
