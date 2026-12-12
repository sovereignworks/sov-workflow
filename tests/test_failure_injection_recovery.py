"""Sprint 2 Failure-Injection Crash-Recovery Proof for DBOS durable qa_runner."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dbos import DBOS, DBOSConfig

from sov_workflow import qa_runner


class _StubGh:
    def __init__(self) -> None:
        self.labeled: list[tuple[int, list[str]]] = []

    def add_labels(self, _o: str, _s: str, pr_number: int, labels: list[str]) -> None:
        self.labeled.append((pr_number, list(labels)))

    def list_check_runs(self, *_a: object, **_kw: object) -> list[dict]:
        return [{"name": "test", "status": "completed", "conclusion": "success"}]


def _make_ctx(td: str, agile: object, gh: object | None = None, **overrides: object) -> qa_runner.QARuntimeContext:
    stub_gh = gh or _StubGh()
    defaults: dict = {
        "repo_slug": "sov-canary",
        "owner": "sovereignworks",
        "short": "sov-canary",
        "mirror_dir": Path(td),
        "push_url": "https://example.invalid/r.git",
        "enrolled": {"owner": "sovereignworks", "external_product_repos": ["sov-canary"]},
        "agent": object(),
        "reviewer_agent": object(),
        "agile": agile,
        "agile_reviewer": agile,
        "gh_builder": stub_gh,
        "gh_reviewer": stub_gh,
        "review_app_id": 6105695,
        "author_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected_author")),
        "review_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected_review")),
        "ship_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected_ship")),
        "verify_checks_fn": lambda *_a, **_kw: (True, "ok"),
        "oracle_fn": lambda **_kw: {"ok": True, "passed": True},
        "prior_delivery_fn": lambda *_a, **_kw: None,
        "recover_pr_fn": lambda *_a, **_kw: None,
    }
    defaults.update(overrides)
    return qa_runner.QARuntimeContext(**defaults)


class Sprint2DBOSFailureInjectionTests(unittest.TestCase):
    def test_post_deploy_prior_delivery_skips_author_review_ship_and_verifies_once(self) -> None:
        sid = "st-postdeploy01"
        transitions: list[str] = []
        oracle_calls = 0

        class StubAgile:
            def rpc(self, op, **kw):
                if op == "list_sprint_stories":
                    return [{"id": sid, "title": "[S01] Post-deploy recovery", "status": "in_review"}]
                if op == "lint_story":
                    return {"ok": True}
                if op == "transition_story":
                    transitions.append(str(kw.get("new_status")))
                return {"ok": True}

        def fake_oracle(**_kw):
            nonlocal oracle_calls
            oracle_calls += 1
            return {"ok": True, "passed": True}

        with tempfile.TemporaryDirectory() as td:
            qa_runner.set_qa_runtime(
                _make_ctx(
                    td,
                    StubAgile(),
                    prior_delivery_fn=lambda *_a, **_kw: {
                        "delivery_id": "del-existing",
                        "merge_sha": "a" * 40,
                        "author_family": "openai",
                    },
                    oracle_fn=fake_oracle,
                )
            )
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="fi-postdeploy", system_database_url=f"sqlite:///{Path(td) / 'd.sqlite'}"))
            DBOS.launch()
            try:
                res = qa_runner.run_sprint_workflow("CANARY", "sp-fi1", max_story_attempts=2, has_uat=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(oracle_calls, 1)
                self.assertEqual(transitions, ["verified"])
            finally:
                DBOS.destroy(destroy_registry=False)

    def test_mid_review_429_pauses_then_resume_recovers_pr_and_ambiguous_ship_pauses(self) -> None:
        sid = "st-review42902"
        state = {"status": "ready", "merged": False}
        counts = {"author": 0, "review": 0, "ship": 0, "oracle": 0}
        transitions: list[str] = []
        pauses: list[str] = []

        class StubAgile:
            def rpc(self, op, **kw):
                if op == "list_sprint_stories":
                    return [{"id": sid, "title": "[S02] Review failover", "status": state["status"]}]
                if op == "lint_story":
                    return {"ok": True}
                if op == "transition_story":
                    transitions.append(str(kw.get("new_status")))
                if op == "pause_sprint":
                    pauses.append(str(kw.get("reason") or ""))
                return {"ok": True}

        def fake_author(*_a, **_kw):
            counts["author"] += 1
            state["status"] = "in_review"
            return {"ok": True, "pr_number": 91, "commit_sha": "a" * 40, "review_id": "rev-91", "author_family": "openai"}

        def fake_recover(_gh, _ag, _o, _s, _sid):
            return {
                "ok": True,
                "pr_number": 91,
                "commit_sha": "a" * 40,
                "review_id": "rev-91",
                "merged": state["merged"],
                "author_family": "openai",
            }

        def fake_review(*_a, **_kw):
            counts["review"] += 1
            if counts["review"] <= 2:
                return {"ok": False, "approved": False, "retryable": True, "reason": "reviewer_infra_failure"}
            return {"ok": True, "approved": True, "author_family": "openai", "reviewer_families": ["anthropic"]}

        def fake_ship(*_a, **_kw):
            counts["ship"] += 1
            if counts["ship"] == 1:
                return {"ok": False, "delivered": False, "reason": "deploy_timeout_ambiguous"}
            return {"ok": True, "delivered": True, "merge_sha": "b" * 40, "delivery_id": "del-91"}

        def fake_oracle(*_a, **_kw):
            counts["oracle"] += 1
            return {"ok": True, "passed": True}

        with tempfile.TemporaryDirectory() as td:
            gh = _StubGh()
            qa_runner.set_qa_runtime(
                _make_ctx(
                    td,
                    StubAgile(),
                    gh=gh,
                    author_fn=fake_author,
                    review_fn=fake_review,
                    ship_fn=fake_ship,
                    oracle_fn=fake_oracle,
                    recover_pr_fn=fake_recover,
                )
            )
            DBOS.destroy(destroy_registry=False)
            DBOS(config=DBOSConfig(name="fi-review-ambig", system_database_url=f"sqlite:///{Path(td) / 'd2.sqlite'}"))
            DBOS.launch()
            try:
                # 1. Mid-review 429/outage: retries once inside step_review_pr, then pauses without re-authoring or marking verified
                r1 = qa_runner.run_sprint_workflow("CANARY", "sp-fi2", max_story_attempts=2, has_uat=True)
                self.assertFalse(r1["ok"], r1)
                self.assertEqual(r1["reason"], "reviewer_infra_failure")
                self.assertEqual(counts["author"], 1)
                self.assertEqual(counts["review"], 2)
                self.assertNotIn("verified", transitions)

                # 2. Resume after outage: recovers PR #91 (zero re-author!), review approves, ambiguous ship pauses!
                r2 = qa_runner.run_sprint_workflow("CANARY", "sp-fi2", max_story_attempts=2, has_uat=True)
                self.assertFalse(r2["ok"], r2)
                self.assertEqual(r2["reason"], "deploy_timeout_ambiguous")
                self.assertEqual(counts["author"], 1)
                self.assertEqual(counts["review"], 3)
                self.assertEqual(counts["ship"], 1)
                self.assertNotIn("verified", transitions)

                # 3. Resume after PR #91 merged on GitHub: skips author & review, reconciles ship -> Oracle -> verified!
                state["merged"] = True
                r3 = qa_runner.run_sprint_workflow("CANARY", "sp-fi2", max_story_attempts=2, has_uat=True)
                self.assertTrue(r3["ok"], r3)
                self.assertEqual(counts, {"author": 1, "review": 3, "ship": 2, "oracle": 1})
                self.assertEqual(transitions, ["verified"])
                self.assertEqual(len(pauses), 2)
            finally:
                DBOS.destroy(destroy_registry=False)


if __name__ == "__main__":
    unittest.main()
