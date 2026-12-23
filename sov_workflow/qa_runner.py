"""Durable DBOS sprint runner wrapping sov_qa primitives in isolated PG17 schema wf_qa."""
from __future__ import annotations

import importlib
import inspect
import json
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

from dbos import DBOS

from .author_memory import prepare_author_memory
from .runtime import (
    apply_execution_binding,
    build_qa_runtime_kwargs,
    build_sprint_autonomy_from_agile,
    bump_phase,
    collect_stage_usage,
    consume_repair_budget_in_agile,
    enqueue_partitioned,
    launch_service_dbos,
    load_execution_binding,  # noqa: F401
    load_prior_brief_from_agile,
    make_queue,
    new_sprint_telemetry,
    parse_qa_args,
    program_dbos_identity,  # noqa: F401
    refresh_github_clients,
    review_feedback,
    utc_now_iso,
)

_STORY_CODE_RE = re.compile(r"^\s*([A-Z]{2,12}-\d+[A-Za-z0-9]*)\b")
QA_SPRINT_QUEUE_NAME = "qa_sprints"


def _story_code(title: object) -> str:
    return m.group(1) if (m := _STORY_CODE_RE.match(str(title or ""))) else ""


_QA_CTX_DEFAULTS: dict[str, Any] = {
    "mirror_sync_cmd": None, "reviewer_id": "sovworks-review", "ci_check": "test",
    "uat_url": None, "uat_auth": None, "oracle_contract_path": None, "plan_out": None,
    "ledger_path": None, "provenance_dir": None, "select": None, "ci_timeout_s": 300.0,
    "max_story_attempts": 2, "require_bwrap": True, "author_fn": None, "review_fn": None,
    "ship_fn": None, "oracle_fn": None, "verify_checks_fn": None, "prior_delivery_fn": None,
    "recover_pr_fn": None, "select_sprint_fn": None, "rebase_fn": None, "classify_oracle_fn": None,
    "replay_plan_fn": None, "github_actions_app_id": 15368, "review_check_name": "sovworks-review",
    "builder_github_token_file": None, "reviewer_github_token_file": None,
    "token_loader": None, "gh_client_factory": None, "program_code": "",
    "execution_mode": "autonomous_sprint", "stop_before_merge": False,
    "enable_phase3_recovery": False, "review_profile": "standard",
    "author_call_timeout_s": None,
}


class QARuntimeContext(SimpleNamespace):
    """Process-local secret & client context (NEVER serialized into DBOS PostgreSQL state)."""

    author_memory_records: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None
    author_memory_caller: str = ""
    author_memory_role_id: str = "author"
    author_memory_max_chars: int = 1600
    author_memory_now_utc: str | None = None

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**{**_QA_CTX_DEFAULTS, **kwargs})


_CTX: QARuntimeContext | None = None


def set_qa_runtime(ctx: QARuntimeContext) -> None:
    """Register the process-local QA runtime context before launching DBOS."""
    global _CTX
    _CTX = ctx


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


@DBOS.step()
def step_load_prior_brief(story_ids: list[str]) -> str:
    return load_prior_brief_from_agile(_require_ctx().agile, story_ids)


@DBOS.step()
def step_prepare_author_memory(program_code: str, base_brief: str) -> dict[str, Any]:
    ctx = _require_ctx(program_code)
    if ctx.author_memory_records is None:
        return {"decision_brief": base_brief, "receipt": None}
    prepared = prepare_author_memory(
        ctx.author_memory_records, program=program_code,
        caller=ctx.author_memory_caller or str(getattr(ctx, "author_family", None) or "author"),
        role_id=ctx.author_memory_role_id, base_brief=base_brief,
        now_utc=ctx.author_memory_now_utc, max_total_chars=ctx.author_memory_max_chars,
    )
    return {"decision_brief": prepared["decision_brief"], "receipt": prepared["receipt"]}


def _select_bound_sprint(sprints: list[dict[str, Any]], *, bound_sprint_id: str | None = None, select_fn: Any = None) -> tuple[dict[str, Any] | None, str]:
    fn = select_fn or importlib.import_module("sov_qa.loop").select_active_sprint
    return fn(sprints, bound_sprint_id=bound_sprint_id)


@DBOS.step()
def step_check_prior_delivery(story_id: str) -> dict[str, Any] | None:
    ctx = _require_ctx()
    return (ctx.prior_delivery_fn or importlib.import_module("sov_qa.loop").already_delivered)(ctx.agile, story_id, f"{ctx.owner}/{ctx.short}")


def _supports_kw(fn: Any, name: str) -> bool:
    return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name for p in inspect.signature(fn).parameters.values())


@DBOS.step()
def step_find_open_pr(story_id: str, branch_name: str = "") -> dict[str, Any] | None:
    ctx = _require_ctx()
    fn = ctx.recover_pr_fn or importlib.import_module("sov_qa.loop").recover_story_pr
    if branch_name:
        return fn(ctx.gh_builder, ctx.agile, ctx.owner, ctx.short, story_id, branch_name=branch_name) if _supports_kw(fn, "branch_name") else None
    return fn(ctx.gh_builder, ctx.agile, ctx.owner, ctx.short, story_id)


