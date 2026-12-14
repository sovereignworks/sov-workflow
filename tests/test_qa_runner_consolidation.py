"""Tests for consolidated sov_workflow.qa_runner recovery, sprint binding, and honest verified gate."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner


class QARunnerConsolidationTests(unittest.TestCase):
    def test_load_execution_binding_validates_program_and_contract_sha(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cpath = root / "contract.json"
            cpath.write_text('{"version": 1}\n', encoding="utf-8")
            sha = hashlib.sha256(cpath.read_bytes()).hexdigest()
            bpath = root / "codex.json"
            bpath.write_text(
                json.dumps(
                    {
                        "schema_version": "sov.sprint.binding@1",
                        "program": "CODEX",
                        "sprint_id": "sp-42",
                        "oracle_contract_path": str(cpath),
                        "oracle_contract_sha256": sha,
                    }
                ),
                encoding="utf-8",
            )
            loaded = qa_runner.load_execution_binding(bpath, expected_program="CODEX")
            self.assertEqual(loaded["sprint_id"], "sp-42")

            with self.assertRaisesRegex(ValueError, "program_mismatch"):
                qa_runner.load_execution_binding(bpath, expected_program="OTHER")

            # Tamper contract -> must fail closed!
            cpath.write_text('{"version": 2}\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "contract_sha_mismatch"):
                qa_runner.load_execution_binding(bpath, expected_program="CODEX")

    def test_select_bound_sprint_and_delegated_recovery_hooks(self) -> None:
        def stub_select(sprints, *, bound_sprint_id=None):
            active = [s for s in sprints if s.get("status") == "active"]
            if bound_sprint_id:
                m = next((s for s in active if s.get("id") == bound_sprint_id), None)
                return (m, "ok") if m else (None, f"bound_sprint_not_active:{bound_sprint_id}")
            return (active[0], "ok") if len(active) == 1 else (None, "multiple_active_sprints")

        sprints = [{"id": "sp1", "status": "active"}, {"id": "sp2", "status": "active"}]
        sp, reason = qa_runner._select_bound_sprint(sprints, select_fn=stub_select)
        self.assertIsNone(sp)
        self.assertEqual(reason, "multiple_active_sprints")
        sp2, reason2 = qa_runner._select_bound_sprint(sprints, bound_sprint_id="sp2", select_fn=stub_select)
        self.assertEqual(reason2, "ok")
        assert sp2 is not None
        self.assertEqual(sp2["id"], "sp2")

        # When deployed sov-qa is present on host, also verify direct integration with sov_qa.loop.recover_story_pr
        qa_path = Path("/opt/sovworks/sov-qa/current")
        if qa_path.is_dir():
            if str(qa_path) not in sys.path:
                sys.path.insert(0, str(qa_path))
            from sov_qa.loop import recover_story_pr

            sid, sha = "st-open123456", "a" * 40

            class StubGh:
                def list_open_prs(self, *_a, **_kw):
                    return [{"number": 19, "base": {"ref": "main"}, "head": {"ref": f"story/{sid[:12]}", "sha": sha, "repo": {"full_name": "sovereignworks/sov-canary"}}}]

                def list_prs_for_head(self, *_a, **_kw):
                    return []

            class StubAgile:
                def rpc(self, op, **_kw):
                    return {"reviews": [{"id": "rev-open-19", "status": "open", "target_sha": sha}]} if op == "story_history" else {}

            rec = recover_story_pr(StubGh(), StubAgile(), "sovereignworks", "sov-canary", sid)  # type: ignore[arg-type]
            assert rec is not None
            self.assertEqual((rec["pr_number"], rec["review_id"], rec["merged"]), (19, "rev-open-19", False))

    def test_workflow_pauses_without_uat_and_reconciles_merged_pr_crash(self) -> None:
        sid = "st-wf12345678"
        merge_sha = "f" * 40
        transitions: list[str] = []
        ship_calls: list[int] = []

        class StubAgile:
            def rpc(self, op, **kw):
                if op == "list_sprint_stories":
                    return [{"id": sid, "title": "[S01] Story", "status": "in_review"}]
                if op == "lint_story":
                    return {"ok": True}
                if op == "transition_story":
                    transitions.append(str(kw.get("new_status")))
                return {"ok": True}

        def fake_recover(_gh, _ag, _o, _s, _sid):
            return {"ok": True, "pr_number": 55, "commit_sha": "e" * 40, "review_id": "rev-55", "merged": True, "author_family": "openai"}

        def fake_ship(**kw):
            ship_calls.append(int(kw["pr_number"]))
            return {"ok": True, "delivered": True, "merge_sha": merge_sha, "delivery_id": "del-55"}

        with tempfile.TemporaryDirectory() as td:
            ctx = qa_runner.QARuntimeContext(
                repo_slug="sov-canary",
                owner="sovereignworks",
                short="sov-canary",
                mirror_dir=Path(td),
                push_url="https://example.invalid/r.git",
                enrolled={"owner": "sovereignworks", "external_product_repos": ["sov-canary"]},
                agent=object(),
                reviewer_agent=object(),
                agile=StubAgile(),
                agile_reviewer=StubAgile(),
                gh_builder=object(),
                gh_reviewer=object(),
                review_app_id=6105695,
                author_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must_not_reauthor")),
                review_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must_not_rereview")),
                ship_fn=fake_ship,
                oracle_fn=lambda **_kw: {"ok": True, "passed": True},
                prior_delivery_fn=lambda *_a, **_kw: None,
                recover_pr_fn=fake_recover,
                program_code="CANARY",
            )
            qa_runner.set_qa_runtime(ctx)
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="qa-consolidation-test", system_database_url=f"sqlite:///{Path(td) / 'dbos.sqlite'}"))
            DBOS.launch()
            try:
                # 1. With has_uat=False: must reconcile merged PR via ship_fn, then pause WITHOUT marking verified!
                res_no_uat = qa_runner.run_sprint_workflow("CANARY", "sp-1", max_story_attempts=1, has_uat=False)
                self.assertFalse(res_no_uat["ok"], res_no_uat)
                self.assertEqual(res_no_uat["reason"], "verification_incomplete_no_uat_url")
                self.assertEqual(ship_calls, [55])
                self.assertEqual(transitions, [])

                # 2. With has_uat=True: runs Oracle and transitions to verified!
                res_ok = qa_runner.run_sprint_workflow("CANARY", "sp-1", max_story_attempts=1, has_uat=True)
                self.assertTrue(res_ok["ok"], res_ok)
                self.assertEqual(transitions, ["verified"])
            finally:
                DBOS.destroy(destroy_registry=False)


if __name__ == "__main__":
    unittest.main()
