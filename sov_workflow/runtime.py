"""DBOS Transact runtime helpers, DSN/schema validation, partitioned queues, and signal wrappers."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Sequence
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

DEFAULT_WORKFLOW_SCHEMAS: tuple[str, ...] = ("wf_control", "wf_qa", "wf_council")
EXECUTION_MODES: tuple[str, ...] = ("autonomous_sprint", "architect_direct")


def validate_execution_mode(mode: str | None) -> str:
    """Validate execution_mode against explicit opt-in modes (default autonomous_sprint)."""
    if (val := str(mode or "autonomous_sprint").strip()) not in EXECUTION_MODES:
        raise ValueError(f"invalid_execution_mode:{val!r}")
    return val


def load_execution_binding(path: Path, *, expected_program: str) -> dict[str, Any]:
    """Load and validate an immutable sov.sprint.binding@1 record written by sov-control."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != "sov.sprint.binding@1":
        raise ValueError("invalid_execution_binding_schema")
    if str(data.get("program") or "") != expected_program or not str(data.get("sprint_id") or "").strip():
        raise ValueError(f"execution_binding_program_mismatch:{data.get('program')}!={expected_program}")
    cpath_raw, want_sha = str(data.get("oracle_contract_path") or "").strip(), str(data.get("oracle_contract_sha256") or "").strip()
    if cpath_raw and want_sha and (not (cpath := Path(cpath_raw)).is_file() or hashlib.sha256(cpath.read_bytes()).hexdigest() != want_sha):
        raise ValueError("execution_binding_contract_sha_mismatch")
    if data.get("execution_mode"):
        validate_execution_mode(str(data["execution_mode"]))
    return data


def apply_execution_binding(args: Any) -> str | None:
    """Apply immutable execution_binding overrides onto parsed CLI args and return bound sprint_id."""
    if not args.execution_binding:
        return args.sprint_id
    binding = load_execution_binding(Path(args.execution_binding), expected_program=args.program)
    for val, attr in (
        (binding.get("oracle_contract_path"), "oracle_contract"),
        (binding.get("execution_mode"), "execution_mode"),
    ):
        if val:
            setattr(args, attr, str(val))
    if binding.get("stop_before_merge"):
        args.stop_before_merge = True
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


def _recovery_keys(ev: dict[str, Any]) -> set[tuple[str, str]]:
    return {
        (field, value) for field in ("episode_id", "call_id", "resume_key", "pr_number", "evidence_id")
        if (value := str(ev.get(field) or "").strip())
    }


def _group_recoveries(events: dict[str, list[dict[str, Any]]]) -> list[dict[str, dict[str, Any]]]:
    """Join aliases transitively, keeping the first record of each kind in input order."""
    groups: list[tuple[set[tuple[str, str]], dict[str, dict[str, Any]]]] = []
    for kind in ("repairs", "resumes", "pauses"):
        for ev in events[kind]:
            keys = _recovery_keys(ev)
            matches = [i for i, (known, _) in enumerate(groups) if keys & known]
            records = {kind: ev}
            for i in reversed(matches):
                known, earlier = groups.pop(i)
                keys.update(known)
                records.update(earlier)
            groups.insert(matches[0] if matches else len(groups), (keys, records))
    return [records for _, records in groups]


def _pair_legacy_recoveries(groups: list[dict[str, dict[str, Any]]]) -> list[dict[str, dict[str, Any]]]:
    """Keep chronological PR/resume pairing only where explicit identities do not separate them."""
    paired: list[dict[str, dict[str, Any]]] = []
    for group in sorted(groups, key=lambda g: str((g.get("repairs") or g["resumes"]).get("ts") or "")):
        previous = paired[-1] if paired else {}
        if "repairs" in previous and "resumes" not in previous and "repairs" not in group:
            prior = dict(_recovery_keys(previous["repairs"]))
            current = dict(_recovery_keys(group["resumes"]))
            if prior.keys().isdisjoint(current) and not ("pauses" in previous and "pauses" in group):
                previous.update(group)
                continue
        paired.append(group)
    return paired


