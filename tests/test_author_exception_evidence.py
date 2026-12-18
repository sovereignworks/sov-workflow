"""Exercise author accounting through DBOS and the runtime author callback."""
import json
import tempfile
import time
import unittest

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner

BRIEF = "private decision\nREAD-ONLY MEMORY\nprivate advisory"
USAGE = {"call_id": "call-1", "input_tokens": 17}


@DBOS.workflow()
def author_attempt(tel, attempt):
    story = {"id": "story-1"}
    if attempt == "repair":
        return qa_runner._run_repair_author(
            story, pr_number=7, feedback="", decision_brief=BRIEF,
            branch="repair/one", require_red_green=True, tel=tel,
        )
    return qa_runner._author_step_or_reuse(
        "QA", "sprint", story, sid=story["id"], attempt=attempt, open_pr=None,
        pr_number=None, feedback="", decision_brief=BRIEF, tel=tel,
    )


class AuthorEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(setattr, qa_runner, "_CTX", qa_runner._CTX)
        self.addCleanup(DBOS.destroy, destroy_registry=False)
        self.calls = []
        self.error = None
        self.tel = qa_runner.new_sprint_telemetry()
        qa_runner.set_qa_runtime(qa_runner.QARuntimeContext(
            repo_slug="org/repo", mirror_dir=folder.name, push_url="", enrolled={},
            agent=None, agile=None, gh_builder=None, author_fn=self.author,
        ))
        DBOS.destroy(destroy_registry=False)
        DBOS(config=DBOSConfig(
            name="author-evidence", system_database_url=f"sqlite:///{folder.name}/dbos.sqlite",
        ))
        DBOS.launch()

    def author(self, story, **kwargs):
        self.calls.append(kwargs["decision_brief"])
        if self.error:
            time.sleep(0.002)  # Exceed the phase timer's four-decimal rounding.
            raise self.error
        return {"ok": True, "pr_number": 7, "rounds": 3, "usage": [USAGE]}

    def test_exceptions_retain_evidence_without_confirming_calls(self):
        errors = [
            (2, PermissionError("protected_path_forbidden:complexipy-snapshot.json")),
            ("repair", RuntimeError(BRIEF)),
        ]
        for count, (attempt, error) in enumerate(errors, 1):
            with self.subTest(attempt=attempt):
                self.error = error
                before = self.tel["phase_timings_s"]["coding"]
                with self.assertRaises(type(error)) as caught:
                    author_attempt(self.tel, attempt)
                self.assertIs(caught.exception, error)
                self.assertEqual(self.calls, [BRIEF] * count)
                self.assertGreater(self.tel["phase_timings_s"]["coding"], before)
                self.assertEqual(self.tel["model_calls"]["author"], 0)
                self.assertEqual(self.tel["unknown_author_calls"], count)
                self.assertEqual(self.tel["usage"], [])
                entries = self.tel["author_attempt_exceptions"]
                self.assertEqual(len(entries), count)
                entry = entries[-1]
                self.assertIsInstance(entry["duration_s"], float)
                self.assertGreater(entry["duration_s"], 0)
                self.assertEqual(entry, {
                    "story_id": "story-1", "attempt": attempt, "outcome": "exception",
                    "error_type": type(error).__name__, "duration_s": entry["duration_s"],
                    "provider_call_count": "unknown",
                })
                serialized = json.dumps(self.tel)
                for secret in ("private decision", "private advisory", "complexipy-snapshot.json"):
                    self.assertNotIn(secret, serialized)

    def test_confirmed_rounds_and_usage_survive_repair_exception(self):
        result = author_attempt(self.tel, 1)
        self.assertEqual(result[2], 7)
        self.assertEqual(self.tel["model_calls"]["author"], 3)
        self.assertEqual(self.tel["usage"], [{"stage": "author", **USAGE}])
        self.assertNotIn("author_attempt_exceptions", self.tel)
        self.assertNotIn("unknown_author_calls", self.tel)
        self.error = RuntimeError("repair failed")
        with self.assertRaises(RuntimeError):
            author_attempt(self.tel, "repair")
        self.assertEqual(self.tel["model_calls"]["author"], 3)
        self.assertEqual(self.tel["usage"], [{"stage": "author", **USAGE}])
        self.assertEqual(self.tel["unknown_author_calls"], 1)
