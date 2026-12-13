"""Durable DBOS sprint runner wrapping sov_qa primitives in isolated PG17 schema wf_qa."""
from __future__ import annotations

import argparse
import hashlib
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

from .runtime import enqueue_partitioned, launch_service_dbos, make_queue, validate_schema_name

_STORY_CODE_RE = re.compile(r"^\s*([A-Z]{2,12}-\d+[A-Za-z0-9]*)\b")
QA_SPRINT_QUEUE_NAME = "qa_sprints"


def program_dbos_identity(program_code: str, schema: str | None = None) -> tuple[str, str, str, str]:
    """Derive isolated per-program (schema, service_name, queue_name, app_version) for DBOS."""
    raw = str(program_code or "").strip()
    slug = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    if not slug:
        raise ValueError("invalid_program_code")
    if slug != raw.lower():
        slug = f"{slug[:24]}_{hashlib.sha256(raw.upper().encode('utf-8')).hexdigest()[:6]}"
    target = str(schema or "").strip()
    return (
        validate_schema_name(f"wf_qa_{slug}" if (not target or target == "wf_qa") else target),
        f"sov-qa-loop-{slug}", f"{QA_SPRINT_QUEUE_NAME}_{slug}", f"sov-qa-{slug}-v1",
    )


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
    prior_delivery_fn: Any = None
    recover_pr_fn: Any = None
    select_sprint_fn: Any = None
    github_actions_app_id: int = 15368
    review_check_name: str = "sovworks-review"
    builder_github_token_file: Path | None = None
    reviewer_github_token_file: Path | None = None
    token_loader: Any = None
    gh_client_factory: Any = None
    program_code: str = ""


_CTX: QARuntimeContext | None = None


def set_qa_runtime(ctx: QARuntimeContext) -> None:
    """Register the process-local QA runtime context before launching DBOS."""
    global _CTX
    _CTX = ctx


def refresh_github_clients(ctx: QARuntimeContext) -> None:
    """Reload rotated GitHub App installation tokens from disk before GitHub API calls."""
    if ctx.token_loader is None or ctx.gh_client_factory is None:
        return
    for path_attr, client_attr in (("builder_github_token_file", "gh_builder"), ("reviewer_github_token_file", "gh_reviewer")):
        tok_file = getattr(ctx, path_attr)
        if tok_file is not None:
            fresh = ctx.token_loader(tok_file)
            if fresh != getattr(getattr(ctx, client_attr), "token", None):
                setattr(ctx, client_attr, ctx.gh_client_factory(fresh))


def _require_ctx(expected_program: str | None = None) -> QARuntimeContext:
    if _CTX is None:
        raise RuntimeError("qa_runtime_context_not_configured")
    if expected_program and _CTX.program_code.strip().upper() != expected_program.strip().upper():
        raise PermissionError(f"qa_runtime_program_mismatch:{_CTX.program_code or '<unbound>'}!={expected_program}")
    refresh_github_clients(_CTX)
    return _CTX


@DBOS.step()
def step_fetch_sprint_stories(sprint_id: str) -> list[dict[str, Any]]:
    return list(_require_ctx().agile.rpc("list_sprint_stories", sprint_id=sprint_id) or [])


@DBOS.step()
def step_lint_story(story_id: str) -> dict[str, Any]:
    return dict(_require_ctx().agile.rpc("lint_story", story_id=story_id) or {})