@DBOS.step()
def step_transition_story(story_id: str, new_status: str) -> dict[str, Any]:
    return dict(_require_ctx().agile.rpc("transition_story", story_id=story_id, new_status=new_status) or {"ok": True})


@DBOS.step()
def step_author_story(
    story: dict[str, Any], pr_number: int | None, feedback: str, decision_brief: str = "",
    base_branch: str = "main", parent_commit_sha: str = "", branch_name: str = "", require_red_green: bool = False,
    max_rounds: int | None = None,
) -> dict[str, Any]:
    ctx = _require_ctx()
    extra: dict[str, Any] = {
        k: v for k, v in (
            ("base_branch", base_branch if base_branch and base_branch != "main" else ""),
            ("parent_commit_sha", parent_commit_sha), ("branch_name", branch_name),
            ("require_red_green", True if require_red_green else None), ("max_rounds", max_rounds),
        ) if v
    }
    if any(not _supports_kw(ctx.author_fn, k) for k in extra):
        return {"ok": False, "reason": "author_fn_missing_phase3_kwargs"}
    if ctx.execution_mode != "autonomous_sprint" or decision_brief:
        extra.update({"execution_mode": ctx.execution_mode, "decision_brief": decision_brief})
    if ctx.author_call_timeout_s is not None and _supports_kw(ctx.author_fn, "call_timeout_s"):
        extra["call_timeout_s"] = int(ctx.author_call_timeout_s)
    wf_id = str(getattr(DBOS, "workflow_id", None) or "").strip()
    step_id = str(getattr(DBOS, "step_id", None) or "").strip()
    if wf_id and _supports_kw(ctx.author_fn, "operation_id"):
        extra["operation_id"] = wf_id
        if _supports_kw(ctx.author_fn, "step_id"):
            extra["step_id"] = step_id or f"author:{story.get('id') or ''}"
    return dict(
        ctx.author_fn(
            story, repo_slug=ctx.repo_slug, mirror_dir=ctx.mirror_dir, push_url=ctx.push_url,
            enrolled=ctx.enrolled, agent=ctx.agent, agile=ctx.agile, gh=ctx.gh_builder,
            pr_number=pr_number, select=ctx.select, require_bwrap=ctx.require_bwrap,
            initial_feedback=feedback, **extra,
        )
    )


@DBOS.step()
def step_try_clean_rebase(branch: str, base_branch: str = "main") -> dict[str, Any]:
    ctx = _require_ctx()
    fn = ctx.rebase_fn or getattr(importlib.import_module("sov_qa.ship"), "try_clean_rebase", None)
    return {"ok": False, "reason": "rebase_helper_unavailable"} if fn is None else dict(
        fn(ctx.mirror_dir, push_url=ctx.push_url, branch=branch, base_branch=base_branch, git_token=getattr(ctx.gh_builder, "token", None))
    )


@DBOS.step()
def step_consume_repair_budget(story_id: str, kind: str, detail: str, max_attempts: int = 1) -> dict[str, Any]:
    return consume_repair_budget_in_agile(_require_ctx().agile, story_id, kind, detail, max_attempts=max_attempts)


@DBOS.step()
def step_replay_pinned_checks(checks: list[dict[str, Any]]) -> dict[str, Any]:
    ctx = _require_ctx()
    fn = ctx.replay_plan_fn or getattr(importlib.import_module("sov_qa.oracle"), "replay_qa_plan", None)
    return {"ok": False, "reason": "replay_helper_unavailable"} if (fn is None or not ctx.uat_url) else dict(fn({"checks": checks}, ctx.uat_url, uat_auth=ctx.uat_auth))


@DBOS.step()
def step_autonomy_report(sprint_id: str, stories: list[dict[str, Any]]) -> dict[str, Any]:
    return build_sprint_autonomy_from_agile(_require_ctx().agile, sprint_id, stories)


@DBOS.step()
def step_mirror_sync() -> dict[str, Any]:
    ctx = _require_ctx()
    if not ctx.mirror_sync_cmd:
        return {"ok": True, "detail": ""}
    proc = subprocess.run(ctx.mirror_sync_cmd, check=False, text=True, capture_output=True, timeout=60)
    return {"ok": True, "detail": ""} if proc.returncode == 0 else {
        "ok": False, "detail": (proc.stderr or proc.stdout or "").strip()[-400:] or f"rc={proc.returncode}",
    }


