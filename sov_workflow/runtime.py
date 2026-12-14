"""DBOS Transact runtime helpers, DSN/schema validation, partitioned queues, and signal wrappers."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import json
import os
import re
import shlex
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dbos import (
    DBOS,
    DBOSClient,
    DBOSPortableJSONSerializer,
    Queue,
    SetEnqueueOptions,
    SetWorkflowID,
    WorkflowHandle,
)

DEFAULT_WORKFLOW_SCHEMAS, EXECUTION_MODES = ("wf_control", "wf_qa", "wf_council"), ("autonomous_sprint", "architect_direct")


def validate_execution_mode(mode: str | None) -> str:
    """Validate execution_mode against explicit opt-in modes (default autonomous_sprint)."""
    if (val := str(mode or "autonomous_sprint").strip()) not in EXECUTION_MODES:
        raise ValueError(f"invalid_execution_mode:{val!r}")
    return val


def _check_binding_digests(data: dict[str, Any]) -> None:
    if (exp_raw := str(data.get("expires_at") or "").strip()) and datetime.fromisoformat(exp_raw) <= datetime.now(UTC):
        raise ValueError("execution_binding_expired")
    for k, err in (("oracle_contract", "execution_binding_contract_sha_mismatch"), ("deploy_config", "execution_binding_deploy_config_sha_mismatch")):
        raw_p, want = str(data.get(f"{k}_path") or "").strip(), str(data.get(f"{k}_sha256") or "").strip()
        if raw_p and want and (not (fp := Path(raw_p)).is_file() or hashlib.sha256(fp.read_bytes()).hexdigest() != want):
            raise ValueError(err)


def load_execution_binding(path: Path, *, expected_program: str) -> dict[str, Any]:
    """Load and validate an immutable sov.sprint.binding@1 record written by sov-control."""
    if not isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict) or data.get("schema_version") != "sov.sprint.binding@1":
        raise ValueError("invalid_execution_binding_schema")
    if str(data.get("program") or "") != expected_program or not str(data.get("sprint_id") or "").strip():
        raise ValueError(f"execution_binding_program_mismatch:{data.get('program')}!={expected_program}")
    if data.get("execution_mode"):
        validate_execution_mode(str(data["execution_mode"]))
    if str(data.get("base_branch") or "main").strip() != "main" and not all(str(data.get(k) or "").strip() for k in ("deploy_config_path", "deploy_config_sha256", "uat_url")):
        raise ValueError("execution_binding_isolated_target_incomplete")
    _check_binding_digests(data)
    return data


def _check_cli_binding_matches(binding: dict[str, Any], args: Any) -> tuple[str, str, str]:
    b_base, b_dep, b_uat = str(binding.get("base_branch") or "main").strip(), str(binding.get("deploy_config_path") or "").strip(), str(binding.get("uat_url") or "").strip()
    c_base, c_dep, c_uat = str(getattr(args, "base_branch", None) or "").strip(), str(getattr(args, "deploy_config", None) or "").strip(), str(getattr(args, "uat_url", None) or "").strip()
    for bv, cv, err in (
        (b_base, c_base, f"execution_binding_base_branch_mismatch:{c_base}!={b_base}"),
        (str(Path(b_dep).resolve()) if b_dep else "", str(Path(c_dep).resolve()) if c_dep else "", "execution_binding_deploy_config_mismatch"),
        (b_uat, c_uat, f"execution_binding_uat_url_mismatch:{c_uat}!={b_uat}"),
    ):
        if bv and cv and cv != bv:
            raise ValueError(err)
    return b_base, b_dep, b_uat


def apply_execution_binding(args: Any) -> str | None:
    """Apply immutable execution_binding overrides onto parsed CLI args and return bound sprint_id."""
    if not args.execution_binding:
        args.base_branch = getattr(args, "base_branch", None) or "main"
        return args.sprint_id
    binding = load_execution_binding(Path(args.execution_binding), expected_program=args.program)
    b_base, b_dep, b_uat = _check_cli_binding_matches(binding, args)
    for val, attr in ((b_base, "base_branch"), (b_dep, "deploy_config"), (binding.get("oracle_contract_path"), "oracle_contract"), (binding.get("execution_mode"), "execution_mode"), (b_uat, "uat_url")):
        if val:
            setattr(args, attr, str(val))
    for flag in ("stop_before_merge", "enable_phase3_recovery"):
        if flag in binding:
            setattr(args, flag, bool(binding[flag]))
    return str(binding["sprint_id"])


def new_sprint_telemetry(execution_mode: str = "autonomous_sprint") -> dict[str, Any]:
    return {
        "execution_mode": execution_mode, "started_at": utc_now_iso(),
        "autonomous_completions": 0, "auto_recovered_failures": 0, "escalations_paused": 0,
        "neon_interventions": 0, "human_interventions": 0,
        "outcomes": {"reviewed": 0, "integrated": 0, "acceptance_verified": 0},
        "phase_timings_s": {"coding": 0.0, "ci_wait": 0.0, "review": 0.0, "ship": 0.0, "oracle": 0.0},
        "model_calls": {"author": 0, "review": 0, "oracle": 0},
        "usage": [], "stage_timestamps": {},
    }


def bump_phase(tel: dict[str, Any], phase: str, t0: float, now: float | None = None) -> None:
    tel["phase_timings_s"][phase] = round(float(tel["phase_timings_s"][phase]) + ((time.monotonic() if now is None else now) - t0), 4)
    tel["stage_timestamps"][f"{phase}_done_at"] = utc_now_iso()


def review_feedback(rev: dict[str, Any]) -> str:
    lines: list[str] = []
    for seat in rev.get("seats") or []:
        if seat.get("verdict") != "APPROVE":
            lines.append(str(seat.get("summary") or ""))
            lines.extend(str(f) for f in (seat.get("grounded_findings") or seat.get("findings") or []))
    return "\n".join(line for line in lines if line)[:1500] or str(rev.get("reason") or "changes_requested")


def consume_repair_budget_in_agile(
    agile: Any, story_id: str, kind: str, detail: str, *, max_attempts: int = 1,
) -> dict[str, Any]:
    """Durably enforce a max-attempts repair budget per (story_id, kind) persisted in Agile evidence."""
    hist = agile.rpc("story_history", story_id=story_id) or {}
    used = sum(
        1 for ev in (hist.get("evidence") or [])
        if isinstance(ev, dict) and ev.get("kind") == "repair_budget" and str(ev.get("summary") or "").startswith(f"{kind}:")
    )
    if used >= max_attempts:
        return {"allowed": False, "kind": kind, "used": used, "max_attempts": max_attempts}
    agile.rpc(
        "record_evidence", story_id=story_id, kind="repair_budget", passed=True,
        summary=f"{kind}:attempt={used + 1}:{detail}"[:300],
    )
    return {"allowed": True, "kind": kind, "attempt": used + 1, "used": used + 1, "max_attempts": max_attempts}


def _match_sprint_story(ev: dict[str, Any], sprint_id: str, story_ids: set[str]) -> str:
    return sid if (sid := str(ev.get("story_id") or "").strip()) in story_ids and str(ev.get("sprint_id") or "").strip() in ("", sprint_id) else ""


def _build_story_episodes(
    sprint_id: str, sid: str, pauses: list[dict[str, Any]], repairs: list[dict[str, Any]],
    deliveries: list[dict[str, Any]], resumes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    timeline = sorted(
        [(str(r.get("ts") or ""), 0, i, "repair_pr", r) for i, r in enumerate(repairs)]
        + [(str(r.get("ts") or ""), 1, i, "resume", r) for i, r in enumerate(resumes)],
        key=lambda item: (item[0], item[1], item[2]),
    )
    episodes: list[dict[str, Any]] = []
    for _, _, _, kind, ev in timeline:
        prev = episodes[-1] if episodes else None
        if kind == "resume" and prev is not None and prev["kind"] == "external_repair_pr":
            prev["kind"] = "repair_and_resume"
            prev["resumes"].append(ev)
            continue
        episodes.append({
            "sprint_id": sprint_id, "story_id": sid,
            "kind": "external_repair_pr" if kind == "repair_pr" else "manual_resume",
            "pauses": list(pauses), "repair_prs": [ev] if kind == "repair_pr" else [],
            "deliveries": list(deliveries), "resumes": [ev] if kind == "resume" else [],
        })
    return episodes


def _count_story_outcomes(stories: list[dict[str, Any]], by_sid: dict[str, dict[str, list[dict[str, Any]]]]) -> dict[str, int]:
    reviewed = integrated = verified = 0
    for s in stories:
        sid, status, stopped = str(s.get("id") or ""), s.get("status"), bool(s.get("stopped_before_merge"))
        reviewed += int(bool(s.get("reviewed") or s.get("approved") or by_sid.get(sid, {}).get("approved_reviews")) or status in ("verified", "done"))
        if not stopped:
            integrated += int(bool(s.get("merged") or by_sid.get(sid, {}).get("deliveries")) or status in ("verified", "done"))
            verified += int(status in ("verified", "done"))
    return {"reviewed": reviewed, "integrated": integrated, "acceptance_verified": verified}


def _dedupe_resumes(resumes: Any) -> list[dict[str, Any]]:
    seen: set[str] = set()
    return [r for r in resumes if not (rk := str(r.get("resume_key") or "").strip()) or (rk not in seen and not seen.add(rk))]


def _autonomy_flags(has_episodes: bool, incomplete: bool) -> dict[str, Any]:
    acc = "unknown" if incomplete else "complete"
    return {"is_assisted_sprint": True, "accounting_status": acc, "autonomy_status": "assisted"} if has_episodes else {"is_assisted_sprint": None if incomplete else False, "accounting_status": acc, "autonomy_status": "unknown" if incomplete else "autonomous"}


def compute_sprint_autonomy_report(
    *,
    sprint_id: str,
    stories: list[dict[str, Any]],
    pauses: list[dict[str, Any]] = (),
    repair_prs: list[dict[str, Any]] = (),
    deliveries: list[dict[str, Any]] = (),
    resumes: list[dict[str, Any]] = (),
    external_prs: list[dict[str, Any]] = (),
    reviews: list[dict[str, Any]] = (),
    accounting_incomplete: bool = False,
) -> dict[str, Any]:
    """Link pause/repair_pr/delivery/resume by (sprint_id, story_id) into assisted episodes without false positives."""
    story_ids = {str(s["id"]) for s in stories if s.get("id")}
    by_sid, unknown = {sid: {"pauses": [], "repairs": [], "deliveries": [], "resumes": [], "approved_reviews": []} for sid in story_ids}, []
    ok_reviews = [r for r in reviews if isinstance(r, dict) and str(r.get("status") or "").lower() in ("approved", "merged")]
    for bucket, items in (("pauses", pauses), ("repairs", (*repair_prs, *external_prs)), ("deliveries", deliveries), ("resumes", _dedupe_resumes(resumes)), ("approved_reviews", ok_reviews)):
        for ev in items:
            if sid := _match_sprint_story(ev, sprint_id, story_ids):
                by_sid[sid][bucket].append(dict(ev))
            elif bucket == "repairs":
                unknown.append({**ev, "attribution": "unknown"})
    episodes = [ep for sid in sorted(story_ids) for ep in _build_story_episodes(sprint_id, sid, by_sid[sid]["pauses"], by_sid[sid]["repairs"], by_sid[sid]["deliveries"], by_sid[sid]["resumes"])]
    outcomes = _count_story_outcomes(stories, by_sid)
    return {
        "sprint_id": sprint_id, "outcomes": outcomes, "assisted_episodes": episodes, "assisted_episode_count": len(episodes),
        "assisted_story_ids": sorted({ep["story_id"] for ep in episodes}),
        **_autonomy_flags(bool(episodes), bool(accounting_incomplete) or (bool(pauses) and not episodes and outcomes["acceptance_verified"] > 0)),
        "unknown_external_prs": unknown, "unknown_external_pr_count": len(unknown),
    }


def _parse_intervention_ev(ev: dict[str, Any], sprint_id: str, sid: str) -> dict[str, Any]:
    raw = str(ev.get("summary") or "").strip()
    try:
        data = json.loads(raw) if raw.startswith("{") else {}
    except ValueError:
        data = {}
    return {"sprint_id": sprint_id, "story_id": sid, "summary": raw[:200], **(data if isinstance(data, dict) else {})}


def build_sprint_autonomy_from_agile(
    agile: Any, sprint_id: str, stories: list[dict[str, Any]], *, external_prs: list[dict[str, Any]] = (), accounting_incomplete: bool = False,
) -> dict[str, Any]:
    """Assemble operator-visible autonomy report from real Agile story_history (Control interventions, reviews, deliveries)."""
    resumes, deliveries, reviews, incomplete = [], [], [], bool(accounting_incomplete)
    for s in stories:
        if not (sid := str(s.get("id") or "")):
            continue
        try:
            hist = agile.rpc("story_history", story_id=sid)
        except Exception:  # noqa: BLE001
            hist = None
        if not isinstance(hist, dict):
            incomplete = True
            continue
        resumes.extend(_parse_intervention_ev(ev, sprint_id, sid) for ev in (hist.get("evidence") or []) if isinstance(ev, dict) and ev.get("kind") == "intervention")
        deliveries.extend({**d, "sprint_id": sprint_id, "story_id": sid} for d in (hist.get("deliveries") or []) if isinstance(d, dict) and d.get("status") == "verified")
        reviews.extend({**r, "sprint_id": sprint_id, "story_id": sid} for r in (hist.get("reviews") or []) if isinstance(r, dict))
    return compute_sprint_autonomy_report(sprint_id=sprint_id, stories=stories, deliveries=deliveries, resumes=resumes, external_prs=list(external_prs), reviews=reviews, accounting_incomplete=incomplete)


def program_dbos_identity(program_code: str, schema: str | None = None, queue_prefix: str = "qa_sprints") -> tuple[str, str, str, str]:
    """Derive injective isolated per-program (schema, service_name, queue_name, app_version) for DBOS."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", raw := str(program_code or "").strip()):
        raise ValueError(f"invalid_program_code:{program_code!r}")
    return (
        validate_schema_name(f"wf_qa_{raw.lower()}" if str(schema or "").strip() in ("", "wf_qa") else str(schema).strip()),
        f"sov-qa-loop-{raw.lower()}", f"{queue_prefix}_{raw.lower()}", f"sov-qa-{raw.lower()}-v1",
    )


