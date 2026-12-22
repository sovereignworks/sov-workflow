"""Synthetic tests for the manual weekly knowledge capture & role-pack upkeep SOV-Workflow job."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from shared_jobs.knowledge_upkeep import (
    PROPOSAL_SCHEMA_VERSION,
    create_knowledge_upkeep_worker,
    list_active_memory_lessons,
    run_weekly_knowledge_upkeep,
)


def _dir_snapshot(directory: Path) -> dict[str, str]:
    return {
        p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


class KnowledgeUpkeepTests(unittest.TestCase):
    def _seed_fixtures(self, root: Path) -> tuple[Path, Path, Path]:
        sources = root / "sources"
        active = root / "active_role_packs"
        staging = root / "staging"
        sources.mkdir()
        active.mkdir()

        (active / "builder.md").write_text(
            "# Builder Role Pack\n\n- Always run deterministic unit tests before opening a PR.\n",
            encoding="utf-8",
        )
        (active / "hq.md").write_text(
            "# HQ Role Pack\n\n- Keep daily status summaries concise.\n",
            encoding="utf-8",
        )
        (sources / "01_week51_notes.md").write_text(
            "# Synthetic Week 51 Notes\n"
            "- lesson[builder]: Always run deterministic unit tests before opening a PR. (ref: pr:sov-workflow#40)\n"
            "- lesson[builder]: Commit LISTEN before rechecking durable rows on PG17. (ref: pr:sov-workflow#51)\n"
            "- lesson[builder]: Reject secret lines like sk-syntheticsecretvalue1234567890 (ref: leak:test)\n"
            "- lesson[hq]: Return 403 for unconfigured client/model pairs so callers do not retry as outages. (ref: pr:sov-agent#86)\n",
            encoding="utf-8",
        )
        (sources / "02_week51_events.jsonl").write_text(
            json.dumps({
                "role": "builder",
                "lesson": "Commit LISTEN before rechecking durable rows on PG17.",
                "source_ref": "dup:handoff#1",
            })
            + "\n"
            + json.dumps({
                "role": "architect",
                "lesson": "Require disposable PG17 proof before authorizing live rollout.",
                "source_ref": "decision:20243163",
            })
            + "\n",
            encoding="utf-8",
        )
        return sources, active, staging

    def test_versioned_proposals_dedup_replay_and_active_memory_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources, active, staging = self._seed_fixtures(root)
            before_active = _dir_snapshot(active)

            # First manual run: produces v1 proposals for builder, hq, architect; skips active/dup/secret.
            run1 = run_weekly_knowledge_upkeep(
                week_id="2026-W51", sources_dir=sources, active_role_packs_dir=active, staging_dir=staging,
            )
            self.assertEqual(run1["schema_version"], PROPOSAL_SCHEMA_VERSION)
            self.assertEqual(run1["net_new_lessons"], 3)
            self.assertEqual(run1["skipped_already_active"], 1)
            self.assertEqual(run1["skipped_duplicate"], 1)
            self.assertEqual(run1["rejected_secrets"], 1)
            self.assertFalse(run1["active_memory_mutated"])
            self.assertEqual({p["role"]: p["version"] for p in run1["proposals"]}, {"architect": 1, "builder": 1, "hq": 1})

            # Verify source references, base SHA, and unreviewed status in staged proposal JSON/MD.
            builder_prop = json.loads((staging / "proposals/builder/v1_2026-W51.json").read_text(encoding="utf-8"))
            self.assertEqual(builder_prop["status"], "pending_review")
            self.assertFalse(builder_prop["applied_to_active_memory"])
            self.assertEqual(builder_prop["base_pack_sha256"], before_active["builder.md"])
            self.assertEqual(len(builder_prop["lessons"]), 1)
            self.assertEqual(builder_prop["lessons"][0]["source_ref"], "pr:sov-workflow#51")
            self.assertEqual(builder_prop["lessons"][0]["review_status"], "unreviewed")
            self.assertNotIn("sk-syntheticsecretvalue", (staging / "proposals/builder/v1_2026-W51.md").read_text(encoding="utf-8"))

            # Unreviewed lessons MUST remain strictly out of active memory!
            self.assertEqual(_dir_snapshot(active), before_active)
            active_mem = list_active_memory_lessons(active)
            self.assertNotIn("commit listen before rechecking durable rows on pg17.", active_mem["builder"]["normalized_lines"])
            self.assertNotIn("architect", active_mem)

            # Replay run with identical sources: 0 net-new lessons, 0 proposals, versions stay at v1.
            replay = run_weekly_knowledge_upkeep(
                week_id="2026-W51", sources_dir=sources, active_role_packs_dir=active, staging_dir=staging,
            )
            self.assertEqual(replay["net_new_lessons"], 0)
            self.assertEqual(replay["proposals"], [])
            self.assertEqual(replay["skipped_duplicate"], 4)

            # Week 52 adds one net-new builder lesson -> bumps builder proposal to v2 cleanly while v1 stays intact.
            (sources / "week52_notes.md").write_text(
                "- lesson[builder]: Preserve existing user files on bootstrapper rerun. (ref: pr:sov-templates#1)\n",
                encoding="utf-8",
            )
            run2 = run_weekly_knowledge_upkeep(
                week_id="2026-W52", sources_dir=sources, active_role_packs_dir=active, staging_dir=staging,
            )
            self.assertEqual(run2["net_new_lessons"], 1)
            self.assertEqual([(p["role"], p["version"]) for p in run2["proposals"]], [("builder", 2)])
            self.assertTrue((staging / "proposals/builder/v1_2026-W51.json").is_file())
            self.assertTrue((staging / "proposals/builder/v2_2026-W52.json").is_file())
            self.assertEqual(_dir_snapshot(active), before_active)

    def test_manual_dbos_workflow_submission_and_idempotent_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources, active, staging = self._seed_fixtures(root)
            dsn = f"sqlite:///{root / 'upkeep.sqlite'}"
            schema = f"upkeep_{uuid.uuid4().hex[:12]}"
            worker = create_knowledge_upkeep_worker(dsn=dsn, schema=schema, executor_id="upkeep-test-1")
            try:
                h1 = worker.submit("2026-W51", sources, active, staging)
                res1 = h1.get_result()
                h2 = worker.submit("2026-W51", sources, active, staging)
                res2 = h2.get_result()
            finally:
                worker.shutdown()
            self.assertEqual(h1.workflow_id, h2.workflow_id)
            self.assertEqual(res1["net_new_lessons"], 3)
            self.assertEqual(res1, res2)
            self.assertFalse(res1["active_memory_mutated"])


if __name__ == "__main__":
    unittest.main()
