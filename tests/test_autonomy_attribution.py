"""Recovery attribution through the sprint report and durable QA steps."""
import json
import tempfile
import unittest
from pathlib import Path

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner
from sov_workflow.runtime import compute_sprint_autonomy_report
from tests.test_phase3_restart_and_pinning import _FileAgile

STORIES = [{"id": "first", "status": "verified"}, {"id": "last", "status": "done"}]


class RecoveryReportTests(unittest.TestCase):
    def report(self, **events):
        return compute_sprint_autonomy_report(sprint_id="sprint", stories=STORIES, **events)

    def test_replay_by_each_identifier_keeps_first_record(self):
        for field in ("call_id", "episode_id", "resume_key"):
            with self.subTest(field=field):
                first = {"story_id": "first", field: "retry"}
                replay = {**first, field: " retry ", "ts": "later"}
                report = self.report(resumes=[first, replay])
                self.assertEqual(report["assisted_episode_count"], 1)
                self.assertEqual(report["assisted_episodes"][0]["resumes"], [first])
                self.assertEqual(report["accounting_status"], "complete")

    def test_pause_bridges_repair_and_resume_across_replays(self):
        repair = {"story_id": "first", "episode_id": "e1", "pr_number": 7}
        pause = {"story_id": "first", "episode_id": "e1", "call_id": "c1"}
        resume = {"story_id": "first", "call_id": "c1", "resume_key": "r1"}
        report = self.report(
            pauses=[pause, pause], repair_prs=[repair], external_prs=[repair],
            resumes=[resume, {"story_id": "first", "resume_key": "r1"}],
        )
        self.assertEqual(report["assisted_episode_count"], 1)
        episode, = report["assisted_episodes"]
        self.assertEqual(episode["kind"], "repair_and_resume")
        self.assertEqual(episode["pauses"], [pause])
        self.assertEqual(episode["repair_prs"], [repair])
        self.assertEqual(episode["resumes"], [resume])
        self.assertEqual(report["assisted_story_ids"], ["first"])
        self.assertEqual(report["outcomes"]["acceptance_verified"], 2)
        self.assertEqual(report["autonomy_status"], "assisted")

    def test_distinct_episodes_are_not_paired_by_proximity(self):
        report = self.report(
            repair_prs=[{"story_id": "first", "episode_id": "one"}],
            resumes=[{"story_id": "first", "episode_id": "two"}],
        )
        self.assertEqual(report["assisted_episode_count"], 2)

    def test_unknown_accounting_preserves_confirmed_assistance(self):
        known = {"story_id": "first", "episode_id": "one"}
        for events in (
            {"accounting_incomplete": True},
            {"pauses": [{"story_id": "last"}]},
            {"pauses": [{"story_id": "first", "episode_id": "two"}]},
            {"pauses": [{"sprint_id": "sprint"}]},
            {"resumes": [{"story_id": "first", "resume_key": " "}]},
            {"repair_prs": [{"story_id": "last"}]},
        ):
            with self.subTest(events=events):
                report = self.report(**events)
                self.assertEqual(report["accounting_status"], "unknown")
                self.assertEqual(report["autonomy_status"], "unknown")
                if not report["assisted_episode_count"]:
                    self.assertIsNone(report["is_assisted_sprint"])
                mixed = self.report(**{**events, "resumes": [known, *events.get("resumes", [])]})
                self.assertEqual(mixed["accounting_status"], "unknown")
                self.assertEqual(mixed["autonomy_status"], "unknown")
                self.assertIs(mixed["is_assisted_sprint"], True)


@DBOS.workflow()
def finalize_after_success(telemetry):
    run = qa_runner._SprintRun("QA", "sprint", 1, False, False)
    run.tel.update(telemetry)
    run.stories[-1]["status"] = "verified"
    run._complete("last", recovered=False)
    return run._finalize_autonomy(), run.tel


class SprintFinalizationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(setattr, qa_runner, "_CTX", qa_runner._CTX)
        self.addCleanup(DBOS.destroy, destroy_registry=False)
        path = Path(folder.name) / "agile.json"
        stories = [STORIES[0], {"id": "last", "status": "ready"}]
        path.write_text(json.dumps({"stories": stories, "evidence": {}, "reviews": [], "deliveries": []}))
        self.agile = _FileAgile(path)
        qa_runner.set_qa_runtime(qa_runner.QARuntimeContext(program_code="QA", agile=self.agile))
        DBOS.destroy(destroy_registry=False)
        DBOS(config=DBOSConfig(name="attribution", system_database_url=f"sqlite:///{folder.name}/dbos.sqlite"))
        DBOS.launch()

    def test_operator_counters_survive_later_clean_completion(self):
        for counter in ("neon_interventions", "human_interventions"):
            with self.subTest(counter=counter):
                report, tel = finalize_after_success({counter: 3})
                self.assertEqual(tel[counter], 3)
                self.assertEqual(tel["autonomous_completions"], 1)
                self.assertEqual(report["assisted_episode_count"], 0)
                self.assertEqual(report["autonomy_status"], "assisted")
                self.assertIs(report["is_assisted_sprint"], True)

    def test_history_replay_and_unknown_calls_preserve_assistance(self):
        for _ in range(2):
            self.agile.rpc("record_evidence", story_id="first", kind="intervention", summary='{"call_id":"retry"}')
        for count in (0, 3):
            report, tel = finalize_after_success({"author_call_accounting": "unknown", "human_interventions": count})
            self.assertEqual(tel["human_interventions"], max(count, 1))
            self.assertEqual(report["assisted_episode_count"], 1)
            self.assertEqual(report["accounting_status"], "unknown")
            self.assertEqual(report["autonomy_status"], "assisted")
            self.assertIs(report["is_assisted_sprint"], True)

    def test_intervention_without_identity_retains_unknown_accounting(self):
        self.agile.rpc("record_evidence", story_id="first", kind="intervention", summary='{"actor":"operator"}')
        report, tel = finalize_after_success({})
        self.assertEqual(report["accounting_status"], "unknown")
        self.assertEqual(report["autonomy_status"], "assisted")
        self.assertEqual(tel["human_interventions"], 1)

    def test_unknown_author_evidence_with_zero_calls(self):
        for evidence in (
            {"author_call_accounting": "unknown"},
            {"author_attempt_exceptions": [{"story_id": "first", "attempt": 1}]},
            {"unknown_author_calls": 1},
        ):
            with self.subTest(evidence=evidence):
                report, tel = finalize_after_success(evidence)
                self.assertEqual(tel["model_calls"]["author"], 0)
                self.assertEqual(report["accounting_status"], "unknown")
                self.assertEqual(report["autonomy_status"], "unknown")
                self.assertIsNone(report["is_assisted_sprint"])

    def test_clean_sprint(self):
        report, tel = finalize_after_success({"unknown_author_calls": 0, "author_attempt_exceptions": []})
        self.assertEqual(tel["human_interventions"], 0)
        self.assertEqual(report["accounting_status"], "complete")
        self.assertEqual(report["autonomy_status"], "autonomous")
        self.assertIs(report["is_assisted_sprint"], False)
