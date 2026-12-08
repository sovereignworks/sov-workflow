"""DBOS Transact runtime helpers, DSN/schema validation, partitioned queues, and signal wrappers."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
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