def load_execution_binding(path: Path, *, expected_program: str) -> dict[str, Any]:
    """Load and validate an immutable sov.sprint.binding@1 record written by sov-control."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != "sov.sprint.binding@1":
        raise ValueError("invalid_execution_binding_schema")
    if str(data.get("program") or "") != expected_program or not str(data.get("sprint_id") or "").strip():
        raise ValueError(f"execution_binding_program_mismatch:{data.get('program')}!={expected_program}")
    cpath_raw, want_sha = str(data.get("oracle_contract_path") or "").strip(), str(data.get("oracle_contract_sha256") or "").strip()
    if cpath_raw and want_sha:
        cpath = Path(cpath_raw)
        if not cpath.is_file() or hashlib.sha256(cpath.read_bytes()).hexdigest() != want_sha:
            raise ValueError("execution_binding_contract_sha_mismatch")
    return data


def _select_bound_sprint(sprints: list[dict[str, Any]], *, bound_sprint_id: str | None = None, select_fn: Any = None) -> tuple[dict[str, Any] | None, str]:
    fn = select_fn or importlib.import_module("sov_qa.loop").select_active_sprint
    return fn(sprints, bound_sprint_id=bound_sprint_id)


@DBOS.step()
def step_check_prior_delivery(story_id: str) -> dict[str, Any] | None:
    ctx = _require_ctx()
    return (ctx.prior_delivery_fn or importlib.import_module("sov_qa.loop").already_delivered)(ctx.agile, story_id, f"{ctx.owner}/{ctx.short}")


@DBOS.step()
def step_find_open_pr(story_id: str) -> dict[str, Any] | None:
    ctx = _require_ctx()
    return (ctx.recover_pr_fn or importlib.import_module("sov_qa.loop").recover_story_pr)(ctx.gh_builder, ctx.agile, ctx.owner, ctx.short, story_id)


@DBOS.step()
def step_transition_story(story_id: str, new_status: str) -> dict[str, Any]:
    return dict(_require_ctx().agile.rpc("transition_story", story_id=story_id, new_status=new_status) or {"ok": True})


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
            return {"ok": True, "status": "passed", "detail": "ci_passed"}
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
            return {"ok": False, "status": "failed", "detail": f"CI check '{ctx.ci_check}' failed:\n{(log_tail or summary)[-2000:]}"}
        time.sleep(5.0)
    return {"ok": False, "status": "timeout", "detail": f"ci_timeout: CI check '{ctx.ci_check}' timed out"}


@DBOS.step()
def step_review_pr(pr_number: int, review_id: str | None) -> dict[str, Any]:
    ctx = _require_ctx()
    rev: dict[str, Any] | None = None
    attempts = 0
    for _ in range(2):
        attempts += 1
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
    rev["review_attempts"] = attempts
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
    _require_ctx().agile.rpc("pause_sprint", sprint_id=sprint_id, reason=f"{reason}:{story_id}")
    return {"ok": False, "paused": True, "sprint_id": sprint_id, "story_id": story_id, "reason": reason}


def _new_telemetry() -> dict[str, Any]:
    return {
        "autonomous_completions": 0, "auto_recovered_failures": 0, "escalations_paused": 0,
        "neon_interventions": 0, "human_interventions": 0,
        "phase_timings_s": {"coding": 0.0, "ci_wait": 0.0, "review": 0.0, "ship": 0.0, "oracle": 0.0},
        "model_calls": {"author": 0, "review": 0, "oracle": 0},
    }


def _bump_phase(tel: dict[str, Any], phase: str, t0: float) -> None:
    tel["phase_timings_s"][phase] = round(float(tel["phase_timings_s"][phase]) + (time.monotonic() - t0), 4)


def _run_attempt_once(
    program_code: str,
    sprint_id: str,
    story: dict[str, Any],
    *,
    sid: str,
    attempt: int,
    open_pr: dict[str, Any] | None,
    pr_number: int | None,
    feedback: str,
    tel: dict[str, Any],
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None, int | None, str, dict[str, Any] | None]:
    if attempt == 1 and open_pr is not None:
        auth, pr_num = open_pr, int(open_pr["pr_number"])
    else:
        DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "author", "attempt": attempt})
        t0 = time.monotonic()
        auth = step_author_story(story, pr_number, feedback)
        _bump_phase(tel, "coding", t0)
        tel["model_calls"]["author"] += max(1, int(auth.get("rounds") or 1))
        if not auth.get("ok"):
            return "stop", auth, None, pr_number, str(auth.get("reason") or "author_failed"), None
        raw_pr = auth.get("pr_number")
        pr_num = int(raw_pr) if raw_pr is not None else None
        if pr_num is None:
            return "stop", auth, None, None, "missing_pr_number", None
    sync = step_mirror_sync()
    if not sync.get("ok"):
        return "sync_err", auth, None, pr_num, "mirror_sync_failed", sync
    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "ci", "pr_number": pr_num})
    t0 = time.monotonic()
    ci = step_wait_ci(str(auth["commit_sha"]))
    _bump_phase(tel, "ci_wait", t0)
    if not ci.get("ok"):
        detail = str(ci.get("detail") or "")
        is_timeout = ci.get("status") == "timeout" or (not ci.get("status") and detail.lower().startswith("ci_timeout:"))
        if is_timeout:
            return "ci_timeout", auth, None, pr_num, "ci_timeout", ci
        return "retry", auth, None, pr_num, detail, None
    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "review", "pr_number": pr_num})
    t0 = time.monotonic()
    rev = step_review_pr(pr_num, auth.get("review_id"))
    _bump_phase(tel, "review", t0)
    tel["model_calls"]["review"] += int(rev.get("review_attempts") or 1)
    return ("approved" if rev.get("approved") else "review_fail"), auth, rev, pr_num, str(rev.get("reason") or "changes_requested"), None


def _author_and_review_story(
    program_code: str,
    sprint_id: str,
    story: dict[str, Any],
    *,
    sid: str,
    open_pr: dict[str, Any] | None,
    max_story_attempts: int,
    tel: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int | None, str, dict[str, Any] | None, bool]:
    if open_pr is not None and open_pr.get("merged"):
        return open_pr, {"approved": True, "author_family": open_pr.get("author_family")}, int(open_pr["pr_number"]), "", None, True
    pr_number: int | None = None
    feedback, auth, rev, last_fail_reason, recovered = "", None, None, "author_failed", open_pr is not None
    for attempt in range(1, max(1, max_story_attempts) + 1):
        outcome, auth, rev, pr_number, detail, aux = _run_attempt_once(
            program_code, sprint_id, story, sid=sid, attempt=attempt, open_pr=open_pr, pr_number=pr_number, feedback=feedback, tel=tel,
        )
        if attempt > 1 or (auth and int(auth.get("rounds") or 1) > 1):
            recovered = True
        if outcome in ("approved", "stop", "sync_err", "ci_timeout"):
            return auth, rev, pr_number, detail, aux, recovered
        if outcome == "retry":
            last_fail_reason, feedback = "ci_failed", detail
            continue
        last_fail_reason = detail
        if (rev and rev.get("retryable")) or attempt >= max(1, max_story_attempts):
            break
        feedback = _review_feedback(rev or {})
    return auth, rev, pr_number, last_fail_reason, None, recovered


@DBOS.workflow()
def run_sprint_workflow(program_code: str, sprint_id: str, max_story_attempts: int = 2, has_uat: bool = True) -> dict[str, Any]:
    """Durable DBOS sprint workflow: executes every unverified story with step-level crash recovery."""
    _require_ctx(program_code)
    stories = step_fetch_sprint_stories(sprint_id)
    sprint_codes = {_story_code(s.get("title")) for s in stories} - {""}
    verified_codes = {_story_code(s.get("title")) for s in stories if s.get("status") in ("verified", "done")} - {""}
    processed, tel = [], _new_telemetry()

    def _pause(sid: str, reason: str, **extra: Any) -> dict[str, Any]:
        tel["escalations_paused"] += 1
        DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "paused", "reason": reason})
        base = step_pause_sprint(sprint_id, sid, reason)
        return {**base, "processed": processed, "sprint_telemetry": tel, **extra}

    for story in stories:
        if story.get("status") in ("verified", "done"):
            continue
        sid, cur_code, recovered_in_story = str(story["id"]), _story_code(story.get("title")), False
        DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "code": cur_code, "stage": "lint"})
        try:
            lint = step_lint_story(sid)
            if not lint.get("ok"):
                return _pause(sid, "story_lint_failed", lint=lint)

            prior = step_check_prior_delivery(sid) if story.get("status") == "in_review" else None
            pr_number: int | None = None
            merge_sha = delivery_id = author_family = None

            if prior is not None:
                merge_sha, delivery_id, author_family, recovered_in_story = prior["merge_sha"], prior["delivery_id"], prior["author_family"], True
            else:
                if story.get("status") == "backlog":
                    step_transition_story(sid, "ready")
                    story = {**story, "status": "ready"}
                open_pr = step_find_open_pr(sid) if story.get("status") == "in_review" else None
                auth, rev, pr_number, last_fail_reason, aux_err, recovered_in_story = _author_and_review_story(
                    program_code, sprint_id, story, sid=sid, open_pr=open_pr, max_story_attempts=max_story_attempts, tel=tel,
                )
                if aux_err is not None:
                    return _pause(sid, last_fail_reason, pr_number=pr_number, detail=aux_err.get("detail"))
                if not auth or not auth.get("ok") or not rev or not rev.get("approved") or pr_number is None:
                    if pr_number is not None:
                        step_label_pr_needs_mark(pr_number)
                    return _pause(sid, last_fail_reason, pr_number=pr_number, author=auth, review=rev)
                DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "ship", "pr_number": pr_number})
                t0 = time.monotonic()
                shipped = step_ship_pr(pr_number, sid, auth.get("review_id"))
                _bump_phase(tel, "ship", t0)
                if not shipped.get("delivered"):
                    return _pause(sid, str(shipped.get("reason") or "ship_failed"), ship=shipped)
                merge_sha, delivery_id, author_family = shipped["merge_sha"], shipped.get("delivery_id"), rev.get("author_family")

            sync = step_mirror_sync()
            if not sync.get("ok"):
                return _pause(sid, "mirror_sync_failed", pr_number=pr_number, detail=sync.get("detail"))

            if not has_uat:
                return _pause(sid, "verification_incomplete_no_uat_url", pr_number=pr_number, merge_sha=merge_sha, delivery_id=delivery_id)
            DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "oracle", "merge_sha": merge_sha})
            t0 = time.monotonic()
            tel["model_calls"]["oracle"] += 1
            oracle_res = step_run_oracle(sid, delivery_id, author_family, sorted(sprint_codes - verified_codes - ({cur_code} if cur_code else set())))
            _bump_phase(tel, "oracle", t0)
            if not oracle_res.get("ok") or not oracle_res.get("passed"):
                return _pause(sid, "oracle_failed", pr_number=pr_number, merge_sha=merge_sha, oracle=oracle_res)

            step_transition_story(sid, "verified")
            if cur_code:
                verified_codes.add(cur_code)
            tel["autonomous_completions"] += 1
            tel["auto_recovered_failures"] += int(recovered_in_story)
            processed.append({"story_id": sid, "pr_number": pr_number, "merge_sha": merge_sha, "delivery_id": delivery_id, "oracle": oracle_res})
        except Exception as exc:  # noqa: BLE001
            return _pause(sid, f"exception:{type(exc).__name__}", detail=str(exc))

    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "stage": "completed", "completed_count": len(processed)})
    return {
        "ok": True, "sprint_id": sprint_id, "completed_count": len(processed),
        "reviewer_agent_isolated": True, "processed": processed, "sprint_telemetry": tel,
    }


def _build_runtime_from_args(args: argparse.Namespace) -> QARuntimeContext:
    qa_author, qa_http, qa_loop, qa_oracle, qa_policy, qa_review, qa_ship = (
        importlib.import_module(f"sov_qa.{m}") for m in ("author", "http_util", "loop", "oracle", "policy", "review", "ship")
    )
    enrolled = qa_policy.load_enrolled_repos(Path(args.enrolled_repos))
    owner, short = qa_policy.assert_external_product_repo(args.repo, enrolled)
    author_tok = qa_http.load_token_file(args.agent_token_file)
    rev_tok = qa_http.load_token_file(args.reviewer_agent_token_file) if args.reviewer_agent_token_file else None
    if rev_tok is not None and rev_tok == author_tok:
        raise ValueError("reviewer_agent_token_must_differ_from_author")
    agent = qa_http.AgentClient(author_tok, base_url=args.agent_url)
    agile = qa_http.AgileClient(qa_http.load_token_file(args.agile_token_file), base_url=args.agile_url)
    if args.oracle_contract:
        qa_policy.load_validated_contract(Path(args.oracle_contract))
    return QARuntimeContext(
        repo_slug=args.repo, owner=owner, short=short, mirror_dir=Path(args.mirror_dir), push_url=args.push_url,
        enrolled=enrolled, agent=agent,
        reviewer_agent=qa_http.AgentClient(rev_tok, base_url=args.agent_url) if rev_tok is not None else agent,
        agile=agile,
        agile_reviewer=qa_http.AgileClient(qa_http.load_token_file(args.reviewer_agile_token_file), base_url=args.agile_url) if args.reviewer_agile_token_file else agile,
        gh_builder=qa_http.GitHubClient(qa_http.load_token_file(args.builder_github_token_file)),
        gh_reviewer=qa_http.GitHubClient(qa_http.load_token_file(args.reviewer_github_token_file)),
        review_app_id=args.review_app_id,
        mirror_sync_cmd=shlex.split(args.mirror_sync_cmd) if args.mirror_sync_cmd else None,
        ci_check=args.ci_check, uat_url=args.uat_url,
        uat_auth=qa_oracle.load_uat_auth(args.uat_auth_file) if args.uat_auth_file else None,
        oracle_contract_path=Path(args.oracle_contract) if args.oracle_contract else None,
        plan_out=Path(args.plan_out) if args.plan_out else None,
        ledger_path=Path(args.ledger_file) if args.ledger_file else None,
        provenance_dir=Path(args.provenance_dir) if args.provenance_dir else None,
        select={"model": args.select_model} if args.select_model else None,
        max_story_attempts=args.max_story_attempts, require_bwrap=not args.no_bwrap,
        author_fn=qa_author.author_story, review_fn=qa_review.review_pr, ship_fn=qa_ship.ship_pr,
        oracle_fn=qa_oracle.run_oracle, verify_checks_fn=qa_ship.verify_required_checks,
        prior_delivery_fn=qa_loop.already_delivered, recover_pr_fn=qa_loop.recover_story_pr,
        select_sprint_fn=qa_loop.select_active_sprint, github_actions_app_id=int(qa_ship.GITHUB_ACTIONS_APP_ID),
        review_check_name=str(qa_review.REVIEW_CHECK_NAME),
        builder_github_token_file=Path(args.builder_github_token_file),
        reviewer_github_token_file=Path(args.reviewer_github_token_file),
        token_loader=qa_http.load_token_file, gh_client_factory=qa_http.GitHubClient,
        program_code=str(args.program),
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="sov-workflow-qa")
    for req_opt in ("--dbos-dsn-file", "--program", "--repo", "--mirror-dir", "--push-url", "--agent-token-file", "--agile-token-file", "--builder-github-token-file", "--reviewer-github-token-file"):
        parser.add_argument(req_opt, required=True)
    for opt in ("--reviewer-agent-token-file", "--reviewer-agile-token-file", "--mirror-sync-cmd", "--uat-url", "--uat-auth-file", "--oracle-contract", "--execution-binding", "--sprint-id", "--plan-out", "--ledger-file", "--provenance-dir", "--select-model"):
        parser.add_argument(opt)
    for flag, kw in (
        ("--dbos-schema", {"default": "wf_qa"}), ("--enrolled-repos", {"default": "/etc/sovworks/enrolled-repos.json"}),
        ("--agent-url", {"default": "http://127.0.0.1:18790"}), ("--agile-url", {"default": "http://127.0.0.1:18780"}),
        ("--review-app-id", {"type": int, "required": True}), ("--ci-check", {"default": "test"}),
        ("--max-story-attempts", {"type": int, "default": 2}), ("--no-bwrap", {"action": "store_true"}),
    ):
        parser.add_argument(flag, **kw)  # type: ignore[arg-type]
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    bound_sprint_id: str | None = args.sprint_id
    if args.execution_binding:
        binding = load_execution_binding(Path(args.execution_binding), expected_program=args.program)
        bound_sprint_id = str(binding["sprint_id"])
        if binding.get("oracle_contract_path"):
            args.oracle_contract = str(binding["oracle_contract_path"])
    ctx = _build_runtime_from_args(args)
    set_qa_runtime(ctx)
    db_schema, svc_name, queue_name, app_ver = program_dbos_identity(args.program, args.dbos_schema)
    runtime = launch_service_dbos(svc_name, dsn_file=args.dbos_dsn_file, schema=db_schema, app_version=app_ver)
    make_queue(queue_name, partition_concurrency=1)
    try:
        # Wait for any recovered in-flight workflow for this program first
        for pending in DBOS.list_workflows(status=["PENDING", "ENQUEUED"], queue_name=queue_name):
            if pending.queue_partition_key == args.program:
                res = DBOS.retrieve_workflow(pending.workflow_id).get_result()
                print(json.dumps({"workflow_id": pending.workflow_id, "recovered": True, **res}, indent=2))
                return 0 if res.get("ok") else 1

        sprints = ctx.agile.rpc("list_sprints", program_code=args.program) or []
        sprint, sprint_reason = _select_bound_sprint(sprints, bound_sprint_id=bound_sprint_id, select_fn=ctx.select_sprint_fn)
        if sprint is None:
            is_idle = sprint_reason == "no_active_approved_sprint"
            print(json.dumps({"ok": is_idle, "idle": is_idle, "reason": sprint_reason}))
            return 0 if is_idle else 1
        sprint_id = str(sprint["id"])
        wf_id = f"qa_{args.program.lower()}_{sprint_id[:12]}_{int(time.time())}"
        handle = enqueue_partitioned(
            queue_name,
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