def refresh_github_clients(ctx: Any) -> None:
    """Reload rotated GitHub App installation tokens from disk before GitHub API calls."""
    if ctx.token_loader is None or ctx.gh_client_factory is None:
        return
    for path_attr, client_attr in (("builder_github_token_file", "gh_builder"), ("reviewer_github_token_file", "gh_reviewer")):
        if (tok_file := getattr(ctx, path_attr)) is not None and (fresh := ctx.token_loader(tok_file)) != getattr(getattr(ctx, client_attr), "token", None):
            setattr(ctx, client_attr, ctx.gh_client_factory(fresh))


def _load_isolated_target(qa_http: Any, qa_policy: Any, args: argparse.Namespace) -> tuple[str, dict[str, Any] | None]:
    base_branch, dep_path = qa_http.validate_branch(str(getattr(args, "base_branch", "main") or "main")), str(getattr(args, "deploy_config", None) or "").strip()
    if base_branch != "main" and not dep_path:
        raise ValueError("isolated_base_branch_requires_trusted_deploy_config")
    return base_branch, (qa_policy.load_deploy_config_file(dep_path, disallow_live_deploy=(base_branch != "main")) if dep_path else None)


def build_qa_runtime_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    qa_author, qa_http, qa_loop, qa_oracle, qa_policy, qa_qgate, qa_review, qa_ship = (
        importlib.import_module(f"sov_qa.{m}")
        for m in ("author", "http_util", "loop", "oracle", "policy", "quality_gate", "review", "ship")
    )
    owner, short = qa_policy.assert_external_product_repo(args.repo, enrolled := qa_policy.load_enrolled_repos(Path(args.enrolled_repos)))
    author_tok, rev_tok = qa_http.load_token_file(args.agent_token_file), (qa_http.load_token_file(args.reviewer_agent_token_file) if args.reviewer_agent_token_file else None)
    if rev_tok is not None and rev_tok == author_tok:
        raise ValueError("reviewer_agent_token_must_differ_from_author")
    agent, agile = qa_http.AgentClient(author_tok, base_url=args.agent_url), qa_http.AgileClient(qa_http.load_token_file(args.agile_token_file), base_url=args.agile_url)
    if args.oracle_contract:
        qa_policy.load_validated_contract(Path(args.oracle_contract))
    base_branch, deploy_override = _load_isolated_target(qa_http, qa_policy, args)
    return {
        "repo_slug": args.repo, "owner": owner, "short": short, "mirror_dir": Path(args.mirror_dir),
        "push_url": args.push_url, "enrolled": enrolled, "agent": agent,
        "reviewer_agent": qa_http.AgentClient(rev_tok, base_url=args.agent_url) if rev_tok is not None else agent,
        "agile": agile,
        "agile_reviewer": qa_http.AgileClient(qa_http.load_token_file(args.reviewer_agile_token_file), base_url=args.agile_url) if args.reviewer_agile_token_file else agile,
        "gh_builder": qa_http.GitHubClient(qa_http.load_token_file(args.builder_github_token_file)),
        "gh_reviewer": qa_http.GitHubClient(qa_http.load_token_file(args.reviewer_github_token_file)),
        "review_app_id": args.review_app_id,
        "mirror_sync_cmd": shlex.split(args.mirror_sync_cmd) if args.mirror_sync_cmd else None,
        "ci_check": args.ci_check, "uat_url": args.uat_url,
        "uat_auth": qa_oracle.load_uat_auth(args.uat_auth_file) if args.uat_auth_file else None,
        "oracle_contract_path": Path(args.oracle_contract) if args.oracle_contract else None,
        "plan_out": Path(args.plan_out) if args.plan_out else None,
        "ledger_path": Path(args.ledger_file) if args.ledger_file else None,
        "provenance_dir": Path(args.provenance_dir) if args.provenance_dir else None,
        "select": {"model": args.select_model} if args.select_model else None,
        "max_story_attempts": args.max_story_attempts, "require_bwrap": not args.no_bwrap,
        "author_fn": qa_author.author_story, "review_fn": qa_review.review_pr, "ship_fn": qa_ship.ship_pr,
        "oracle_fn": qa_oracle.run_oracle, "verify_checks_fn": qa_ship.verify_required_checks,
        "prior_delivery_fn": qa_loop.already_delivered, "recover_pr_fn": qa_loop.recover_story_pr,
        "select_sprint_fn": qa_loop.select_active_sprint, "rebase_fn": getattr(qa_ship, "try_clean_rebase", None),
        "classify_oracle_fn": getattr(qa_qgate, "classify_oracle_failure", None),
        "replay_plan_fn": getattr(qa_oracle, "replay_qa_plan", None),
        "github_actions_app_id": int(qa_ship.GITHUB_ACTIONS_APP_ID), "review_check_name": str(qa_review.REVIEW_CHECK_NAME),
        "builder_github_token_file": Path(args.builder_github_token_file),
        "reviewer_github_token_file": Path(args.reviewer_github_token_file),
        "token_loader": qa_http.load_token_file, "gh_client_factory": qa_http.GitHubClient,
        "program_code": str(args.program), "execution_mode": validate_execution_mode(args.execution_mode),
        "stop_before_merge": bool(args.stop_before_merge),
        "enable_phase3_recovery": bool(getattr(args, "enable_phase3_recovery", False)),
        "base_branch": base_branch, "deploy_config_override": deploy_override,
    }


