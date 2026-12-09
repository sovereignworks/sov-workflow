"""Durable DBOS sprint runner wrapping sov_qa primitives in isolated PG17 schema wf_qa."""
from __future__ import annotations

import argparse
import importlib
import json
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dbos import DBOS

from .runtime import enqueue_partitioned, launch_service_dbos, make_queue

_STORY_CODE_RE = re.compile(r"^\s*([A-Z]{2,12}-\d+[A-Za-z0-9]*)\b")
QA_SPRINT_QUEUE_NAME = "qa_sprints"


def _story_code(title: object) -> str:
    m = _STORY_CODE_RE.match(str(title or ""))
    return m.group(1) if m else ""


def _review_feedback(rev: dict[str, Any]) -> str:
    lines: list[str] = []
    for seat in rev.get("seats") or []:
        if seat.get("verdict") != "APPROVE":
            lines.append(str(seat.get("summary") or ""))
            lines.extend(str(f) for f in (seat.get("grounded_findings") or seat.get("findings") or []))
    return "\n".join(line for line in lines if line)[:1500] or str(rev.get("reason") or "changes_requested")


@dataclass
class QARuntimeContext:
    """Process-local secret & client context (NEVER serialized into DBOS PostgreSQL state)."""

    repo_slug: str
    owner: str
    short: str
    mirror_dir: Path
    push_url: str
    enrolled: dict[str, Any]
    agent: Any
    reviewer_agent: Any
    agile: Any
    agile_reviewer: Any
    gh_builder: Any
    gh_reviewer: Any
    review_app_id: int
    mirror_sync_cmd: list[str] | None = None
    reviewer_id: str = "sovworks-review"
    ci_check: str = "test"
    uat_url: str | None = None
    uat_auth: dict[str, Any] | None = None
    oracle_contract_path: Path | None = None
    plan_out: Path | None = None
    ledger_path: Path | None = None
    provenance_dir: Path | None = None
    select: dict[str, Any] | None = None
    ci_timeout_s: float = 300.0
    max_story_attempts: int = 2
    require_bwrap: bool = True
    # Pluggable sov_qa function hooks (defaults loaded from sov_qa at startup; overridable in tests)
    author_fn: Any = None
    review_fn: Any = None
    ship_fn: Any = None
    oracle_fn: Any = None
    verify_checks_fn: Any = None
    github_actions_app_id: int = 15368
    review_check_name: str = "sovworks-review"
    builder_github_token_file: Path | None = None
    reviewer_github_token_file: Path | None = None
    token_loader: Any = None
    gh_client_factory: Any = None


_CTX: QARuntimeContext | None = None


def set_qa_runtime(ctx: QARuntimeContext) -> None:
    """Register the process-local QA runtime context before launching DBOS."""
    global _CTX
    _CTX = ctx


def refresh_github_clients(ctx: QARuntimeContext) -> None:
    """Reload rotated GitHub App installation tokens from disk before GitHub API calls."""
    loader = ctx.token_loader
    factory = ctx.gh_client_factory
    if loader is None or factory is None:
        return
    if ctx.builder_github_token_file is not None:
        fresh_builder = loader(ctx.builder_github_token_file)
        if fresh_builder != getattr(ctx.gh_builder, "token", None):
            ctx.gh_builder = factory(fresh_builder)
    if ctx.reviewer_github_token_file is not None:
        fresh_reviewer = loader(ctx.reviewer_github_token_file)
        if fresh_reviewer != getattr(ctx.gh_reviewer, "token", None):
            ctx.gh_reviewer = factory(fresh_reviewer)


def _require_ctx() -> QARuntimeContext:
    if _CTX is None:
        raise RuntimeError("qa_runtime_context_not_configured")
    refresh_github_clients(_CTX)
    return _CTX


@DBOS.step()
def step_fetch_sprint_stories(sprint_id: str) -> list[dict[str, Any]]:
    ctx = _require_ctx()
    return list(ctx.agile.rpc("list_sprint_stories", sprint_id=sprint_id) or [])