def _build_story_episodes(
    sprint_id: str, sid: str, events: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], bool]:
    groups = _group_recoveries(events)
    recoveries = _pair_legacy_recoveries([g for g in groups if "repairs" in g or "resumes" in g])
    # Legacy pauses have only story scope. An identified pause requires a matching recovery.
    unmatched = [g["pauses"] for g in groups if g.keys() == {"pauses"}]
    pauses = [p for p in unmatched if not _recovery_keys(p)]
    missing = len(unmatched) > len(pauses) or len(pauses) > sum("pauses" not in g for g in recoveries)
    available = ([pause] for pause in pauses)
    episodes = []
    for group in recoveries:
        repair, resume = group.get("repairs"), group.get("resumes")
        linked_pauses = [group["pauses"]] if "pauses" in group else next(available, [])
        single_kind = "external_repair_pr" if repair else "manual_resume"
        episodes.append({
            "sprint_id": sprint_id, "story_id": sid,
            "kind": "repair_and_resume" if repair and resume else single_kind,
            "pauses": linked_pauses,
            "repair_prs": [repair] if repair else [], "resumes": [resume] if resume else [],
            "deliveries": list(events["deliveries"]),
        })
    return episodes, missing


def _count_story_outcomes(stories: list[dict[str, Any]], by_sid: dict[str, dict[str, list[dict[str, Any]]]]) -> dict[str, int]:
    reviewed = integrated = verified = 0
    for s in stories:
        sid, status, stopped = str(s.get("id") or ""), s.get("status"), bool(s.get("stopped_before_merge"))
        approved_rev = bool(by_sid.get(sid, {}).get("approved_reviews"))
        reviewed += int(bool(s.get("reviewed") or s.get("approved")) or approved_rev or status in ("verified", "done"))
        if not stopped:
            has_del = bool(by_sid.get(sid, {}).get("deliveries"))
            integrated += int(bool(s.get("merged")) or has_del or status in ("verified", "done"))
            verified += int(status in ("verified", "done"))
    return {"reviewed": reviewed, "integrated": integrated, "acceptance_verified": verified}


def _autonomy_flags(has_episodes: bool, incomplete: bool) -> dict[str, Any]:
    return {
        "is_assisted_sprint": True if has_episodes else None if incomplete else False,
        "accounting_status": "unknown" if incomplete else "complete",
        "autonomy_status": "unknown" if incomplete else "assisted" if has_episodes else "autonomous",
    }


def compute_sprint_autonomy_report(
    *,
    sprint_id: str,
    stories: list[dict[str, Any]],
    pauses: Sequence[dict[str, Any]] = (),
    repair_prs: Sequence[dict[str, Any]] = (),
    deliveries: Sequence[dict[str, Any]] = (),
    resumes: Sequence[dict[str, Any]] = (),
    external_prs: Sequence[dict[str, Any]] = (),
    reviews: Sequence[dict[str, Any]] = (),
    accounting_incomplete: bool = False,
) -> dict[str, Any]:
    """Link pause/repair_pr/delivery/resume by (sprint_id, story_id) into assisted episodes without false positives."""
    story_ids = {str(s["id"]) for s in stories if s.get("id")}
    by_sid = {sid: {"pauses": [], "repairs": [], "deliveries": [], "resumes": [], "approved_reviews": []} for sid in story_ids}
    unknown: list[dict[str, Any]] = []
    ok_reviews = [r for r in reviews if isinstance(r, dict) and str(r.get("status") or "").lower() in ("approved", "merged")]
    for bucket, items in (("pauses", pauses), ("repairs", (*repair_prs, *external_prs)), ("deliveries", deliveries), ("resumes", resumes), ("approved_reviews", ok_reviews)):
        for ev in items:
            if sid := _match_sprint_story(ev, sprint_id, story_ids):
                by_sid[sid][bucket].append(dict(ev))
            elif bucket == "repairs":
                unknown.append({**ev, "attribution": "unknown"})
    outcomes = _count_story_outcomes(stories, by_sid)
    episodes = []
    incomplete = accounting_incomplete or any(
        not _match_sprint_story(ev, sprint_id, story_ids) or not _recovery_keys(ev)
        for ev in (*resumes, *repair_prs, *external_prs)
        if str(ev.get("sprint_id") or "").strip() in ("", sprint_id)
    )
    unmatched_pause = any(
        not _match_sprint_story(p, sprint_id, story_ids) for p in pauses
        if str(p.get("sprint_id") or "").strip() in ("", sprint_id)
    )
    for sid in sorted(story_ids):
        linked, missing = _build_story_episodes(sprint_id, sid, by_sid[sid])
        episodes.extend(linked)
        unmatched_pause |= missing
    incomplete |= unmatched_pause and outcomes["acceptance_verified"] > 0
    return {
        "sprint_id": sprint_id, "outcomes": outcomes,
        "assisted_episodes": episodes, "assisted_episode_count": len(episodes),
        "assisted_story_ids": sorted({ep["story_id"] for ep in episodes}),
        **_autonomy_flags(bool(episodes), incomplete),
        "unknown_external_prs": unknown, "unknown_external_pr_count": len(unknown),
    }