@DBOS.step()
def step_wait_ci(sha: str) -> dict[str, Any]:
    deadline = time.monotonic() + (ctx := _require_ctx()).ci_timeout_s
    while time.monotonic() < deadline:
        runs = ctx.gh_builder.list_check_runs(ctx.owner, ctx.short, sha)
        if ctx.verify_checks_fn(runs, required_checks={ctx.ci_check: {ctx.github_actions_app_id}})[0]:
            return {"ok": True, "status": "passed", "detail": "ci_passed"}
        if failed := [c for c in runs if c.get("name") == ctx.ci_check and c.get("app_id") == ctx.github_actions_app_id and c.get("status") == "completed" and c.get("conclusion") != "success"]:
            job_id = int(failed[-1].get("id") or 0)
            detail = (ctx.gh_builder.get_job_logs(ctx.owner, ctx.short, job_id) if job_id and hasattr(ctx.gh_builder, "get_job_logs") else "") or str(failed[-1].get("output_summary") or (failed[-1].get("output") or {}).get("summary") or failed[-1].get("conclusion") or "failed")
            return {"ok": False, "status": "failed", "detail": f"CI check '{ctx.ci_check}' failed:\n{detail[-2000:]}"}
        time.sleep(5.0)
    return {"ok": False, "status": "timeout", "detail": f"ci_timeout: CI check '{ctx.ci_check}' timed out"}


def _review_call_kwargs(
    ctx: QARuntimeContext,
    *,
    pr_number: int,
    review_id: str | None,
    task_key: str | None,
    expected_head_sha: str | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "repo_slug": ctx.repo_slug, "pr_number": pr_number, "enrolled": ctx.enrolled,
        "gh": ctx.gh_reviewer, "agent": ctx.reviewer_agent, "agile": ctx.agile_reviewer,
        "review_id": review_id, "reviewer_id": ctx.reviewer_id, "ledger_path": ctx.ledger_path,
    }
    try:
        params = inspect.signature(ctx.review_fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params, has_varkw = {}, False
    for name, val in (
        ("task_key", task_key),
        ("expected_head_sha", expected_head_sha),
        ("review_profile", getattr(ctx, "review_profile", "standard")),
    ):
        if val is not None and (has_varkw or name in params):
            kwargs[name] = val
    return kwargs


@DBOS.step()
def step_review_pr(
    pr_number: int,
    review_id: str | None,
    task_key: str | None = None,
    expected_head_sha: str | None = None,
) -> dict[str, Any]:
    ctx, rev = _require_ctx(), {}
    kwargs = _review_call_kwargs(
        ctx, pr_number=pr_number, review_id=review_id, task_key=task_key, expected_head_sha=expected_head_sha,
    )
    for attempts in (1, 2):
        rev = {**ctx.review_fn(**kwargs), "review_attempts": attempts}
        if rev.get("approved") or rev.get("stop_automatic_calls") or rev.get("escalate_to_architect") or not rev.get("retryable"):
            break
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


def _record_author_result(tel: dict[str, Any], auth: dict[str, Any], t0: float) -> None:
    bump_phase(tel, "coding", t0)
    tel["model_calls"]["author"] += max(1, int(auth.get("rounds") or 1))
    # Author callbacks can echo their input into paused or pre-merge results.
    if "author_memory" in tel:
        auth.pop("decision_brief", None)


def _timed_author_step(
    tel: dict[str, Any], sid: str, attempt: int | str, *args: Any,
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        auth = step_author_story(*args)
    except Exception as exc:
        end = time.monotonic()
        bump_phase(tel, "coding", t0, now=end)
        tel.setdefault("author_attempt_exceptions", []).append({
            "story_id": sid, "attempt": attempt, "outcome": "exception",
            "error_type": type(exc).__name__, "duration_s": end - t0,
            "provider_call_count": "unknown",
        })
        tel["unknown_author_calls"] = tel.get("unknown_author_calls", 0) + 1
        raise
    _record_author_result(tel, auth, t0)
    return auth


def _author_step_or_reuse(
    program_code: str, sprint_id: str, story: dict[str, Any], *, sid: str, attempt: int,
    open_pr: dict[str, Any] | None, pr_number: int | None, feedback: str, decision_brief: str,
    tel: dict[str, Any], base_branch: str = "main", parent_commit_sha: str = "",
) -> tuple[str | None, dict[str, Any], int | None, str]:
    if attempt == 1 and open_pr is not None:
        return None, open_pr, int(open_pr["pr_number"]), ""
    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "author", "attempt": attempt})
    auth = _timed_author_step(tel, sid, attempt, story, pr_number, feedback, decision_brief, base_branch, parent_commit_sha)
    collect_stage_usage(tel, stage="author", items=auth.get("usage"))
    if not auth.get("ok"):
        return "stop", auth, pr_number, str(auth.get("reason") or "author_failed")
    return ("stop", auth, None, "missing_pr_number") if auth.get("pr_number") is None else (None, auth, int(auth["pr_number"]), "")


def _extract_architect_decision(
    ctx: QARuntimeContext, sid: str, reason: str, extra: dict[str, Any],
) -> dict[str, Any] | None:
    rev = extra.get("review")
    if not isinstance(rev, dict):
        for key in ("ship", "oracle"):
            nested = extra.get(key)
            if isinstance(nested, dict) and isinstance(nested.get("repair_review"), dict):
                rev = nested["repair_review"]
                break
    if not isinstance(rev, dict):
        return None
    if isinstance(rev.get("architect_decision"), dict):
        return dict(rev["architect_decision"])
    if not (rev.get("stop_automatic_calls") or rev.get("escalate_to_architect")):
        return None
    return {
        "next_owner": "architect",
        "reason": str(rev.get("reason") or reason),
        "task_key": str(rev.get("task_key") or f"{ctx.owner}/{ctx.short}:story:{sid}"),
        "head_sha": rev.get("head_sha"),
        "stop_automatic_calls": True,
    }