@DBOS.step()
def step_lint_story(story_id: str) -> dict[str, Any]:
    ctx = _require_ctx()
    return dict(ctx.agile.rpc("lint_story", story_id=story_id) or {})


@DBOS.step()
def step_check_prior_delivery(story_id: str) -> dict[str, Any] | None:
    ctx = _require_ctx()
    full_repo = f"{ctx.owner}/{ctx.short}"
    hist = ctx.agile.rpc("story_history", story_id=story_id)
    if not isinstance(hist, dict):
        return None
    deliveries = [d for d in (hist.get("deliveries") or []) if isinstance(d, dict)]
    reviews = [r for r in (hist.get("reviews") or []) if isinstance(r, dict)]
    if not deliveries or not reviews:
        return None
    latest_del, latest_rev = deliveries[-1], reviews[-1]
    if latest_del.get("status") != "verified" or latest_del.get("repo") != full_repo:
        return None
    if latest_rev.get("status") != "merged" or not latest_rev.get("merge_sha"):
        return None
    if latest_rev.get("merge_sha") != latest_del.get("commit_sha"):
        return None
    return {
        "delivery_id": latest_del.get("id"),
        "merge_sha": latest_del["commit_sha"],
        "author_family": latest_rev.get("author_family"),
    }


@DBOS.step()
def step_find_open_pr(story_id: str) -> dict[str, Any] | None:
    ctx = _require_ctx()
    if not hasattr(ctx.gh_builder, "list_open_prs"):
        return None
    branch_ref = f"story/{story_id[:12]}"
    full_repo = f"{ctx.owner}/{ctx.short}".lower()
    for cand in ctx.gh_builder.list_open_prs(ctx.owner, ctx.short, use_etag=False) or []:
        head = cand.get("head") or {}
        head_repo = str(((head.get("repo") or {}).get("full_name")) or "").lower()
        head_sha = str(head.get("sha") or "")
        if str(head.get("ref") or "") == branch_ref and head_repo == full_repo and head_sha:
            open_rev_id = None
            try:
                hist = ctx.agile.rpc("story_history", story_id=story_id)
                for r in reversed((hist.get("reviews") or []) if isinstance(hist, dict) else []):
                    if isinstance(r, dict) and r.get("status") in ("requested", "claimed") and r.get("target_sha") in (None, "", head_sha):
                        open_rev_id = r.get("id")
                        break
            except Exception:  # noqa: BLE001
                open_rev_id = None
            return {"ok": True, "pr_number": int(cand["number"]), "commit_sha": head_sha, "review_id": open_rev_id}
    return None


@DBOS.step()
def step_transition_story(story_id: str, new_status: str) -> dict[str, Any]:
    ctx = _require_ctx()
    return dict(ctx.agile.rpc("transition_story", story_id=story_id, new_status=new_status) or {"ok": True})


@DBOS.step()
def step_author_story(story: dict[str, Any], pr_number: int | None, feedback: str) -> dict[str, Any]:
    ctx = _require_ctx()
    return dict(
        ctx.author_fn(
            story,
            repo_slug=ctx.repo_slug,
            mirror_dir=ctx.mirror_dir,
            push_url=ctx.push_url,
            enrolled=ctx.enrolled,
            agent=ctx.agent,
            agile=ctx.agile,
            gh=ctx.gh_builder,
            pr_number=pr_number,
            select=ctx.select,
            require_bwrap=ctx.require_bwrap,
            initial_feedback=feedback,
        )
    )


@DBOS.step()
def step_mirror_sync() -> dict[str, Any]:
    ctx = _require_ctx()
    if not ctx.mirror_sync_cmd:
        return {"ok": True, "detail": ""}
    proc = subprocess.run(ctx.mirror_sync_cmd, check=False, text=True, capture_output=True, timeout=60)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-400:] or f"rc={proc.returncode}"
        return {"ok": False, "detail": err}
    return {"ok": True, "detail": ""}


