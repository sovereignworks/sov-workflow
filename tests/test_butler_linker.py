"""OP1 synthetic tests: rules-first opaque event-to-Matter linking with zero guessed closures/dates."""
from __future__ import annotations

import unittest

from sov_workflow.butler_linker import DeltaEvent, LinkerState, MatterRef, link_delta_events


class TestButlerLinker(unittest.TestCase):
    def setUp(self) -> None:
        self.now = "2026-12-19T18:00:00Z"
        self.fresh = "2026-12-19T17:50:00Z"
        self.stale = "2026-12-19T12:00:00Z"
        self.matters = [
            MatterRef(matter_id="M-101", sender_keys=("sender:insurer",), thread_keys=("thr:101",), event_keys=("appt:dentist", "txn:9001")),
            MatterRef(matter_id="M-202", sender_keys=("sender:insurer",), thread_keys=("thr:202",)),
            MatterRef(matter_id="M-303", sender_keys=("sender:contractor",), event_keys=("appt:roof",)),
        ]

    def test_replays_duplicates_reschedule_cancel_pending_to_posted_stale_and_ambiguous_sender(self) -> None:
        events = [
            # 1. Unique thread match + exact duplicate replay.
            DeltaEvent(evidence_id="ev-1", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:00:00Z", freshness_at=self.fresh, thread_key="thr:101", real_date="2026-12-22"),
            DeltaEvent(evidence_id="ev-1", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:00:00Z", freshness_at=self.fresh, thread_key="thr:101", real_date="2026-12-22"),
            # 2. Appointment created, rescheduled, then cancelled (never guesses closure!).
            DeltaEvent(evidence_id="ev-a1", event_kind="calendar", source_feed="cal", occurred_at="2026-12-19T17:05:00Z", freshness_at=self.fresh, status="new", appointment_key="appt:roof", real_date="2026-12-23"),
            DeltaEvent(evidence_id="ev-a2", event_kind="calendar", source_feed="cal", occurred_at="2026-12-19T17:10:00Z", freshness_at=self.fresh, status="updated", appointment_key="appt:roof", real_date="2026-12-28"),
            DeltaEvent(evidence_id="ev-a3", event_kind="calendar", source_feed="cal", occurred_at="2026-12-19T17:15:00Z", freshness_at=self.fresh, status="cancelled", appointment_key="appt:roof", real_date=None),
            # 3. Pending -> posted transaction (single Matter link, supersedes pending ID, no double event).
            DeltaEvent(evidence_id="ev-t1", event_kind="transaction", source_feed="bank", occurred_at="2026-12-19T16:00:00Z", freshness_at=self.fresh, status="pending", txn_key="txn:9001", real_date="2026-12-19"),
            DeltaEvent(evidence_id="ev-t2", event_kind="transaction", source_feed="bank", occurred_at="2026-12-19T17:20:00Z", freshness_at=self.fresh, status="posted", txn_key="txn:9001", real_date="2026-12-19"),
            # 4. Stale feed event without unique match stays visible as needs_review.
            DeltaEvent(evidence_id="ev-stale", event_kind="email", source_feed="mail", occurred_at="2026-12-19T11:00:00Z", freshness_at=self.stale, noise_tag=True),
            # 5. Ambiguous sender matching two Matters stays visible as needs_review.
            DeltaEvent(evidence_id="ev-amb", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:30:00Z", freshness_at=self.fresh, sender_key="sender:insurer"),
            # 6. Noise event (fresh, unmatched, tagged noise).
            DeltaEvent(evidence_id="ev-noise", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:35:00Z", freshness_at=self.fresh, noise_tag=True),
            # 7. Brand new event with no date -> proposes new_matter with real_date=None (never invented!).
            DeltaEvent(evidence_id="ev-new", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:40:00Z", freshness_at=self.fresh, sender_key="sender:new-vendor", real_date=None),
        ]
        props = {p.evidence_id if not p.deduplicated else f"{p.evidence_id}#dup": p for p in link_delta_events(events, self.matters, now_utc=self.now, feed_max_age_s=3600.0)}

        self.assertEqual((props["ev-1"].action, props["ev-1"].target_matter_id), ("link_existing", "M-101"))
        self.assertTrue(props["ev-1#dup"].deduplicated)

        self.assertEqual((props["ev-a1"].target_matter_id, props["ev-a1"].real_date), ("M-303", "2026-12-23"))
        self.assertEqual((props["ev-a2"].supersedes_evidence_id, props["ev-a2"].real_date), ("ev-a1", "2026-12-28"))
        self.assertIn("appointment_updated", props["ev-a2"].reasons)
        self.assertEqual(props["ev-a3"].supersedes_evidence_id, "ev-a2")
        self.assertIn("appointment_cancelled", props["ev-a3"].reasons)
        self.assertFalse(props["ev-a3"].guessed_closure)

        self.assertEqual((props["ev-t1"].action, props["ev-t1"].target_matter_id), ("link_existing", "M-101"))
        self.assertEqual((props["ev-t2"].action, props["ev-t2"].target_matter_id, props["ev-t2"].supersedes_evidence_id), ("link_existing", "M-101", "ev-t1"))
        self.assertIn("pending_to_posted", props["ev-t2"].reasons)

        self.assertEqual(props["ev-stale"].action, "needs_review")
        self.assertTrue(props["ev-stale"].stale_feed)

        self.assertEqual(props["ev-amb"].action, "needs_review")
        self.assertIsNone(props["ev-amb"].target_matter_id)
        self.assertEqual(props["ev-amb"].candidate_matter_ids, ["M-101", "M-202"])
        self.assertIn("multiple_matter_matches", props["ev-amb"].reasons)

        self.assertEqual(props["ev-noise"].action, "noise")
        self.assertEqual((props["ev-new"].action, props["ev-new"].real_date), ("new_matter", None))
        for p in props.values():
            self.assertFalse(p.autonomous_write)
            self.assertFalse(p.guessed_closure)

    def test_unmatched_appointment_cancelled_across_separate_syncs_clears_date(self) -> None:
        state = LinkerState()
        sync1 = link_delta_events(
            [DeltaEvent(evidence_id="ev-u1", event_kind="calendar", source_feed="cal", occurred_at="2026-12-19T17:00:00Z", freshness_at=self.fresh, status="new", appointment_key="appt:new-1", real_date="2026-12-23")],
            self.matters, now_utc=self.now, state=state,
        )
        self.assertEqual((sync1[0].action, sync1[0].real_date), ("new_matter", "2026-12-23"))
        sync2 = link_delta_events(
            [DeltaEvent(evidence_id="ev-u2", event_kind="calendar", source_feed="cal", occurred_at="2026-12-19T17:20:00Z", freshness_at=self.fresh, status="cancelled", appointment_key="appt:new-1", real_date=None)],
            self.matters, now_utc=self.now, state=state,
        )
        p2 = sync2[0]
        self.assertEqual(p2.action, "superseded_cancelled")
        self.assertEqual(p2.supersedes_evidence_id, "ev-u1")
        self.assertIsNone(p2.real_date)
        self.assertFalse(p2.guessed_closure)
        self.assertFalse(p2.autonomous_write)
        self.assertIn("appointment_cancelled_supersedes_pending", p2.reasons)

    def test_distinct_emails_in_same_thread_and_unmatched_fresh_cancel(self) -> None:
        m = [MatterRef(matter_id="M-A"), MatterRef(matter_id="M-B")]
        emails = [
            DeltaEvent(evidence_id="ev-A", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:00:00Z", freshness_at=self.fresh, thread_key="thr:shared", matter_hints=("M-A",), real_date="2026-12-21"),
            DeltaEvent(evidence_id="ev-B", event_kind="email", source_feed="mail", occurred_at="2026-12-19T17:00:00Z", freshness_at=self.fresh, thread_key="thr:shared", matter_hints=("M-B",), real_date="2026-12-21"),
        ]
        res = link_delta_events(emails, m, now_utc=self.now)
        self.assertEqual([(p.evidence_id, p.target_matter_id, p.deduplicated) for p in res], [("ev-A", "M-A", False), ("ev-B", "M-B", False)])

        cancel_only = link_delta_events(
            [DeltaEvent(evidence_id="ev-co", event_kind="calendar", source_feed="cal", occurred_at="2026-12-19T17:00:00Z", freshness_at=self.fresh, status="cancelled", appointment_key="appt:orphan", real_date="2026-12-25")],
            m, now_utc=self.now,
        )
        self.assertEqual((cancel_only[0].action, cancel_only[0].real_date, cancel_only[0].guessed_closure), ("superseded_cancelled", None, False))


if __name__ == "__main__":
    unittest.main()
