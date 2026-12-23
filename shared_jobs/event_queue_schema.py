"""JOB2 shared blocking-claim event queue schema, validation, and data types.

Execution guarantee: at_least_once with durable deduplication and claim-token fencing.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import sql

from sov_workflow.runtime import validate_schema_name

DEFAULT_DB_NAME = "sov_jobs"
DEFAULT_SCHEMA = "sov_jobs"
JOBS_NOTIFY_CHANNEL = "sov_jobs"
RESULTS_NOTIFY_CHANNEL = "sov_job_results"
EXECUTION_GUARANTEE = "at_least_once_with_durable_dedup_and_fencing"
TERMINAL_OUTCOMES: tuple[str, ...] = ("succeeded", "failed", "timed_out", "cancelled")

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class EventQueueError(Exception):
    """Base error for the shared blocking-claim event queue."""


class ConflictingJobInputError(EventQueueError, ValueError):
    """Raised when a duplicate dedup key arrives with disagreeing spec fields."""


class LeaseFenceError(EventQueueError):
    """Raised when a write uses a stale claim token, expired lease, or terminal job."""


class JobNotFoundError(EventQueueError, KeyError):
    """Raised when a referenced job_id does not exist."""


@dataclass(frozen=True)
class JobSpec:
    program: str
    work_id: str
    revision: str
    resource_class: str
    payload_ref: str
    payload_sha256: str
    max_attempts: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "program": self.program,
            "work_id": self.work_id,
            "revision": self.revision,
            "resource_class": self.resource_class,
            "payload_ref": self.payload_ref,
            "payload_sha256": self.payload_sha256,
            "max_attempts": self.max_attempts,
        }


@dataclass(frozen=True)
class JobRecord:
    job_id: str
    spec: JobSpec
    status: str
    attempt: int
    available_at: datetime
    worker_id: str | None
    lease_expires_at: datetime | None
    outcome: str | None
    result_ref: str | None
    result_sha256: str | None
    error_detail: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    created: bool = False
    execution_guarantee: str = EXECUTION_GUARANTEE


@dataclass(frozen=True)
class ClaimLease:
    job_id: str
    claim_token: str
    attempt: int
    max_attempts: int
    worker_id: str
    claimed_at: datetime
    lease_expires_at: datetime
    spec: JobSpec
    execution_guarantee: str = EXECUTION_GUARANTEE


@dataclass(frozen=True)
class LeaseHeartbeat:
    job_id: str
    claim_token: str
    attempt: int
    worker_id: str
    lease_expires_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class JobResult:
    job_id: str
    outcome: str
    attempt: int
    max_attempts: int
    result_ref: str | None
    result_sha256: str | None
    error_detail: str | None
    completed_at: datetime
    spec: JobSpec
    execution_guarantee: str = EXECUTION_GUARANTEE


def _require_token(name: str, value: object, *, max_len: int = 128) -> str:
    if not isinstance(value, str):
        raise ValueError(f"invalid_{name}")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or not _SAFE_TOKEN_RE.fullmatch(cleaned):
        raise ValueError(f"invalid_{name}")
    return cleaned


def _require_nonempty_str(name: str, value: object, *, max_len: int = 1024) -> str:
    if not isinstance(value, str):
        raise ValueError(f"invalid_{name}")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"invalid_{name}")
    return cleaned


def validate_sha256(name: str, value: object) -> str:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise ValueError(f"invalid_{name}")
    return value


def validate_positive_seconds(name: str, value: object, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid_{name}")
    val = float(value)
    if not math.isfinite(val) or val < 0.0 or (not allow_zero and val <= 0.0):
        raise ValueError(f"invalid_{name}")
    return val


def validate_outcome(outcome: object) -> str:
    if not isinstance(outcome, str) or outcome not in TERMINAL_OUTCOMES:
        raise ValueError(f"invalid_outcome:{outcome!r}")
    return outcome


def validate_event_spec(
    *,
    program: object,
    work_id: object,
    revision: object,
    resource_class: object,
    payload_ref: object,
    payload_sha256: object,
    max_attempts: object = 3,
) -> JobSpec:
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("invalid_max_attempts")
    return JobSpec(
        program=_require_token("program", program),
        work_id=_require_token("work_id", work_id),
        revision=_require_token("revision", revision),
        resource_class=_require_token("resource_class", resource_class),
        payload_ref=_require_nonempty_str("payload_ref", payload_ref),
        payload_sha256=validate_sha256("payload_sha256", payload_sha256),
        max_attempts=max_attempts,
    )


def _canonical_digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_event_job_key(spec: JobSpec, *, dedup_key: str | None = None) -> str:
    if dedup_key is not None:
        return _canonical_digest({"dedup_key": _require_nonempty_str("dedup_key", dedup_key, max_len=256)})
    return _canonical_digest({
        "program": spec.program,
        "work_id": spec.work_id,
        "resource_class": spec.resource_class,
    })


def build_spec_digest(spec: JobSpec) -> str:
    return _canonical_digest(spec.to_dict())


def channel_names(schema: str) -> tuple[str, str]:
    valid = validate_schema_name(schema)
    if valid == DEFAULT_SCHEMA:
        return JOBS_NOTIFY_CHANNEL, RESULTS_NOTIFY_CHANNEL
    return f"{JOBS_NOTIFY_CHANNEL}_{valid}", f"{RESULTS_NOTIFY_CHANNEL}_{valid}"


def ensure_event_queue_schema(conn: Any, schema: str = DEFAULT_SCHEMA) -> str:
    """Create the isolated JOB2 schema, table, and indexes idempotently on PostgreSQL 17."""
    valid = validate_schema_name(schema)
    sch = sql.Identifier(valid)
    tbl = sql.Identifier(valid, "job_events")
    idx_claim = sql.Identifier(f"idx_{valid}_job_events_claimable")
    idx_lease = sql.Identifier(f"idx_{valid}_job_events_lease_expiry")
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sch))
    conn.execute(
        sql.SQL(
            """CREATE TABLE IF NOT EXISTS {tbl} (
                job_id TEXT PRIMARY KEY,
                program TEXT NOT NULL, work_id TEXT NOT NULL, revision TEXT NOT NULL,
                resource_class TEXT NOT NULL, payload_ref TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
                spec_digest TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('queued', 'claimed', 'succeeded', 'failed', 'timed_out', 'cancelled')),
                attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
                max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
                available_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                worker_id TEXT, claim_token TEXT, claimed_at TIMESTAMPTZ, lease_expires_at TIMESTAMPTZ,
                outcome TEXT CHECK (outcome IS NULL OR outcome IN ('succeeded', 'failed', 'timed_out', 'cancelled')),
                result_ref TEXT, result_sha256 TEXT, error_detail TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                completed_at TIMESTAMPTZ,
                CHECK (
                    (status IN ('queued', 'claimed') AND outcome IS NULL AND completed_at IS NULL)
                    OR (status IN ('succeeded', 'failed', 'timed_out', 'cancelled') AND outcome IS NOT NULL AND outcome = status AND completed_at IS NOT NULL)
                ),
                CHECK (
                    (status = 'claimed' AND worker_id IS NOT NULL AND claim_token IS NOT NULL AND lease_expires_at IS NOT NULL)
                    OR (status <> 'claimed' AND claim_token IS NULL AND lease_expires_at IS NULL)
                )
            )"""
        ).format(tbl=tbl)
    )
    conn.execute(
        sql.SQL(
            "CREATE INDEX IF NOT EXISTS {idx} ON {tbl} (resource_class, available_at, created_at, job_id) "
            "WHERE status = 'queued'"
        ).format(idx=idx_claim, tbl=tbl)
    )
    conn.execute(
        sql.SQL(
            "CREATE INDEX IF NOT EXISTS {idx} ON {tbl} (resource_class, lease_expires_at) "
            "WHERE status = 'claimed'"
        ).format(idx=idx_lease, tbl=tbl)
    )
    return valid


def row_to_spec(row: Mapping[str, Any]) -> JobSpec:
    return JobSpec(
        program=str(row["program"]),
        work_id=str(row["work_id"]),
        revision=str(row["revision"]),
        resource_class=str(row["resource_class"]),
        payload_ref=str(row["payload_ref"]),
        payload_sha256=str(row["payload_sha256"]),
        max_attempts=int(row["max_attempts"]),
    )


def row_to_record(row: Mapping[str, Any], *, created: bool = False) -> JobRecord:
    return JobRecord(
        job_id=str(row["job_id"]),
        spec=row_to_spec(row),
        status=str(row["status"]),
        attempt=int(row["attempt"]),
        available_at=row["available_at"],
        worker_id=row["worker_id"],
        lease_expires_at=row["lease_expires_at"],
        outcome=row["outcome"],
        result_ref=row["result_ref"],
        result_sha256=row["result_sha256"],
        error_detail=row["error_detail"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
        created=created,
    )


def row_to_claim(row: Mapping[str, Any]) -> ClaimLease:
    return ClaimLease(
        job_id=str(row["job_id"]),
        claim_token=str(row["claim_token"]),
        attempt=int(row["attempt"]),
        max_attempts=int(row["max_attempts"]),
        worker_id=str(row["worker_id"]),
        claimed_at=row["claimed_at"],
        lease_expires_at=row["lease_expires_at"],
        spec=row_to_spec(row),
    )


def row_to_result(row: Mapping[str, Any]) -> JobResult:
    return JobResult(
        job_id=str(row["job_id"]),
        outcome=str(row["outcome"]),
        attempt=int(row["attempt"]),
        max_attempts=int(row["max_attempts"]),
        result_ref=row["result_ref"],
        result_sha256=row["result_sha256"],
        error_detail=row["error_detail"],
        completed_at=row["completed_at"],
        spec=row_to_spec(row),
    )
