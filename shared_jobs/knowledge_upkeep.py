"""Manual SOV-Workflow weekly knowledge capture and role-pack upkeep job.

Reads synthetic/curated lesson sources, deduplicates across replays and active
role packs, rejects secret-bearing lines, and writes versioned review proposals
to a staging directory without ever mutating active memory or role packs.
No scheduler or timer is registered or activated by this module.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sov_workflow.runtime import atomic_write_text, utc_now_iso

if TYPE_CHECKING:
    from dbos import WorkflowHandle

    from sov_workflow.runtime import DBOSRuntime

PROPOSAL_SCHEMA_VERSION = "sov.knowledge.proposal@1"
DEFAULT_UPKEEP_QUEUE = "job_knowledge_upkeep"

_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_WEEK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LESSON_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?lesson\s*\[\s*([a-z][a-z0-9_-]{0,31})\s*\]\s*:\s*(.+?)\s*(?:\(\s*ref:\s*([^)]+)\))?\s*$",
    re.IGNORECASE,
)
_SECRET_RE = re.compile(
    r"(?:BEGIN\s+[A-Z ]*PRIVATE\s+KEY|gh[pousr]_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_-]{16,}|Bearer\s+[A-Za-z0-9._-]{16,}|postgres(?:ql)?://[^:/@\s]+:[^@\s]+@)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CapturedLesson:
    role: str
    lesson: str
    source_ref: str
    source_file: str
    source_sha256: str
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role, "lesson": self.lesson, "source_ref": self.source_ref,
            "source_file": self.source_file, "source_sha256": self.source_sha256,
            "fingerprint": self.fingerprint, "review_status": "unreviewed",
        }


def _normalize_text(text: str) -> str:
    return " ".join(text.strip().split())


def _canonical_fingerprint(role: str, lesson: str) -> str:
    raw = json.dumps({"role": role.lower(), "lesson": _normalize_text(lesson).casefold()}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_role(role: object) -> str:
    if not isinstance(role, str) or not _ROLE_RE.fullmatch(clean := role.strip().lower()):
        raise ValueError(f"invalid_role:{role!r}")
    return clean


def _validate_week_id(week_id: object) -> str:
    if not isinstance(week_id, str) or not _WEEK_RE.fullmatch(clean := week_id.strip()):
        raise ValueError(f"invalid_week_id:{week_id!r}")
    return clean


def _contains_secret(text: str) -> bool:
    return bool(_SECRET_RE.search(text))


def _parse_markdown_lessons(path: Path, rel_name: str, file_sha: str) -> tuple[list[CapturedLesson], int]:
    lessons: list[CapturedLesson] = []
    rejected = 0
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        match = _LESSON_LINE_RE.match(raw_line)
        if not match:
            continue
        role = _validate_role(match.group(1))
        text = _normalize_text(match.group(2))
        ref = (match.group(3) or f"{rel_name}#L{lineno}").strip()
        if not text or _contains_secret(raw_line):
            rejected += 1
            continue
        lessons.append(CapturedLesson(role, text, ref, rel_name, file_sha, _canonical_fingerprint(role, text)))
    return lessons, rejected


def _parse_jsonl_lessons(path: Path, rel_name: str, file_sha: str) -> tuple[list[CapturedLesson], int]:
    lessons: list[CapturedLesson] = []
    rejected = 0
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            raise ValueError(f"invalid_lesson_record:{rel_name}:{lineno}")
        role = _validate_role(obj.get("role"))
        text = _normalize_text(str(obj.get("lesson") or ""))
        ref = str(obj.get("source_ref") or f"{rel_name}#L{lineno}").strip()
        if not text or _contains_secret(text) or _contains_secret(ref):
            rejected += 1
            continue
        lessons.append(CapturedLesson(role, text, ref, rel_name, file_sha, _canonical_fingerprint(role, text)))
    return lessons, rejected


def collect_lessons(sources_dir: str | Path) -> tuple[list[CapturedLesson], int]:
    """Read lesson records deterministically from .md and .jsonl files in sources_dir."""
    root = Path(sources_dir).resolve()
    if not root.is_dir():
        raise ValueError("invalid_sources_dir")
    collected: list[CapturedLesson] = []
    rejected_total = 0
    for path in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in (".md", ".jsonl")):
        rel = path.relative_to(root).as_posix()
        file_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        items, rej = (
            _parse_markdown_lessons(path, rel, file_sha)
            if path.suffix.lower() == ".md"
            else _parse_jsonl_lessons(path, rel, file_sha)
        )
        collected.extend(items)
        rejected_total += rej
    return collected, rejected_total


def list_active_memory_lessons(active_role_packs_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Read ONLY active reviewed role packs (never staged unreviewed proposals)."""
    root = Path(active_role_packs_dir).resolve()
    if not root.is_dir():
        raise ValueError("invalid_active_role_packs_dir")
    packs: dict[str, dict[str, Any]] = {}
    for path in sorted(p for p in root.glob("*.md") if p.is_file()):
        role = _validate_role(path.stem)
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        lines = [_normalize_text(ln.lstrip("-* ").strip()).casefold() for ln in text.splitlines() if ln.strip()]
        packs[role] = {
            "path": path.name,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "normalized_lines": set(lines),
        }
    return packs


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"schema_version": 1, "captured_fingerprints": [], "role_versions": {}, "runs": []}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid_upkeep_state")
    return data


