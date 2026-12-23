"""Tests for forwarding durable DBOS workflow/step identity to author_fn for broker idempotency."""
from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from sov_workflow import qa_runner


class TestQaRunnerIdempotency(unittest.TestCase):
    def _invoke(self, wf_id: str | None, step_id: str | None, fn: Any) -> None:
        ctx = qa_runner.QARuntimeContext(
            owner="o", short="r", repo_slug="o/r", mirror_dir="m", push_url="u",
            enrolled={}, agent=MagicMock(), agile=MagicMock(), gh_builder=MagicMock(),
            select=None, require_bwrap=True, execution_mode="autonomous_sprint",
            author_fn=fn,
        )
        qa_runner.set_qa_runtime(ctx)
        with (
            patch.object(qa_runner.DBOS, "workflow_id", wf_id),
            patch.object(qa_runner.DBOS, "step_id", step_id),
        ):
            qa_runner.step_author_story.__wrapped__({"id": "5f37557c"}, None, "", "", "main", "", "", False, 2)

    def test_forwards_same_identity_on_replay_and_distinct_on_new_step_or_workflow(self) -> None:
        seen: list[dict[str, Any]] = []

        def _author(story, **kw):
            seen.append(dict(kw))
            return {"ok": True}

        self._invoke("qa_codex_1", "step_1", _author)
        self._invoke("qa_codex_1", "step_1", _author)
        self._invoke("qa_codex_1", "step_2", _author)
        self._invoke("qa_codex_2", "step_1", _author)

        self.assertEqual((seen[0]["operation_id"], seen[0]["step_id"]), (seen[1]["operation_id"], seen[1]["step_id"]))
        self.assertNotEqual(seen[0]["step_id"], seen[2]["step_id"])
        self.assertNotEqual(seen[0]["operation_id"], seen[3]["operation_id"])

    def test_compatible_with_legacy_author_fn_without_idempotency_kwargs(self) -> None:
        called = False

        def _legacy(
            story, *, repo_slug, mirror_dir, push_url, enrolled, agent, agile, gh,
            pr_number, select, require_bwrap, initial_feedback, max_rounds=2,
        ):
            nonlocal called
            called = True
            return {"ok": True}

        self._invoke("qa_codex_1", "step_1", _legacy)
        self.assertTrue(called)


if __name__ == "__main__":
    unittest.main()