def _parse_intervention_ev(ev: dict[str, Any], sprint_id: str, sid: str, index: int) -> dict[str, Any]:
    raw = str(ev.get("summary") or "").strip()
    try:
        data = json.loads(raw) if raw.startswith("{") else None
    except (ValueError, RecursionError):
        data = None
    # Legacy free-text interventions are confirmed by their Agile history entry.
    if data is None:
        data = {"evidence_id": f"history:{index}"}
    data.update({key: ev[key] for key in ("episode_id", "call_id", "resume_key") if ev.get(key)})
    if ev.get("id"):
        data["evidence_id"] = ev["id"]
    # Only the Agile history query determines which story and sprint received assistance.
    return {"summary": raw[:200], **data, "sprint_id": sprint_id, "story_id": sid}


def build_sprint_autonomy_from_agile(
    agile: Any, sprint_id: str, stories: list[dict[str, Any]], *, external_prs: Sequence[dict[str, Any]] = (), accounting_incomplete: bool = False,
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
        evidence = hist.get("evidence")
        if not isinstance(evidence, list):
            incomplete, evidence = True, []
        resumes.extend(
            _parse_intervention_ev(ev, sprint_id, sid, i)
            for i, ev in enumerate(evidence)
            if isinstance(ev, dict) and ev.get("kind") == "intervention"
        )
        deliveries.extend({**d, "sprint_id": sprint_id, "story_id": sid} for d in (hist.get("deliveries") or []) if isinstance(d, dict) and d.get("status") == "verified")
        reviews.extend({**r, "sprint_id": sprint_id, "story_id": sid} for r in (hist.get("reviews") or []) if isinstance(r, dict))
    return compute_sprint_autonomy_report(sprint_id=sprint_id, stories=stories, deliveries=deliveries, resumes=resumes, external_prs=list(external_prs), reviews=reviews, accounting_incomplete=incomplete)


def program_dbos_identity(program_code: str, schema: str | None = None, queue_prefix: str = "qa_sprints") -> tuple[str, str, str, str]:
    """Derive injective isolated per-program (schema, service_name, queue_name, app_version) for DBOS."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", raw := str(program_code or "").strip()):
        raise ValueError(f"invalid_program_code:{program_code!r}")
    slug, target = raw.lower(), str(schema or "").strip()
    return (
        validate_schema_name(f"wf_qa_{slug}" if (not target or target == "wf_qa") else target),
        f"sov-qa-loop-{slug}", f"{queue_prefix}_{slug}", f"sov-qa-{slug}-v1",
    )


def refresh_github_clients(ctx: Any) -> None:
    """Reload rotated GitHub App installation tokens from disk before GitHub API calls."""
    if ctx.token_loader is None or ctx.gh_client_factory is None:
        return
    for path_attr, client_attr in (("builder_github_token_file", "gh_builder"), ("reviewer_github_token_file", "gh_reviewer")):
        if (tok_file := getattr(ctx, path_attr)) is not None:
            fresh = ctx.token_loader(tok_file)
            if fresh != getattr(getattr(ctx, client_attr), "token", None):
                setattr(ctx, client_attr, ctx.gh_client_factory(fresh))


def build_qa_runtime_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    import importlib
    import shlex

    qa_author, qa_http, qa_loop, qa_oracle, qa_policy, qa_qgate, qa_review, qa_ship = (
        importlib.import_module(f"sov_qa.{m}")
        for m in ("author", "http_util", "loop", "oracle", "policy", "quality_gate", "review", "ship")
    )
    enrolled = qa_policy.load_enrolled_repos(Path(args.enrolled_repos))
    owner, short = qa_policy.assert_external_product_repo(args.repo, enrolled)
    author_tok, rev_tok = qa_http.load_token_file(args.agent_token_file), (qa_http.load_token_file(args.reviewer_agent_token_file) if args.reviewer_agent_token_file else None)
    if rev_tok is not None and rev_tok == author_tok:
        raise ValueError("reviewer_agent_token_must_differ_from_author")
    agent, agile = qa_http.AgentClient(author_tok, base_url=args.agent_url), qa_http.AgileClient(qa_http.load_token_file(args.agile_token_file), base_url=args.agile_url)
    if args.oracle_contract:
        qa_policy.load_validated_contract(Path(args.oracle_contract))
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
        "author_call_timeout_s": getattr(args, "author_timeout_s", None),
    }


def parse_qa_args(argv: list[str] | None = None) -> argparse.Namespace:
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
        ("--execution-mode", {"default": "autonomous_sprint", "choices": EXECUTION_MODES}),
        ("--stop-before-merge", {"action": "store_true"}), ("--enable-phase3-recovery", {"action": "store_true"}),
        ("--author-timeout-s", {"type": int, "default": None}),
    ):
        parser.add_argument(flag, **kw)  # type: ignore[arg-type]
    return parser.parse_args(argv)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def atomic_write_text(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tp = Path(tmp)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tp, path)
    except BaseException:
        tp.unlink(missing_ok=True)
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
    # Architect review seats can reuse IDs across stories. The runner advances
    # this counter only once a story completes, so retries retain the same scope.
    story_index = (
        tel.get("autonomous_completions", 0)
        if stage == "review" and tel.get("execution_mode") == "architect_direct" else 0
    )
    for item in items or []:
        if (
            isinstance(item, dict)
            and (rec := {
                k: item[k]
                for k in ("call_id", "family", "lane_key", "model", "input_tokens", "output_tokens", "cache_read_tokens")
                if item.get(k) is not None
            })
            and (
                not str(rec.get("call_id", "")).strip()
                or not any(
                    isinstance(prev, dict)
                    and prev.get("stage") == stage
                    and prev.get("story_index", 0) == story_index
                    and prev.get("call_id") == rec["call_id"]
                    for prev in tel.get("usage", [])
                )
            )
        ):
            tel.setdefault("usage", []).append({
                "stage": stage, **rec, **({"story_index": story_index} if story_index else {}),
            })

_SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_DSN_CRED_RE = re.compile(r"(postgres(?:ql)?(?:\+\w+)?://[^:/@\s]+:)([^@\s]+)(@)")
_SENSITIVE_KEY_RE = re.compile(r"(token|password|passwd|secret|dsn|authorization|api[_-]?key|cookie)", re.IGNORECASE)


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
    if isinstance(value, dict):
        return {str(k): ("<redacted>" if _SENSITIVE_KEY_RE.search(str(k)) else scrub_secrets_obj(v, _depth=_depth + 1)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_secrets_obj(item, _depth=_depth + 1) for item in value]
    return scrub_dsn(value) if isinstance(value, str) else value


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
    resolved_dsn = (dsn or "").strip() if dsn else (load_dsn_file(dsn_file) if dsn_file else "")
    if not resolved_dsn:
        raise ValueError("workflow_dsn_required")
    validated_schema = validate_schema_name(schema)
    DBOS(config={
        "name": service_name, "system_database_url": resolved_dsn, "dbos_system_schema": validated_schema,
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