def _render_proposal_markdown(proposal: dict[str, Any]) -> str:
    lines = [
        f"# Role-Pack Proposal: `{proposal['role']}` (v{proposal['version']})",
        "",
        f"- **Week:** `{proposal['week_id']}`",
        f"- **Status:** `{proposal['status']}` (unreviewed — NOT in active memory)",
        f"- **Base active pack SHA-256:** `{proposal['base_pack_sha256'] or 'none'}`",
        "",
        "## Proposed Additions",
    ]
    for item in proposal["lessons"]:
        lines.append(f"- {item['lesson']} _(source: `{item['source_ref']}`, sha256: `{item['source_sha256'][:12]}`)_")
    lines.append("")
    return "\n".join(lines)


def run_weekly_knowledge_upkeep(
    *,
    week_id: str,
    sources_dir: str | Path,
    active_role_packs_dir: str | Path,
    staging_dir: str | Path,
) -> dict[str, Any]:
    """Capture net-new lessons into versioned staging proposals; never mutates active role packs."""
    clean_week = _validate_week_id(week_id)
    staging = Path(staging_dir).resolve()
    staging.mkdir(parents=True, exist_ok=True)
    state_path = staging / "upkeep_state.json"
    state = _load_state(state_path)
    known_fps: set[str] = set(state.get("captured_fingerprints") or [])
    role_versions: dict[str, int] = {str(k): int(v) for k, v in (state.get("role_versions") or {}).items()}

    active_packs = list_active_memory_lessons(active_role_packs_dir)
    captured, rejected_secrets = collect_lessons(sources_dir)

    by_role: dict[str, list[CapturedLesson]] = {}
    skipped_duplicate = 0
    skipped_already_active = 0
    for item in captured:
        if item.fingerprint in known_fps:
            skipped_duplicate += 1
            continue
        active = active_packs.get(item.role)
        if active is not None and item.lesson.casefold() in active["normalized_lines"]:
            skipped_already_active += 1
            known_fps.add(item.fingerprint)
            continue
        known_fps.add(item.fingerprint)
        by_role.setdefault(item.role, []).append(item)

    proposals_written: list[dict[str, Any]] = []
    for role in sorted(by_role):
        next_ver = role_versions.get(role, 0) + 1
        role_versions[role] = next_ver
        base_sha = active_packs[role]["sha256"] if role in active_packs else None
        proposal = {
            "schema_version": PROPOSAL_SCHEMA_VERSION,
            "week_id": clean_week,
            "role": role,
            "version": next_ver,
            "status": "pending_review",
            "applied_to_active_memory": False,
            "base_pack_sha256": base_sha,
            "created_at": utc_now_iso(),
            "lessons": [lesson.to_dict() for lesson in by_role[role]],
        }
        prop_dir = staging / "proposals" / role
        json_path = prop_dir / f"v{next_ver}_{clean_week}.json"
        md_path = prop_dir / f"v{next_ver}_{clean_week}.md"
        atomic_write_text(json_path, json.dumps(proposal, indent=2, sort_keys=True) + "\n")
        atomic_write_text(md_path, _render_proposal_markdown(proposal))
        proposals_written.append({
            "role": role, "version": next_ver, "lesson_count": len(by_role[role]),
            "json_path": json_path.relative_to(staging).as_posix(),
            "markdown_path": md_path.relative_to(staging).as_posix(),
            "base_pack_sha256": base_sha,
        })

    run_summary = {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "week_id": clean_week,
        "ran_at": utc_now_iso(),
        "total_scanned": len(captured),
        "net_new_lessons": sum(len(v) for v in by_role.values()),
        "skipped_duplicate": skipped_duplicate,
        "skipped_already_active": skipped_already_active,
        "rejected_secrets": rejected_secrets,
        "proposals": proposals_written,
        "active_memory_mutated": False,
    }
    state["captured_fingerprints"] = sorted(known_fps)
    state["role_versions"] = role_versions
    state.setdefault("runs", []).append(run_summary)
    atomic_write_text(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    return run_summary


@dataclass(frozen=True)
class KnowledgeUpkeepWorker:
    """Manual DBOS workflow runner for weekly knowledge upkeep (no scheduler)."""

    runtime: DBOSRuntime
    submit: Callable[[str, str | Path, str | Path, str | Path], WorkflowHandle[dict[str, Any]]]

    def shutdown(self) -> None:
        self.runtime.shutdown()


def create_knowledge_upkeep_worker(
    *,
    dsn: str | None = None,
    dsn_file: str | Path | None = None,
    schema: str = "job_knowledge_upkeep",
    executor_id: str = "upkeep-manual-1",
) -> KnowledgeUpkeepWorker:
    """Launch a manual-only DBOS runtime for knowledge upkeep (zero cron/timer activation)."""
    from dbos import DBOS

    from sov_workflow.runtime import enqueue_partitioned, launch_service_dbos, make_queue

    @DBOS.step(name="knowledge_upkeep_capture_step")
    def execute_step(week_id: str, sources: str, active_packs: str, staging: str) -> dict[str, Any]:
        return run_weekly_knowledge_upkeep(
            week_id=week_id, sources_dir=sources, active_role_packs_dir=active_packs, staging_dir=staging,
        )

    @DBOS.workflow(name="knowledge_upkeep_workflow")
    def upkeep_workflow(week_id: str, sources: str, active_packs: str, staging: str) -> dict[str, Any]:
        return execute_step(week_id, sources, active_packs, staging)

    runtime = launch_service_dbos(
        "sov-knowledge-upkeep", dsn=dsn, dsn_file=dsn_file, schema=schema, executor_id=executor_id,
    )
    try:
        queue = make_queue(DEFAULT_UPKEEP_QUEUE, global_concurrency=1, partition_concurrency=1)
    except Exception:
        runtime.shutdown()
        raise

    def submit(
        week_id: str,
        sources_dir: str | Path,
        active_role_packs_dir: str | Path,
        staging_dir: str | Path,
    ) -> WorkflowHandle[dict[str, Any]]:
        clean_week = _validate_week_id(week_id)
        src_s = str(Path(sources_dir).resolve())
        act_s = str(Path(active_role_packs_dir).resolve())
        stg_s = str(Path(staging_dir).resolve())
        wf_id = hashlib.sha256(
            json.dumps({"week_id": clean_week, "sources": src_s, "active": act_s, "staging": stg_s}, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if DBOS.get_workflow_status(wf_id) is not None:
            return DBOS.retrieve_workflow(wf_id)
        return enqueue_partitioned(
            queue, upkeep_workflow, clean_week, src_s, act_s, stg_s,
            partition_key="", workflow_id=wf_id, deduplication_id=wf_id,
        )

    return KnowledgeUpkeepWorker(runtime=runtime, submit=submit)
