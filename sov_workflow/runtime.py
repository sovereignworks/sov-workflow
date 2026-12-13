"""DBOS Transact runtime helpers, DSN/schema validation, partitioned queues, and signal wrappers."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dbos import (
    DBOS,
    DBOSClient,
    DBOSConfig,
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
    val = str(mode or "autonomous_sprint").strip()
    if val not in EXECUTION_MODES:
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
    if cpath_raw and want_sha:
        cpath = Path(cpath_raw)
        if not cpath.is_file() or hashlib.sha256(cpath.read_bytes()).hexdigest() != want_sha:
            raise ValueError("execution_binding_contract_sha_mismatch")
    if data.get("execution_mode"):
        validate_execution_mode(str(data["execution_mode"]))
    return data


def apply_execution_binding(args: Any) -> str | None:
    """Apply immutable execution_binding overrides onto parsed CLI args and return bound sprint_id."""
    bound_sprint_id: str | None = args.sprint_id
    if not args.execution_binding:
        return bound_sprint_id
    binding = load_execution_binding(Path(args.execution_binding), expected_program=args.program)
    if binding.get("oracle_contract_path"):
        args.oracle_contract = str(binding["oracle_contract_path"])
    if binding.get("execution_mode"):
        args.execution_mode = str(binding["execution_mode"])
    if binding.get("stop_before_merge"):
        args.stop_before_merge = True
    return str(binding["sprint_id"])


def new_sprint_telemetry(execution_mode: str = "autonomous_sprint") -> dict[str, Any]:
    return {
        "execution_mode": execution_mode, "started_at": utc_now_iso(),
        "autonomous_completions": 0, "auto_recovered_failures": 0, "escalations_paused": 0,
        "neon_interventions": 0, "human_interventions": 0,
        "phase_timings_s": {"coding": 0.0, "ci_wait": 0.0, "review": 0.0, "ship": 0.0, "oracle": 0.0},
        "model_calls": {"author": 0, "review": 0, "oracle": 0},
        "usage": [], "stage_timestamps": {},
    }


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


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
    usage_list = tel.setdefault("usage", [])
    keys = ("call_id", "family", "lane_key", "model", "input_tokens", "output_tokens", "cache_read_tokens")
    for item in items or []:
        if isinstance(item, dict):
            rec = {k: item[k] for k in keys if item.get(k) is not None}
            if rec:
                usage_list.append({"stage": stage, **rec})

_SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_DSN_CRED_RE = re.compile(r"(postgres(?:ql)?(?:\+\w+)?://[^:/@\s]+:)([^@\s]+)(@)")
_SENSITIVE_KEY_RE = re.compile(r"(token|password|passwd|secret|dsn|authorization|api[_-]?key|cookie)", re.IGNORECASE)


def validate_schema_name(schema: str) -> str:
    """Validate a PostgreSQL workflow schema identifier against strict allowlist characters."""
    s = str(schema or "").strip()
    if not _SCHEMA_RE.match(s):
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
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                out[ks] = "<redacted>"
            else:
                out[ks] = scrub_secrets_obj(v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub_secrets_obj(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return scrub_dsn(value)
    return value


def load_dsn_file(path: str | Path) -> str:
    """Load a PostgreSQL/SQLite DSN from a regular file without leaking its contents on failure."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"workflow_dsn_file_missing:{p.name}")
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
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
    cfg: DBOSConfig = {
        "name": service_name,
        "system_database_url": resolved_dsn,
        "dbos_system_schema": validated_schema,
        "application_version": app_version,
        "executor_id": executor_id,
        "serializer": DBOSPortableJSONSerializer(),
        "enable_otlp": False,
        "use_listen_notify": use_listen_notify,
        "run_migrations": run_migrations,
    }
    DBOS(config=cfg)
    DBOS.launch()
    return DBOSRuntime(service_name=service_name, schema=validated_schema, app_version=app_version)


def make_queue(
    name: str,
    *,
    partition_concurrency: int | None = 1,
    global_concurrency: int | None = None,
    polling_interval_sec: float = 0.5,
) -> Queue:
    """Register (or update) a durable DBOS queue after DBOS.launch()."""
    return DBOS.register_queue(
        name,
        global_concurrency=global_concurrency,
        partition_concurrency=partition_concurrency,
        polling_interval_sec=polling_interval_sec,
    )


def enqueue_partitioned[R](
    queue: Queue | str,
    fn: Callable[..., R],
    *args: Any,
    partition_key: str,
    workflow_id: str | None = None,
    deduplication_id: str | None = None,
    **kwargs: Any,
) -> WorkflowHandle[R]:
    """Durably enqueue a DBOS workflow onto a partitioned queue with optional workflow & dedup IDs."""
    opts = SetEnqueueOptions(queue_partition_key=partition_key, deduplication_id=deduplication_id)
    qname = queue if isinstance(queue, str) else queue.name
    if workflow_id:
        with SetWorkflowID(workflow_id), opts:
            return DBOS.enqueue_workflow(qname, fn, *args, **kwargs)
    with opts:
        return DBOS.enqueue_workflow(qname, fn, *args, **kwargs)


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
    if client is not None:
        client.send(workflow_id, payload, topic=topic, idempotency_key=idempotency_key)
    else:
        DBOS.send(workflow_id, payload, topic=topic, idempotency_key=idempotency_key)
