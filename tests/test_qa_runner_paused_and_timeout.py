"""Tests for qa_runner paused bound-sprint idle exit and --author-timeout-s forwarding."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from sov_workflow import qa_runner, runtime


class TestQaRunnerPausedAndTimeout(unittest.TestCase):
    def _run_main_with_reason(self, reason: str) -> tuple[int, dict[str, Any]]:
        fake_ctx = SimpleNamespace(
            agile=SimpleNamespace(rpc=lambda op, **kw: []),
            select_sprint_fn=lambda sprints, bound_sprint_id=None: (None, reason),
        )
        fake_rt = SimpleNamespace(shutdown=lambda: None)
        args = SimpleNamespace(
            program="CODEX", dbos_schema="wf_qa_codex", dbos_dsn_file="/tmp/dsn",
            max_story_attempts=2, uat_url="", stop_before_merge=True,
        )
        buf = io.StringIO()
        with (
            patch.object(qa_runner, "parse_qa_args", return_value=args),
            patch.object(qa_runner, "apply_execution_binding", return_value="2b164536"),
            patch.object(qa_runner, "build_qa_runtime_kwargs", return_value={}),
            patch.object(qa_runner, "QARuntimeContext", return_value=fake_ctx),
            patch.object(qa_runner, "launch_service_dbos", return_value=fake_rt),
            patch.object(qa_runner, "make_queue"),
            patch.object(qa_runner.DBOS, "list_workflows", return_value=[]),
            contextlib.redirect_stdout(buf),
        ):
            rc = qa_runner.main([])
        return rc, json.loads(buf.getvalue().strip())

    def test_paused_bound_sprint_exits_zero_twice_and_closed_or_missing_exits_one(self) -> None:
        for _ in range(2):
            rc, out = self._run_main_with_reason("bound_sprint_paused:2b164536")
            self.assertEqual((rc, out["ok"], out["idle"], out["paused"]), (0, True, True, True))
        for bad in ("bound_sprint_not_active:2b164536", "no_matching_sprint"):
            rc, out = self._run_main_with_reason(bad)
            self.assertEqual((rc, out["ok"], out["idle"], out["paused"]), (1, False, False, False))

    def test_author_timeout_arg_parsed_and_forwarded(self) -> None:
        ns = runtime.parse_qa_args([
            "--dbos-dsn-file", "d", "--program", "CODEX", "--repo", "o/r",
            "--mirror-dir", "m", "--push-url", "u", "--agent-token-file", "a",
            "--agile-token-file", "g", "--builder-github-token-file", "b",
            "--reviewer-github-token-file", "r", "--review-app-id", "6105695",
            "--author-timeout-s", "1200",
        ])
        self.assertEqual(ns.author_timeout_s, 1200)

        captured: dict[str, Any] = {}

        def _fake_author(story, **kw):
            captured.update(kw)
            return {"ok": True}

        ctx = qa_runner.QARuntimeContext(
            owner="o", short="r", repo_slug="o/r", mirror_dir="m", push_url="u",
            enrolled={}, agent=MagicMock(), agile=MagicMock(), gh_builder=MagicMock(),
            select=None, require_bwrap=True, execution_mode="autonomous_sprint",
            author_fn=_fake_author, author_call_timeout_s=1200,
        )
        qa_runner.set_qa_runtime(ctx)
        # Call underlying unwrapped function to avoid requiring live DBOS runtime.
        qa_runner.step_author_story.__wrapped__({"id": "s1"}, None, "", "", "main", "", "", 2, False)
        self.assertEqual(captured["call_timeout_s"], 1200)


if __name__ == "__main__":
    unittest.main()