@DBOS.step()
def step_wait_ci(sha: str) -> dict[str, Any]:
    ctx = _require_ctx()
    deadline = time.monotonic() + ctx.ci_timeout_s
    while time.monotonic() < deadline:
        runs = ctx.gh_builder.list_check_runs(ctx.owner, ctx.short, sha)
        ok, _ = ctx.verify_checks_fn(runs, required_checks={ctx.ci_check: {ctx.github_actions_app_id}})
        if ok:
            return {"ok": True, "detail": "ci_passed"}
        failed = [
            c for c in runs
            if c.get("name") == ctx.ci_check
            and c.get("app_id") == ctx.github_actions_app_id
            and c.get("status") == "completed"
            and c.get("conclusion") != "success"
        ]
        if failed:
            job_id = int(failed[-1].get("id") or 0)
            log_tail = ctx.gh_builder.get_job_logs(ctx.owner, ctx.short, job_id) if job_id and hasattr(ctx.gh_builder, "get_job_logs") else ""
            summary = str(failed[-1].get("output_summary") or (failed[-1].get("output") or {}).get("summary") or failed[-1].get("conclusion") or "failed")
            return {"ok": False, "detail": f"CI check '{ctx.ci_check}' failed:\n{(log_tail or summary)[-2000:]}"}
        time.sleep(5.0)
    return {"ok": False, "detail": f"CI check '{ctx.ci_check}' timed out"}


@DBOS.step()
def step_review_pr(pr_number: int, review_id: str | None) -> dict[str, Any]:
    ctx = _require_ctx()
    rev: dict[str, Any] | None = None
    for _ in range(2):
        rev = dict(
            ctx.review_fn(
                repo_slug=ctx.repo_slug,
                pr_number=pr_number,
                enrolled=ctx.enrolled,
                gh=ctx.gh_reviewer,
                agent=ctx.reviewer_agent,
                agile=ctx.agile_reviewer,
                review_id=review_id,
                reviewer_id=ctx.reviewer_id,
                ledger_path=ctx.ledger_path,
            )
        )
        if rev.get("approved") or not rev.get("retryable"):
            break
    assert rev is not None
    return rev


@DBOS.step()
def step_ship_pr(pr_number: int, story_id: str, review_id: str | None) -> dict[str, Any]:
    ctx = _require_ctx()
    return dict(
        ctx.ship_fn(
            repo_slug=ctx.repo_slug,
            pr_number=pr_number,
            enrolled=ctx.enrolled,
            gh=ctx.gh_builder,
            mirror_dir=ctx.mirror_dir,
            required_checks={ctx.ci_check: {ctx.github_actions_app_id}, ctx.review_check_name: {ctx.review_app_id}},
            agile=ctx.agile_reviewer,
            story_id=story_id,
            review_id=review_id,
            provenance_dir=ctx.provenance_dir,
        )
    )


@DBOS.step()
def step_run_oracle(
    story_id: str,
    delivery_id: str | None,
    author_family: str | None,
    deferred_story_codes: list[str],
) -> dict[str, Any]:
    ctx = _require_ctx()
    return dict(
        ctx.oracle_fn(
            repo_slug=ctx.repo_slug,
            uat_url=ctx.uat_url,
            enrolled=ctx.enrolled,
            agent=ctx.reviewer_agent,
            agile=ctx.agile_reviewer,
            story_id=story_id,
            delivery_id=delivery_id,
            author_family=author_family,
            plan_out=ctx.plan_out,
            uat_auth=ctx.uat_auth,
            oracle_contract_path=ctx.oracle_contract_path,
            deferred_story_codes=set(deferred_story_codes) or None,
        )
    )


@DBOS.step()
def step_label_pr_needs_mark(pr_number: int) -> None:
    ctx = _require_ctx()
    ctx.gh_builder.add_labels(ctx.owner, ctx.short, pr_number, ["needs-mark"])


@DBOS.step()
def step_pause_sprint(sprint_id: str, story_id: str, reason: str) -> dict[str, Any]:
    ctx = _require_ctx()
    ctx.agile.rpc("pause_sprint", sprint_id=sprint_id, reason=f"{reason}:{story_id}")
    return {"ok": False, "paused": True, "sprint_id": sprint_id, "story_id": story_id, "reason": reason}


