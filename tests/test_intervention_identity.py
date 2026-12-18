"""Intervention attribution through the Agile history and autonomy report boundary."""

import json
import tempfile
import unittest
from pathlib import Path

from sov_workflow.runtime import build_sprint_autonomy_from_agile
from tests.test_phase3_restart_and_pinning import _FileAgile


class InterventionIdentityTests(unittest.TestCase):
    def reported_resume(self, summary: str) -> dict:
        stories = [{"id": "assisted"}, {"id": "other"}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            path.write_text('{"evidence": {}, "reviews": [], "deliveries": []}', encoding="utf-8")
            agile = _FileAgile(path)
            agile.rpc("record_evidence", story_id="assisted", kind="intervention", summary=summary)
            report = build_sprint_autonomy_from_agile(agile, "current", stories)

        self.assertEqual(report["assisted_story_ids"], ["assisted"])
        self.assertEqual(report["assisted_episode_count"], 1)
        self.assertEqual(report["autonomy_status"], "assisted")
        self.assertEqual(report["accounting_status"], "complete")
        episode, = report["assisted_episodes"]
        resume, = episode["resumes"]
        self.assertEqual(resume["story_id"], "assisted")
        self.assertEqual(resume["sprint_id"], "current")
        return resume

    def test_summary_ids_cannot_redirect_or_hide_assistance(self) -> None:
        for ids in (
            {"story_id": "other"},
            {"sprint_id": "foreign"},
            {"story_id": "other", "sprint_id": "foreign"},
            {"story_id": "", "sprint_id": ""},
            {"story_id": " ", "sprint_id": None},
            {"sprint_id": " "},
            {"story_id": "assisted", "sprint_id": "current"},
            {},
        ):
            with self.subTest(ids=ids):
                metadata = {"resume_key": "rk-42", "ts": "2026-12-14T01:00:00Z", "details": {"reason": "retry"}}
                resume = self.reported_resume(json.dumps({**ids, **metadata}))
                self.assertEqual({key: resume[key] for key in metadata}, metadata)

    def test_unstructured_summaries_retain_text(self) -> None:
        for raw in ('{"story_id":', "operator resumed", "", '[{"story_id":"other"}]'):
            with self.subTest(raw=raw):
                self.assertEqual(self.reported_resume(raw)["summary"], raw)

    def test_excessively_nested_malformed_summary_keeps_assistance(self) -> None:
        raw = '{"story_id":"other","details":' + "[" * 10_000
        self.assertEqual(self.reported_resume(raw)["summary"], raw[:200])