def _classify_review_outcome(rev: dict[str, Any]) -> tuple[str, str, int]:
    calls = 0 if (rev.get("stop_automatic_calls") and not rev.get("seats")) else int(rev.get("review_attempts") or 1)
    if rev.get("approved"):
        return "approved", str(rev.get("reason") or "approved"), calls
    outcome = "review_stop" if (rev.get("stop_automatic_calls") or rev.get("escalate_to_architect")) else "review_fail"
    return outcome, str(rev.get("reason") or "changes_requested"), calls


def _verify_and_review_pr(
    program_code: str, sprint_id: str, sid: str, pr_num: int, sha: str, review_id: str | None, tel: dict[str, Any],
) -> tuple[str, dict[str, Any] | None, str, dict[str, Any] | None]:
    if not (sync := step_mirror_sync()).get("ok"):
        return "sync_err", None, "mirror_sync_failed", sync
    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "ci", "pr_number": pr_num})
    t0 = time.monotonic()
    ci = step_wait_ci(sha)
    bump_phase(tel, "ci_wait", t0)
    if not ci.get("ok"):
        is_to = ci.get("status") == "timeout" or (not ci.get("status") and str(ci.get("detail") or "").lower().startswith("ci_timeout:"))
        return ("ci_timeout", None, "ci_timeout", ci) if is_to else ("retry", None, str(ci.get("detail") or ""), None)
    ctx = _require_ctx()
    task_key = f"{ctx.owner}/{ctx.short}:story:{sid}"
    DBOS.set_event("progress", {"program": program_code, "sprint_id": sprint_id, "story_id": sid, "stage": "review", "pr_number": pr_num})
    t0 = time.monotonic()
    rev = step_review_pr(pr_num, review_id, task_key, sha)
    bump_phase(tel, "review", t0)
    outcome, reason, calls = _classify_review_outcome(rev)
    tel["model_calls"]["review"] += calls
    collect_stage_usage(tel, stage="review", items=rev.get("seats"))
    return outcome, rev, reason, None


def _run_attempt_once(
    program_code: str, sprint_id: str, story: dict[str, Any], *, sid: str, attempt: int,
    open_pr: dict[str, Any] | None, pr_number: int | None, feedback: str, decision_brief: str,
    tel: dict[str, Any], base_branch: str = "main", parent_commit_sha: str = "",
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None, int | None, str, dict[str, Any] | None]:
    err_kind, auth, pr_num, err_msg = _author_step_or_reuse(
        program_code, sprint_id, story, sid=sid, attempt=attempt, open_pr=open_pr,
        pr_number=pr_number, feedback=feedback, decision_brief=decision_brief, tel=tel,
        base_branch=base_branch, parent_commit_sha=parent_commit_sha,
    )
    if err_kind is not None or pr_num is None:
        return err_kind or "stop", auth, None, pr_num, err_msg, None
    outcome, rev, detail, aux = _verify_and_review_pr(program_code, sprint_id, sid, pr_num, str(auth["commit_sha"]), auth.get("review_id"), tel)
    return outcome, auth, rev, pr_num, detail, aux


def _author_and_review_story(
    program_code: str, sprint_id: str, story: dict[str, Any], *, sid: str,
    open_pr: dict[str, Any] | None, max_story_attempts: int, decision_brief: str, tel: dict[str, Any],
    base_branch: str = "main", parent_commit_sha: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int | None, str, dict[str, Any] | None, bool]:
    if open_pr is not None and open_pr.get("merged"):
        return open_pr, {"approved": True, "author_family": open_pr.get("author_family")}, int(open_pr["pr_number"]), "", None, True
    pr_number, feedback, auth, rev, last_fail_reason, recovered, limit = None, "", None, None, "author_failed", open_pr is not None, max(1, max_story_attempts)
    for attempt in range(1, limit + 1):
        outcome, auth, rev, pr_number, detail, aux = _run_attempt_once(
            program_code, sprint_id, story, sid=sid, attempt=attempt, open_pr=open_pr,
            pr_number=pr_number, feedback=feedback, decision_brief=decision_brief, tel=tel,
            base_branch=base_branch, parent_commit_sha=parent_commit_sha,
        )
        recovered = recovered or attempt > 1 or bool(auth and int(auth.get("rounds") or 1) > 1)
        if outcome in ("approved", "stop", "sync_err", "ci_timeout", "review_stop"):
            return auth, rev, pr_number, detail, aux, recovered
        if outcome == "retry":
            last_fail_reason, feedback = "ci_failed", detail
            continue
        last_fail_reason = detail
        if (rev and (rev.get("retryable") or rev.get("stop_automatic_calls") or rev.get("escalate_to_architect"))) or attempt >= limit:
            break
        feedback = review_feedback(rev or {})
    return auth, rev, pr_number, last_fail_reason, None, recovered