@DBOS.workflow()
def run_sprint_workflow(program_code: str, sprint_id: str, max_story_attempts: int = 2, has_uat: bool = True) -> dict[str, Any]:
    """Durable DBOS sprint workflow: executes every unverified story with step-level crash recovery."""
    stories = step_fetch_sprint_stories(sprint_id)
    sprint_codes = {_story_code(s.get("title")) for s in stories} - {""}
    verified_codes = {_story_code(s.get("title")) for s in stories if s.get("status") in ("verified", "done")} - {""}
    processed: list[dict[str, Any]] = []

    def _pause(sid: str, reason: str, **extra: Any) -> dict[str, Any]:
        DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "paused", "reason": reason})
        base = step_pause_sprint(sprint_id, sid, reason)
        return {**base, "processed": processed, **extra}

    for story in stories:
        if story.get("status") in ("verified", "done"):
            continue
        sid = str(story["id"])
        cur_code = _story_code(story.get("title"))
        DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "code": cur_code, "stage": "lint"})
        try:
            lint = step_lint_story(sid)
            if not lint.get("ok"):
                return _pause(sid, "story_lint_failed", lint=lint)

            prior = step_check_prior_delivery(sid) if story.get("status") == "in_review" else None
            pr_number: int | None = None
            merge_sha: str | None = None
            delivery_id: str | None = None
            author_family: str | None = None

            if prior is not None:
                merge_sha, delivery_id, author_family = prior["merge_sha"], prior["delivery_id"], prior["author_family"]
            else:
                if story.get("status") == "backlog":
                    step_transition_story(sid, "ready")
                    story = {**story, "status": "ready"}
                open_pr = step_find_open_pr(sid) if story.get("status") == "in_review" else None
                feedback, auth, rev, last_fail_reason = "", None, None, "author_failed"
                for attempt in range(1, max(1, max_story_attempts) + 1):
                    if attempt == 1 and open_pr is not None:
                        auth = open_pr
                        pr_number = int(open_pr["pr_number"])
                    else:
                        DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "author", "attempt": attempt})
                        auth = step_author_story(story, pr_number, feedback)
                        if not auth.get("ok"):
                            last_fail_reason = str(auth.get("reason") or "author_failed")
                            break
                        raw_pr = auth.get("pr_number")
                        pr_number = int(raw_pr) if raw_pr is not None else None
                        if pr_number is None:
                            last_fail_reason = "missing_pr_number"
                            break
                        story = {**story, "status": "in_review"}
                    sync = step_mirror_sync()
                    if not sync.get("ok"):
                        return _pause(sid, "mirror_sync_failed", pr_number=pr_number, detail=sync.get("detail"))
                    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "ci", "pr_number": pr_number})
                    ci = step_wait_ci(str(auth["commit_sha"]))
                    if not ci.get("ok"):
                        last_fail_reason, feedback, rev = "ci_failed", str(ci.get("detail") or ""), None
                        continue
                    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "review", "pr_number": pr_number})
                    rev = step_review_pr(pr_number, auth.get("review_id"))
                    if rev.get("approved"):
                        break
                    last_fail_reason = str(rev.get("reason") or "changes_requested")
                    if rev.get("retryable") or attempt >= max(1, max_story_attempts):
                        break
                    feedback = _review_feedback(rev)
                if not auth or not auth.get("ok") or not rev or not rev.get("approved") or pr_number is None:
                    if pr_number is not None:
                        step_label_pr_needs_mark(pr_number)
                    return _pause(sid, last_fail_reason, pr_number=pr_number, author=auth, review=rev)
                DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "ship", "pr_number": pr_number})
                shipped = step_ship_pr(pr_number, sid, auth.get("review_id"))
                if not shipped.get("delivered"):
                    return _pause(sid, str(shipped.get("reason") or "ship_failed"), ship=shipped)
                merge_sha, delivery_id, author_family = shipped["merge_sha"], shipped.get("delivery_id"), rev.get("author_family")

            sync = step_mirror_sync()
            if not sync.get("ok"):
                return _pause(sid, "mirror_sync_failed", pr_number=pr_number, detail=sync.get("detail"))

            oracle_res = None
            if has_uat:
                DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "oracle", "merge_sha": merge_sha})
                deferred_codes = sorted(sprint_codes - verified_codes - ({cur_code} if cur_code else set()))
                oracle_res = step_run_oracle(sid, delivery_id, author_family, deferred_codes)
                if not oracle_res.get("ok") or not oracle_res.get("passed"):
                    return _pause(sid, "oracle_failed", pr_number=pr_number, merge_sha=merge_sha, oracle=oracle_res)

            step_transition_story(sid, "verified")
            if cur_code:
                verified_codes.add(cur_code)
            processed.append({"story_id": sid, "pr_number": pr_number, "merge_sha": merge_sha, "delivery_id": delivery_id, "oracle": oracle_res})
        except Exception as exc:  # noqa: BLE001
            return _pause(sid, f"exception:{type(exc).__name__}", detail=str(exc))

    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "stage": "completed", "completed_count": len(processed)})
    return {"ok": True, "sprint_id": sprint_id, "completed_count": len(processed), "reviewer_agent_isolated": True, "processed": processed}