def parse_qa_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="sov-workflow-qa")
    for flag, kw in (
        *((o, {"required": True}) for o in ("--dbos-dsn-file", "--program", "--repo", "--mirror-dir", "--push-url", "--agent-token-file", "--agile-token-file", "--builder-github-token-file", "--reviewer-github-token-file")),
        *((o, {}) for o in ("--reviewer-agent-token-file", "--reviewer-agile-token-file", "--mirror-sync-cmd", "--uat-url", "--uat-auth-file", "--oracle-contract", "--execution-binding", "--sprint-id", "--plan-out", "--ledger-file", "--provenance-dir", "--select-model", "--deploy-config")),
        ("--dbos-schema", {"default": "wf_qa"}), ("--enrolled-repos", {"default": "/etc/sovworks/enrolled-repos.json"}),
        ("--agent-url", {"default": "http://127.0.0.1:18790"}), ("--agile-url", {"default": "http://127.0.0.1:18780"}),
        ("--review-app-id", {"type": int, "required": True}), ("--ci-check", {"default": "test"}),
        ("--max-story-attempts", {"type": int, "default": 2}), ("--no-bwrap", {"action": "store_true"}),
        ("--execution-mode", {"default": "autonomous_sprint", "choices": EXECUTION_MODES}),
        ("--stop-before-merge", {"action": "store_true"}), ("--enable-phase3-recovery", {"action": "store_true"}),
        ("--base-branch", {"default": None}),
    ):
        parser.add_argument(flag, **kw)  # type: ignore[arg-type]
    return parser.parse_args(argv)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def atomic_write_text(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_prior_brief_from_agile(agile: Any, story_ids: list[str]) -> str:
    """Cold-read the most recent persisted decision brief (`kind='brief'`) across prior sprint stories."""
    for sid in reversed(story_ids):
        try:
            hist = agile.rpc("story_history", story_id=sid) or {}
        except Exception:  # noqa: BLE001
            continue
        for ev in reversed(list(hist.get("evidence") or [])):
            if isinstance(ev, dict) and ev.get("kind") == "brief" and str(ev.get("summary") or "").strip():
                return str(ev["summary"]).strip()[:1600]
    return ""


def collect_stage_usage(tel: dict[str, Any], *, stage: str, items: list[dict[str, Any]] | None) -> None:
    """Append actual model/lane/token usage records into sprint telemetry."""
    for item in items or []:
        if isinstance(item, dict) and (rec := {k: item[k] for k in ("call_id", "family", "lane_key", "model", "input_tokens", "output_tokens", "cache_read_tokens") if item.get(k) is not None}):
            tel.setdefault("usage", []).append({"stage": stage, **rec})

_SCHEMA_RE, _DSN_CRED_RE, _SENSITIVE_KEY_RE = (
    re.compile(r"^[a-z][a-z0-9_]{1,40}$"),
    re.compile(r"(postgres(?:ql)?(?:\+\w+)?://[^:/@\s]+:)([^@\s]+)(@)"),
    re.compile(r"(token|password|passwd|secret|dsn|authorization|api[_-]?key|cookie)", re.IGNORECASE),
)


def validate_schema_name(schema: str) -> str:
    """Validate a PostgreSQL workflow schema identifier against strict allowlist characters."""
    if not _SCHEMA_RE.match(s := str(schema or "").strip()):
        raise ValueError(f"invalid_workflow_schema:{s!r}")
    return s


def scrub_dsn(text: str) -> str:
    """Redact credentials from PostgreSQL DSNs before logging or error serialization."""
    return _DSN_CRED_RE.sub(r"\1***\3", str(text))


def scrub_secrets_obj(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub token/password/DSN values from workflow inputs/outputs for safe display."""
    if _depth > 16:
        return "<truncated>"
    return (
        {str(k): ("<redacted>" if _SENSITIVE_KEY_RE.search(str(k)) else scrub_secrets_obj(v, _depth=_depth + 1)) for k, v in value.items()}
        if isinstance(value, dict)
        else ([scrub_secrets_obj(i, _depth=_depth + 1) for i in value] if isinstance(value, (list, tuple)) else (scrub_dsn(value) if isinstance(value, str) else value))
    )


def load_dsn_file(path: str | Path) -> str:
    """Load a PostgreSQL/SQLite DSN from a regular file without leaking its contents on failure."""
    if not (p := Path(path)).is_file():
        raise FileNotFoundError(f"workflow_dsn_file_missing:{p.name}")
    if not (raw := p.read_text(encoding="utf-8").strip()):
        raise ValueError(f"workflow_dsn_file_empty:{p.name}")
    return raw


@dataclass(frozen=True)
class DBOSRuntime:
    """Active DBOS runtime handle for a SovWorks service."""

    service_name: str
    schema: str
    app_version: str

    def shutdown(self) -> None:
        """Gracefully stop DBOS queue workers and close system DB pools."""
        DBOS.destroy()


def launch_service_dbos(
    service_name: str,
    *,
    dsn: str | None = None,
    dsn_file: str | Path | None = None,
    schema: str = "dbos",
    app_version: str = "sov-v1",
    executor_id: str = "local",
    use_listen_notify: bool = False,
    run_migrations: bool = True,
) -> DBOSRuntime:
    """Initialize and launch DBOS Transact with portable JSON serialization and isolated schema."""
    if not (resolved_dsn := (dsn or "").strip() if dsn else (load_dsn_file(dsn_file) if dsn_file else "")):
        raise ValueError("workflow_dsn_required")
    DBOS(config={
        "name": service_name, "system_database_url": resolved_dsn, "dbos_system_schema": (validated_schema := validate_schema_name(schema)),
        "application_version": app_version, "executor_id": executor_id, "serializer": DBOSPortableJSONSerializer(),
        "enable_otlp": False, "use_listen_notify": use_listen_notify, "run_migrations": run_migrations,
    })
    DBOS.launch()
    return DBOSRuntime(service_name=service_name, schema=validated_schema, app_version=app_version)


def make_queue(
    name: str, *, partition_concurrency: int | None = 1, global_concurrency: int | None = None, polling_interval_sec: float = 0.5,
) -> Queue:
    """Register (or update) a durable DBOS queue after DBOS.launch()."""
    return DBOS.register_queue(name, global_concurrency=global_concurrency, partition_concurrency=partition_concurrency, polling_interval_sec=polling_interval_sec)


def enqueue_partitioned[R](
    queue: Queue | str, fn: Callable[..., R], *args: Any, partition_key: str,
    workflow_id: str | None = None, deduplication_id: str | None = None, **kwargs: Any,
) -> WorkflowHandle[R]:
    """Durably enqueue a DBOS workflow onto a partitioned queue with optional workflow & dedup IDs."""
    with (SetWorkflowID(workflow_id) if workflow_id else contextlib.nullcontext()), SetEnqueueOptions(queue_partition_key=partition_key, deduplication_id=deduplication_id):
        return DBOS.enqueue_workflow(queue if isinstance(queue, str) else queue.name, fn, *args, **kwargs)


def wait_signal(topic: str, *, timeout_seconds: float = 3600.0, suspend: bool = False) -> Any:
    """Pause the current DBOS workflow until an external signal arrives on `topic` or timeout expires."""
    return DBOS.recv(topic=topic, timeout_seconds=timeout_seconds, suspend=suspend)


def send_signal(
    workflow_id: str,
    topic: str,
    payload: Any,
    *,
    client: DBOSClient | None = None,
    idempotency_key: str | None = None,
) -> None:
    """Send a durable signal message to a waiting DBOS workflow."""
    (client or DBOS).send(workflow_id, payload, topic=topic, idempotency_key=idempotency_key)
