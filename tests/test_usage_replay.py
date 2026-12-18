import unittest

from sov_workflow.runtime import collect_stage_usage, new_sprint_telemetry


class UsageReplayTests(unittest.TestCase):
    def test_replayed_batch_is_counted_once(self):
        tel = new_sprint_telemetry()
        items = [{"call_id": "a", "input_tokens": 12, "output_tokens": 3}]
        collect_stage_usage(tel, stage="author", items=items)
        collect_stage_usage(tel, stage="author", items=items)
        self.assertEqual(tel["usage"], [{"stage": "author", "call_id": "a", "input_tokens": 12, "output_tokens": 3}])

    def test_first_record_wins_within_batch(self):
        tel = {}
        first = {"call_id": "a", "model": "first", "output_tokens": 0}
        collect_stage_usage(tel, stage="review", items=[first, {"call_id": "a", "model": "later", "output_tokens": 9}])
        self.assertEqual(tel["usage"], [{"stage": "review", **first}])

    def test_distinct_stages_and_calls_preserve_order(self):
        tel = {}
        collect_stage_usage(tel, stage="author", items=[{"call_id": "a"}])
        collect_stage_usage(tel, stage="review", items=[{"call_id": "a"}, {"call_id": "b"}])
        self.assertEqual(tel["usage"], [
            {"stage": "author", "call_id": "a"},
            {"stage": "review", "call_id": "a"},
            {"stage": "review", "call_id": "b"},
        ])

    def test_architect_reviews_can_reuse_call_ids_after_story_completion(self):
        tel = new_sprint_telemetry("architect_direct")
        for completed, tokens in enumerate((10, 20)):
            tel["autonomous_completions"] = completed
            for count in (tokens, 99):
                collect_stage_usage(tel, stage="review", items=[{"call_id": "seat", "input_tokens": count}])
        self.assertEqual([entry["input_tokens"] for entry in tel["usage"]], [10, 20])

    def test_unkeyed_records_and_zero_counts_survive_replay(self):
        tel = {}
        items = [{"input_tokens": 0}, {"call_id": "", "output_tokens": 0}, {"call_id": "  ", "cache_read_tokens": 0}]
        for _ in range(2):
            collect_stage_usage(tel, stage="author", items=items)
        self.assertEqual(tel["usage"], [{"stage": "author", **item} for item in items] * 2)

    def test_existing_telemetry_and_usage_fields(self):
        prior = {"stage": "review", "call_id": "a", "legacy": True}
        usage = [{"model": "legacy"}, prior]
        tel = {"usage": usage, "model_calls": {"review": 2}}
        collect_stage_usage(tel, stage="review", items=None)
        new = {"call_id": "b", "family": "f", "lane_key": "lane", "cache_read_tokens": 0}
        collect_stage_usage(tel, stage="review", items=[
            {"call_id": "a", "input_tokens": 7}, {}, {"model": None}, {**new, "verdict": "APPROVE"},
        ])
        self.assertIs(tel["usage"], usage)
        self.assertEqual(tel, {
            "usage": [{"model": "legacy"}, prior, {"stage": "review", **new}],
            "model_calls": {"review": 2},
        })