def _review_and_ship_repair(
    program_code: str, sprint_id: str, *, sid: str, pr_number: int, sha: str, review_id: str | None,
    needs_review: bool, prefix: str, tel: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    if needs_review:
        outcome, rev, detail, _ = _verify_and_review_pr(program_code, sprint_id, sid, pr_number, sha, review_id, tel)
        if outcome != "approved":
            return {"repair_review": rev, "detail": detail}, f"{prefix}_{outcome}"
    t0 = time.monotonic()
    shipped = step_ship_pr(pr_number, sid, review_id)
    bump_phase(tel, "ship", t0)
    return (shipped, None) if shipped.get("delivered") else (shipped, str(shipped.get("reason") or f"{prefix}_ship_failed"))


def _run_repair_author(
    story: dict[str, Any], *, pr_number: int | None, feedback: str, decision_brief: str,
    branch: str, require_red_green: bool, tel: dict[str, Any],
) -> dict[str, Any]:
    return _timed_author_step(
        tel, str(story.get("id", "")), "repair", story, pr_number, feedback, decision_brief,
        "main", "", branch, require_red_green, 1,
    )


def _ship_with_conflict_recovery(
    ctx: QARuntimeContext, program_code: str, sprint_id: str, story: dict[str, Any], *, sid: str, pr_number: int,
    branch: str, review_id: str | None, decision_brief: str, tel: dict[str, Any],
) -> tuple[dict[str, Any], bool, str | None]:
    t0 = time.monotonic()
    shipped = step_ship_pr(pr_number, sid, review_id)
    bump_phase(tel, "ship", t0)
    if not ctx.enable_phase3_recovery or shipped.get("delivered") or shipped.get("reason") not in ("merge_conflict", "branch_behind"):
        return shipped, False, None
    reb = step_try_clean_rebase(branch, "main")
    if reb.get("ok"):
        new_sha, rev_id = str(reb["rebased_sha"]), None
    else:
        if not (budget := step_consume_repair_budget(sid, "conflict", str(reb.get("conflict_files") or shipped.get("reason")), 1)).get("allowed"):
            return {**shipped, "budget": budget}, False, "conflict_repair_exhausted"
        auth = _run_repair_author(
            story, pr_number=pr_number,
            feedback=f"Resolve real merge conflict against origin/main (files: {reb.get('conflict_files') or 'unknown'}) preserving story intent and keeping all tests passing.",
            decision_brief=decision_brief, branch=branch, require_red_green=False, tel=tel,
        )
        if not auth.get("ok"):
            return {**shipped, "repair_author": auth}, False, "conflict_repair_failed"
        new_sha, rev_id = str(auth["commit_sha"]), auth.get("review_id")
    retried, err = _review_and_ship_repair(
        program_code, sprint_id, sid=sid, pr_number=pr_number, sha=new_sha, review_id=rev_id,
        needs_review=True, prefix="conflict_repair", tel=tel,
    )
    return (retried, True, None) if err is None else ({**shipped, **retried}, False, err if err.startswith("conflict_repair_") else "conflict_repair_exhausted")


def _resolve_oracle_repair_pr(
    story: dict[str, Any], *, sid: str, detail: str, decision_brief: str, tel: dict[str, Any],
) -> tuple[int | None, str, str | None, bool, dict[str, Any] | None, str | None]:
    rbranch = f"repair/{sid[:12]}-r1"
    if (existing := step_find_open_pr(sid, rbranch)) is not None:
        return int(existing["pr_number"]), str(existing.get("commit_sha") or ""), existing.get("review_id"), not bool(existing.get("merged")), None, None
    if not (budget := step_consume_repair_budget(sid, "oracle", detail, 1)).get("allowed"):
        return None, "", None, False, {"budget": budget}, "oracle_repair_exhausted"
    auth = _run_repair_author(
        story, pr_number=None,
        feedback=f"Fix reproduced live Oracle product defect (keep original acceptance case unchanged; add regression test that fails before fix and passes after):\n{detail}",
        decision_brief=decision_brief, branch=rbranch, require_red_green=True, tel=tel,
    )
    if not auth.get("ok") or auth.get("pr_number") is None:
        return None, "", None, False, {"repair_author": auth}, "oracle_repair_failed"
    return int(auth["pr_number"]), str(auth["commit_sha"]), auth.get("review_id"), True, None, None


def _run_timed_oracle(
    sid: str, delivery_id: str | None, author_family: str | None, deferred: list[str], tel: dict[str, Any],
) -> dict[str, Any]:
    t0 = time.monotonic()
    tel["model_calls"]["oracle"] += 1
    res = step_run_oracle(sid, delivery_id, author_family, deferred)
    bump_phase(tel, "oracle", t0)
    return res


def _verify_pinned_and_rerun_oracle(
    pinned_checks: list[dict[str, Any]], *, sid: str, repaired_sha: str, repaired_del: str | None,
    author_family: str | None, deferred: list[str], tel: dict[str, Any],
) -> tuple[dict[str, Any], str | None, str | None, bool, str | None]:
    pinned_res = step_replay_pinned_checks(pinned_checks)
    if not pinned_res.get("ok"):
        return {"ok": True, "passed": False, "repaired_build_sha": repaired_sha, "pinned_replay": pinned_res}, repaired_sha, repaired_del, False, "oracle_pinned_case_still_failing"
    oracle_2 = _run_timed_oracle(sid, repaired_del, author_family, deferred, tel)
    oracle_2.update({"repaired_build_sha": repaired_sha, "pinned_replay": pinned_res})
    passed2 = bool(oracle_2.get("ok") and oracle_2.get("passed"))
    return oracle_2, repaired_sha, repaired_del, passed2, (None if passed2 else "oracle_repair_exhausted")


def _oracle_with_bounded_repair(
    ctx: QARuntimeContext, program_code: str, sprint_id: str, story: dict[str, Any], *,
    sid: str, merge_sha: str | None, delivery_id: str | None, author_family: str | None,
    deferred: list[str], decision_brief: str, tel: dict[str, Any],
) -> tuple[dict[str, Any], str | None, str | None, bool, str | None]:
    oracle_res = _run_timed_oracle(sid, delivery_id, author_family, deferred, tel)
    if not ctx.enable_phase3_recovery or (oracle_res.get("ok") and oracle_res.get("passed")):
        return oracle_res, merge_sha, delivery_id, False, None
    if (classify := ctx.classify_oracle_fn or getattr(importlib.import_module("sov_qa.quality_gate"), "classify_oracle_failure", None)) is None:
        return oracle_res, merge_sha, delivery_id, False, "oracle_classifier_unavailable"
    cls, eligible, detail = classify(oracle_res)
    if not eligible:
        return oracle_res, merge_sha, delivery_id, False, f"oracle_{cls}"
    if not (pinned_checks := list(oracle_res.get("failed_checks") or [])):
        return oracle_res, merge_sha, delivery_id, False, "oracle_not_reproducible_no_pinned_checks"
    rpr, rsha, rev_id, needs_review, extra, err = _resolve_oracle_repair_pr(story, sid=sid, detail=detail, decision_brief=decision_brief, tel=tel)
    if err or rpr is None:
        return {**oracle_res, **(extra or {})}, merge_sha, delivery_id, False, err or "oracle_repair_failed"
    rship, ship_err = _review_and_ship_repair(
        program_code, sprint_id, sid=sid, pr_number=rpr, sha=rsha, review_id=rev_id,
        needs_review=needs_review, prefix="oracle_repair", tel=tel,
    )
    if ship_err is not None:
        return {**oracle_res, **rship}, merge_sha, delivery_id, False, ship_err
    repaired_sha, repaired_del = str(rship["merge_sha"]), rship.get("delivery_id")
    if not step_mirror_sync().get("ok"):
        return {**oracle_res, "repaired_build_sha": repaired_sha}, repaired_sha, repaired_del, False, "mirror_sync_failed"
    return _verify_pinned_and_rerun_oracle(
        pinned_checks, sid=sid, repaired_sha=repaired_sha, repaired_del=repaired_del,
        author_family=author_family, deferred=deferred, tel=tel,
    )


class _SprintRun:
    """Workflow-local state reconstructed from durable steps on every replay."""

    def __init__(self, program_code: str, sprint_id: str, max_story_attempts: int, has_uat: bool, stop_before_merge: bool):
        self.program_code, self.sprint_id = program_code, sprint_id
        self.max_story_attempts, self.has_uat = max_story_attempts, has_uat
        self.ctx = _require_ctx(program_code)
        self.effective_stop = bool(stop_before_merge or self.ctx.stop_before_merge)
        self.stories = step_fetch_sprint_stories(sprint_id)
        completed = [s for s in self.stories if s.get("status") in ("verified", "done")]
        self.sprint_codes = {_story_code(s.get("title")) for s in self.stories} - {""}
        self.verified_codes = {_story_code(s.get("title")) for s in completed} - {""}
        self.completed_story_ids = [str(s["id"]) for s in completed]
        self.processed: list[dict[str, Any]] = []
        self.tel = new_sprint_telemetry(self.ctx.execution_mode)
        self.parent_branch, self.parent_sha = "main", ""
        self.snapshot: dict[str, Any] | None = None

    def _story_brief(self) -> str:
        """Pin opt-in briefs across stories, retaining per-story prior decisions by default."""
        if self.snapshot is not None and self.snapshot["receipt"] is not None:
            return self.snapshot["decision_brief"]
        prior_brief = ""
        if self.ctx.execution_mode == "architect_direct" and self.completed_story_ids:
            prior_brief = step_load_prior_brief(self.completed_story_ids)
        if self.snapshot is not None:
            return prior_brief
        self.snapshot = step_prepare_author_memory(self.program_code, prior_brief)
        if self.snapshot["receipt"] is not None:
            self.tel["author_memory"] = self.snapshot["receipt"]
        return self.snapshot["decision_brief"]

    def _finalize_autonomy(self) -> dict[str, Any]:
        rep = step_autonomy_report(self.sprint_id, self.stories)
        self.tel["human_interventions"] = max(
            int(self.tel.get("human_interventions") or 0), int(rep.get("assisted_episode_count") or 0),
        )
        if (
            self.tel.get("author_call_accounting") == "unknown"
            or self.tel.get("author_attempt_exceptions")
            or self.tel.get("unknown_author_calls")
        ):
            rep.update(accounting_status="unknown", autonomy_status="unknown", is_assisted_sprint=None)
        if self.tel["human_interventions"] > 0 or int(self.tel.get("neon_interventions") or 0) > 0:
            rep.update(autonomy_status="assisted", is_assisted_sprint=True)
        return rep

    def _progress(self, stage: str, **details: Any) -> None:
        DBOS.set_event("progress", {"program": self.program_code, "sprint_id": self.sprint_id, "stage": stage, **details})

    def _pause(self, sid: str, reason: str, **extra: Any) -> dict[str, Any]:
        self.tel["escalations_paused"] += 1
        self.tel["finished_at"] = utc_now_iso()
        decision = _extract_architect_decision(self.ctx, sid, reason, extra)
        next_owner = "architect" if (decision is not None or self.ctx.execution_mode == "architect_direct") else "operator"
        blocker = {"reason": reason, "next_owner": next_owner}
        architect = {"architect_decision": decision} if decision is not None else {}
        self._progress("paused", story_id=sid, reason=reason, **architect)
        base = step_pause_sprint(self.sprint_id, sid, reason)
        return {
            **base, "blocker": blocker, **architect, "processed": self.processed,
            "sprint_telemetry": self.tel, "autonomy_report": self._finalize_autonomy(), **extra,
        }

    def _complete(self, sid: str, recovered: bool, **details: Any) -> None:
        self.completed_story_ids.append(sid)
        self.tel["autonomous_completions"] += 1
        self.tel["auto_recovered_failures"] += int(recovered)
        self.processed.append({"story_id": sid, **details})

    def _verify(
        self, story: dict[str, Any], sid: str, decision_brief: str, pr_number: int | None,
        merge_sha: str | None, delivery_id: str | None, author_family: str | None, recovered: bool,
    ) -> dict[str, Any] | None:
        story["merged"] = True
        self.tel["outcomes"]["integrated"] += 1
        cur_code = _story_code(story.get("title"))
        if not (sync := step_mirror_sync()).get("ok"):
            return self._pause(sid, "mirror_sync_failed", pr_number=pr_number, detail=sync.get("detail"))
        if not self.has_uat:
            return self._pause(sid, "verification_incomplete_no_uat_url", pr_number=pr_number, merge_sha=merge_sha, delivery_id=delivery_id)
        self._progress("oracle", story_id=sid, merge_sha=merge_sha)
        oracle_res, merge_sha, delivery_id, orc_rec, orc_err = _oracle_with_bounded_repair(
            self.ctx, self.program_code, self.sprint_id, story, sid=sid, merge_sha=merge_sha, delivery_id=delivery_id,
            author_family=author_family, deferred=sorted(self.sprint_codes - self.verified_codes - {cur_code}),
            decision_brief=decision_brief, tel=self.tel,
        )
        recovered = recovered or orc_rec
        if orc_err or not oracle_res.get("ok") or not oracle_res.get("passed"):
            return self._pause(sid, orc_err or "oracle_failed", pr_number=pr_number, merge_sha=merge_sha, oracle=oracle_res)

        step_transition_story(sid, "verified")
        story["status"] = "verified"
        if cur_code:
            self.verified_codes.add(cur_code)
        self.tel["outcomes"]["acceptance_verified"] += 1
        self._complete(sid, recovered, pr_number=pr_number, merge_sha=merge_sha, delivery_id=delivery_id, oracle=oracle_res)
        return None

    def _ship(
        self, story: dict[str, Any], sid: str, decision_brief: str, pr_number: int,
        auth: dict[str, Any], rev: dict[str, Any], recovered: bool,
    ) -> dict[str, Any] | None:
        branch = str(auth.get("branch") or f"story/{sid[:12]}")
        if self.effective_stop:
            self.parent_branch, self.parent_sha = branch, str(auth.get("commit_sha") or "")
            story["stopped_before_merge"] = True
            self._complete(
                sid, recovered, pr_number=pr_number, pr_url=auth.get("pr_url"),
                branch=branch, base_branch=auth.get("base_branch", "main"),
                parent_commit_sha=auth.get("parent_commit_sha", ""), commit_sha=self.parent_sha,
                review_id=auth.get("review_id"), reviewer_families=rev.get("reviewer_families"),
                approved=True, stopped_before_merge=True, decision_brief=auth.get("decision_brief", ""),
            )
            return None
        self._progress("ship", story_id=sid, pr_number=pr_number)
        shipped, conf_rec, conf_err = _ship_with_conflict_recovery(
            self.ctx, self.program_code, self.sprint_id, story, sid=sid, pr_number=pr_number,
            branch=branch, review_id=auth.get("review_id"),
            decision_brief=decision_brief, tel=self.tel,
        )
        recovered = recovered or conf_rec
        if conf_err or not shipped.get("delivered"):
            return self._pause(sid, conf_err or str(shipped.get("reason") or "ship_failed"), ship=shipped)
        return self._verify(
            story, sid, decision_brief, pr_number, shipped["merge_sha"], shipped.get("delivery_id"),
            rev.get("author_family"), recovered,
        )

    def _run_story(self, story: dict[str, Any], sid: str) -> dict[str, Any] | None:
        if not (lint := step_lint_story(sid)).get("ok"):
            return self._pause(sid, "story_lint_failed", lint=lint)
        prior = step_check_prior_delivery(sid) if story.get("status") == "in_review" else None
        decision_brief = self._story_brief()
        if prior is not None:
            return self._verify(
                story, sid, decision_brief, None, prior["merge_sha"], prior["delivery_id"], prior["author_family"], True,
            )
        if story.get("status") == "backlog":
            step_transition_story(sid, "ready")
            story["status"] = "ready"
        open_pr = step_find_open_pr(sid) if story.get("status") == "in_review" else None
        auth, rev, pr_number, last_fail_reason, aux_err, recovered_in_story = _author_and_review_story(
            self.program_code, self.sprint_id, story, sid=sid, open_pr=open_pr, max_story_attempts=self.max_story_attempts,
            decision_brief=decision_brief, tel=self.tel,
            base_branch=self.parent_branch,
            parent_commit_sha=self.parent_sha,
        )
        if aux_err is not None:
            return self._pause(sid, last_fail_reason, pr_number=pr_number, detail=aux_err.get("detail"))
        if not auth or not auth.get("ok") or not rev or not rev.get("approved") or pr_number is None:
            if pr_number is not None:
                step_label_pr_needs_mark(pr_number)
            return self._pause(sid, last_fail_reason, pr_number=pr_number, author=auth, review=rev)
        story["approved"] = True
        self.tel["outcomes"]["reviewed"] += 1
        return self._ship(story, sid, decision_brief, pr_number, auth, rev, recovered_in_story)

    def run(self) -> dict[str, Any]:
        for story in self.stories:
            if story.get("status") in ("verified", "done"):
                continue
            sid = str(story["id"])
            self._progress("lint", story_id=sid, code=_story_code(story.get("title")))
            try:
                if (paused := self._run_story(story, sid)) is not None:
                    return paused
            except Exception as exc:  # noqa: BLE001
                return self._pause(sid, f"exception:{type(exc).__name__}", detail=str(exc))

        self.tel["finished_at"] = utc_now_iso()
        self._progress("completed", completed_count=len(self.processed))
        return {
            "ok": True, "sprint_id": self.sprint_id, "completed_count": len(self.processed),
            "stopped_before_merge": self.effective_stop, "reviewer_agent_isolated": True,
            "processed": self.processed, "sprint_telemetry": self.tel, "autonomy_report": self._finalize_autonomy(),
        }


@DBOS.workflow()
def run_sprint_workflow(
    program_code: str,
    sprint_id: str,
    max_story_attempts: int = 2,
    has_uat: bool = True,
    stop_before_merge: bool = False,
) -> dict[str, Any]:
    """Durable DBOS sprint workflow: executes every unverified story with step-level crash recovery."""
    return _SprintRun(program_code, sprint_id, max_story_attempts, has_uat, stop_before_merge).run()


def main(argv: list[str] | None = None) -> int:
    args = parse_qa_args(argv)
    bound_sprint_id = apply_execution_binding(args)
    set_qa_runtime(ctx := QARuntimeContext(**build_qa_runtime_kwargs(args)))
    db_schema, svc_name, queue_name, app_ver = program_dbos_identity(args.program, args.dbos_schema)
    runtime = launch_service_dbos(svc_name, dsn_file=args.dbos_dsn_file, schema=db_schema, app_version=app_ver)
    make_queue(queue_name, partition_concurrency=1)
    try:
        for pending in DBOS.list_workflows(status=["PENDING", "ENQUEUED"], queue_name=queue_name):
            if pending.queue_partition_key == args.program:
                res = DBOS.retrieve_workflow(pending.workflow_id).get_result()
                print(json.dumps({"workflow_id": pending.workflow_id, "recovered": True, **res}, indent=2))
                return 0 if res.get("ok") else 1

        sprint, sprint_reason = _select_bound_sprint(ctx.agile.rpc("list_sprints", program_code=args.program) or [], bound_sprint_id=bound_sprint_id, select_fn=ctx.select_sprint_fn)
        if sprint is None:
            is_paused = sprint_reason.startswith("bound_sprint_paused:")
            is_idle = sprint_reason == "no_active_approved_sprint" or is_paused
            print(json.dumps({"ok": is_idle, "idle": is_idle, "paused": is_paused, "reason": sprint_reason}))
            return 0 if is_idle else 1
        sprint_id = str(sprint["id"])
        wf_id = f"qa_{args.program.lower()}_{sprint_id[:12]}_{int(time.time())}"
        res = enqueue_partitioned(
            queue_name, run_sprint_workflow, args.program, sprint_id, args.max_story_attempts,
            bool(args.uat_url), bool(args.stop_before_merge), partition_key=args.program, workflow_id=wf_id,
        ).get_result()
        print(json.dumps({"workflow_id": wf_id, **res}, indent=2))
        return 0 if res.get("ok") else 1
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    sys.exit(main())
