import unittest

from sov_workflow.runtime import compute_sprint_autonomy_report


class ResumeScopeTests(unittest.TestCase):
    def report(self, *resumes):
        return compute_sprint_autonomy_report(
            sprint_id="target",
            stories=[{"id": "a"}, {"id": "b"}],
            resumes=list(resumes),
        )

    def test_foreign_resume_cannot_suppress_target(self):
        target = {"sprint_id": "target", "story_id": "a", "resume_key": "retry"}
        for foreign in ({"sprint_id": "other"}, {"story_id": "other"}):
            with self.subTest(foreign=foreign):
                report = self.report({**target, **foreign}, target)
                self.assertEqual(report["assisted_episode_count"], 1)
                self.assertEqual(report["assisted_episodes"][0]["resumes"], [target])

    def test_shared_key_counts_once_for_each_story(self):
        first = {"sprint_id": "target", "story_id": "a", "resume_key": "retry"}
        second = {**first, "story_id": "b"}
        report = self.report(first, second)
        self.assertEqual(report["assisted_episode_count"], 2)
        self.assertEqual(report["assisted_story_ids"], ["a", "b"])

    def test_same_story_replay_keeps_first_resume(self):
        first = {"sprint_id": "target", "story_id": "a", "resume_key": "retry"}
        report = self.report(first, {**first, "resume_key": " retry "})
        self.assertEqual(report["assisted_episode_count"], 1)
        self.assertEqual(report["assisted_episodes"][0]["resumes"], [first])

    def test_unkeyed_resumes_remain_distinct(self):
        event = {"sprint_id": "target", "story_id": "a"}
        resumes = [event, event, {**event, "resume_key": ""}, {**event, "resume_key": "  "}]
        report = self.report(*resumes)
        self.assertEqual(report["assisted_episode_count"], len(resumes))
        self.assertEqual([ep["resumes"] for ep in report["assisted_episodes"]], [[r] for r in resumes])