def _build_runtime_from_args(args: argparse.Namespace) -> QARuntimeContext:
    qa_author = importlib.import_module("sov_qa.author")
    qa_http = importlib.import_module("sov_qa.http_util")
    qa_oracle = importlib.import_module("sov_qa.oracle")
    qa_policy = importlib.import_module("sov_qa.policy")
    qa_review = importlib.import_module("sov_qa.review")
    qa_ship = importlib.import_module("sov_qa.ship")

    enrolled = qa_policy.load_enrolled_repos(Path(args.enrolled_repos))
    owner, short = qa_policy.assert_external_product_repo(args.repo, enrolled)
    author_tok = qa_http.load_token_file(args.agent_token_file)
    rev_tok = qa_http.load_token_file(args.reviewer_agent_token_file) if args.reviewer_agent_token_file else None
    if rev_tok is not None and rev_tok == author_tok:
        raise ValueError("reviewer_agent_token_must_differ_from_author")
    agent = qa_http.AgentClient(author_tok, base_url=args.agent_url)
    rev_agent = qa_http.AgentClient(rev_tok, base_url=args.agent_url) if rev_tok is not None else agent
    agile = qa_http.AgileClient(qa_http.load_token_file(args.agile_token_file), base_url=args.agile_url)
    rev_agile = qa_http.AgileClient(qa_http.load_token_file(args.reviewer_agile_token_file), base_url=args.agile_url) if args.reviewer_agile_token_file else agile
    gh_builder = qa_http.GitHubClient(qa_http.load_token_file(args.builder_github_token_file))
    gh_reviewer = qa_http.GitHubClient(qa_http.load_token_file(args.reviewer_github_token_file))
    uat_auth = qa_oracle.load_uat_auth(args.uat_auth_file) if args.uat_auth_file else None
    if args.oracle_contract:
        qa_policy.load_validated_contract(Path(args.oracle_contract))
    select = {"model": args.select_model} if args.select_model else None

    return QARuntimeContext(
        repo_slug=args.repo,
        owner=owner,
        short=short,
        mirror_dir=Path(args.mirror_dir),
        push_url=args.push_url,
        enrolled=enrolled,
        agent=agent,
        reviewer_agent=rev_agent,
        agile=agile,
        agile_reviewer=rev_agile,
        gh_builder=gh_builder,
        gh_reviewer=gh_reviewer,
        review_app_id=args.review_app_id,
        mirror_sync_cmd=shlex.split(args.mirror_sync_cmd) if args.mirror_sync_cmd else None,
        ci_check=args.ci_check,
        uat_url=args.uat_url,
        uat_auth=uat_auth,
        oracle_contract_path=Path(args.oracle_contract) if args.oracle_contract else None,
        plan_out=Path(args.plan_out) if args.plan_out else None,
        ledger_path=Path(args.ledger_file) if args.ledger_file else None,
        provenance_dir=Path(args.provenance_dir) if args.provenance_dir else None,
        select=select,
        max_story_attempts=args.max_story_attempts,
        require_bwrap=not args.no_bwrap,
        author_fn=qa_author.author_story,
        review_fn=qa_review.review_pr,
        ship_fn=qa_ship.ship_pr,
        oracle_fn=qa_oracle.run_oracle,
        verify_checks_fn=qa_ship.verify_required_checks,
        github_actions_app_id=int(qa_ship.GITHUB_ACTIONS_APP_ID),
        review_check_name=str(qa_review.REVIEW_CHECK_NAME),
        builder_github_token_file=Path(args.builder_github_token_file),
        reviewer_github_token_file=Path(args.reviewer_github_token_file),
        token_loader=qa_http.load_token_file,
        gh_client_factory=qa_http.GitHubClient,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sov-workflow-qa")
    parser.add_argument("--dbos-dsn-file", required=True)
    parser.add_argument("--dbos-schema", default="wf_qa")
    parser.add_argument("--program", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--mirror-dir", required=True)
    parser.add_argument("--push-url", required=True)
    parser.add_argument("--enrolled-repos", default="/etc/sovworks/enrolled-repos.json")
    parser.add_argument("--agent-url", default="http://127.0.0.1:18790")
    parser.add_argument("--agent-token-file", required=True)
    parser.add_argument("--reviewer-agent-token-file")
    parser.add_argument("--agile-url", default="http://127.0.0.1:18780")
    parser.add_argument("--agile-token-file", required=True)
    parser.add_argument("--reviewer-agile-token-file")
    parser.add_argument("--builder-github-token-file", required=True)
    parser.add_argument("--reviewer-github-token-file", required=True)
    parser.add_argument("--review-app-id", type=int, required=True)
    parser.add_argument("--mirror-sync-cmd")
    parser.add_argument("--uat-url")
    parser.add_argument("--uat-auth-file")
    parser.add_argument("--oracle-contract")
    parser.add_argument("--plan-out")
    parser.add_argument("--ledger-file")
    parser.add_argument("--provenance-dir")
    parser.add_argument("--ci-check", default="test")
    parser.add_argument("--select-model")
    parser.add_argument("--max-story-attempts", type=int, default=2)
    parser.add_argument("--no-bwrap", action="store_true")
    args = parser.parse_args(argv)

    ctx = _build_runtime_from_args(args)
    set_qa_runtime(ctx)
    runtime = launch_service_dbos(
        "sov-qa-loop",
        dsn_file=args.dbos_dsn_file,
        schema=args.dbos_schema,
        app_version="sov-qa-v1",
    )
    make_queue(QA_SPRINT_QUEUE_NAME, partition_concurrency=1)
    try:
        # Wait for any recovered in-flight workflow for this program first
        for pending in DBOS.list_workflows(status=["PENDING", "ENQUEUED"], queue_name=QA_SPRINT_QUEUE_NAME):
            if pending.queue_partition_key == args.program:
                res = DBOS.retrieve_workflow(pending.workflow_id).get_result()
                print(json.dumps({"workflow_id": pending.workflow_id, "recovered": True, **res}, indent=2))
                return 0 if res.get("ok") else 1

        sprints = ctx.agile.rpc("list_sprints", program_code=args.program) or []
        active = [s for s in sprints if isinstance(s, dict) and s.get("status") == "active"]
        if not active:
            print(json.dumps({"ok": True, "idle": True, "reason": "no_active_approved_sprint"}))
            return 0
        sprint_id = str(active[0]["id"])
        wf_id = f"qa_{args.program.lower()}_{sprint_id[:12]}_{int(time.time())}"
        handle = enqueue_partitioned(
            QA_SPRINT_QUEUE_NAME,
            run_sprint_workflow,
            args.program,
            sprint_id,
            args.max_story_attempts,
            bool(args.uat_url),
            partition_key=args.program,
            workflow_id=wf_id,
        )
        res = handle.get_result()
        print(json.dumps({"workflow_id": wf_id, **res}, indent=2))
        return 0 if res.get("ok") else 1
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    sys.exit(main())
