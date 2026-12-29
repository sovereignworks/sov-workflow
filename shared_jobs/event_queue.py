"""JOB2 shared PostgreSQL 17 blocking-claim event queue (LISTEN with deadline and locked-row retries).

Reuses ``sov_workflow.runtime`` DSN/schema helpers and provides durable submit,
LISTEN-first blocking claim with fencing leases, heartbeats, bounded retries,
and blocking typed completion waits.
"""
from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from sov_workflow.runtime import load_dsn_file, scrub_dsn, validate_schema_name

from .event_queue_schema import (
    DEFAULT_SCHEMA,
    TERMINAL_OUTCOMES,
    ClaimLease,
    ConflictingJobInputError,
    JobNotFoundError,
    JobRecord,
    JobResult,
    LeaseFenceError,
    LeaseHeartbeat,
    build_event_job_key,
    build_spec_digest,
    channel_names,
    ensure_event_queue_schema,
    row_to_claim,
    row_to_record,
    row_to_result,
    validate_event_spec,
    validate_outcome,
    validate_positive_seconds,
    validate_sha256,
)
from .event_queue_waiter import blocking_wait, open_worker_conn, parse_hint

_DEADLINE_PAD_S = 0.005
_LOCKED_ROW_RETRY_S = 0.05


def _resolve_dsn(dsn: str | None, dsn_file: str | Path | None) -> str:
    resolved = (dsn or "").strip() if dsn else (load_dsn_file(dsn_file) if dsn_file else "")
    if not resolved:
        raise ValueError("workflow_dsn_required")
    return resolved


class SharedEventQueue:
    """PostgreSQL 17 blocking-claim event queue for SOV-Workflow shared jobs."""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        dsn_file: str | Path | None = None,
        schema: str = DEFAULT_SCHEMA,
    ) -> None:
        self._dsn = _resolve_dsn(dsn, dsn_file)
        self.schema = validate_schema_name(schema)
        self.jobs_channel, self.results_channel = channel_names(self.schema)
        self._table = sql.Identifier(self.schema, "job_events")

    def __repr__(self) -> str:
        return f"SharedEventQueue(schema={self.schema!r}, dsn={scrub_dsn(self._dsn)!r})"

    def ensure_schema(self) -> str:
        """Create schema, table, and indexes idempotently."""
        with open_worker_conn(self._dsn) as conn, conn.transaction():
            return ensure_event_queue_schema(conn, self.schema)

    def _notify(self, conn: psycopg.Connection[dict[str, Any]], channel: str, payload: dict[str, Any]) -> None:
        conn.execute("SELECT pg_notify(%s, %s)", (channel, json.dumps(payload, separators=(",", ":"))))

    def _reclaim_expired(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        *,
        resource_class: str | None = None,
        job_id: str | None = None,
    ) -> int:
        clauses = [sql.SQL("status = 'claimed'"), sql.SQL("lease_expires_at <= clock_timestamp()")]
        params: list[Any] = []
        if resource_class is not None:
            clauses.append(sql.SQL("resource_class = %s"))
            params.append(resource_class)
        if job_id is not None:
            clauses.append(sql.SQL("job_id = %s"))
            params.append(job_id)
        rows = conn.execute(
            sql.SQL("SELECT job_id, resource_class, attempt, max_attempts FROM {tbl} WHERE ")
            .format(tbl=self._table)
            + sql.SQL(" AND ").join(clauses)
            + sql.SQL(" FOR UPDATE SKIP LOCKED"),
            tuple(params),
        ).fetchall()
        for row in rows:
            self._expire_single_row(conn, row)
        return len(rows)

    def _expire_single_row(self, conn: psycopg.Connection[dict[str, Any]], row: dict[str, Any]) -> None:
        jid = str(row["job_id"])
        if int(row["attempt"]) < int(row["max_attempts"]):
            conn.execute(
                sql.SQL(
                    "UPDATE {tbl} SET status = 'queued', available_at = clock_timestamp(), "
                    "worker_id = NULL, claim_token = NULL, claimed_at = NULL, lease_expires_at = NULL, "
                    "updated_at = clock_timestamp() WHERE job_id = %s"
                ).format(tbl=self._table),
                (jid,),
            )
            self._notify(conn, self.jobs_channel, {"job_id": jid, "resource_class": row["resource_class"], "event": "requeued"})
            return
        conn.execute(
            sql.SQL(
                "UPDATE {tbl} SET status = 'timed_out', outcome = 'timed_out', "
                "error_detail = 'lease_expired_attempts_exhausted', "
                "worker_id = NULL, claim_token = NULL, claimed_at = NULL, lease_expires_at = NULL, "
                "completed_at = clock_timestamp(), updated_at = clock_timestamp() WHERE job_id = %s"
            ).format(tbl=self._table),
            (jid,),
        )
        self._notify(conn, self.results_channel, {"job_id": jid, "outcome": "timed_out"})

    def submit_job(
        self,
        *,
        program: str,
        work_id: str,
        revision: str,
        resource_class: str,
        payload_ref: str,
        payload_sha256: str,
        max_attempts: int = 3,
        dedup_key: str | None = None,
    ) -> JobRecord:
        """Durably submit a typed job event with dedup/conflict check and transactional NOTIFY."""
        spec = validate_event_spec(
            program=program, work_id=work_id, revision=revision,
            resource_class=resource_class, payload_ref=payload_ref,
            payload_sha256=payload_sha256, max_attempts=max_attempts,
        )
        job_id = build_event_job_key(spec, dedup_key=dedup_key)
        spec_digest = build_spec_digest(spec)
        with open_worker_conn(self._dsn) as conn, conn.transaction():
            inserted = conn.execute(
                sql.SQL(
                    "INSERT INTO {tbl} (job_id, program, work_id, revision, resource_class, "
                    "payload_ref, payload_sha256, spec_digest, status, max_attempts) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s) "
                    "ON CONFLICT (job_id) DO NOTHING RETURNING *"
                ).format(tbl=self._table),
                (
                    job_id, spec.program, spec.work_id, spec.revision, spec.resource_class,
                    spec.payload_ref, spec.payload_sha256, spec_digest, spec.max_attempts,
                ),
            ).fetchone()
            if inserted is not None:
                self._notify(conn, self.jobs_channel, {"job_id": job_id, "resource_class": spec.resource_class, "event": "submitted"})
                return row_to_record(inserted, created=True)
            existing = conn.execute(
                sql.SQL("SELECT * FROM {tbl} WHERE job_id = %s").format(tbl=self._table),
                (job_id,),
            ).fetchone()
            if existing is None or str(existing["spec_digest"]) != spec_digest:
                raise ConflictingJobInputError("conflicting_job_input")
            return row_to_record(existing, created=False)

    def get_job(self, job_id: str) -> JobRecord | None:
        with open_worker_conn(self._dsn) as conn, conn.transaction():
            row = conn.execute(
                sql.SQL("SELECT * FROM {tbl} WHERE job_id = %s").format(tbl=self._table),
                (job_id,),
            ).fetchone()
            return row_to_record(row) if row is not None else None

    def _try_claim_once(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        resource_class: str,
        worker_id: str,
        lease_s: float,
    ) -> tuple[ClaimLease | None, float | None]:
        self._reclaim_expired(conn, resource_class=resource_class)
        candidate = conn.execute(
            sql.SQL(
                "SELECT job_id FROM {tbl} WHERE resource_class = %s AND status = 'queued' "
                "AND available_at <= clock_timestamp() "
                "ORDER BY available_at ASC, created_at ASC, job_id ASC "
                "FOR UPDATE SKIP LOCKED LIMIT 1"
            ).format(tbl=self._table),
            (resource_class,),
        ).fetchone()
        if candidate is not None:
            token = secrets.token_hex(24)
            claimed = conn.execute(
                sql.SQL(
                    "UPDATE {tbl} SET status = 'claimed', attempt = attempt + 1, worker_id = %s, "
                    "claim_token = %s, claimed_at = clock_timestamp(), "
                    "lease_expires_at = clock_timestamp() + make_interval(secs => %s), "
                    "updated_at = clock_timestamp() WHERE job_id = %s RETURNING *"
                ).format(tbl=self._table),
                (worker_id, token, lease_s, candidate["job_id"]),
            ).fetchone()
            assert claimed is not None
            self._notify(conn, self.results_channel, {"job_id": str(claimed["job_id"]), "event": "claimed"})
            return row_to_claim(claimed), None
        row = conn.execute(
            sql.SQL(
                "WITH snap AS (SELECT clock_timestamp() AS now_ts) "
                "SELECT "
                "MIN(CASE "
                "WHEN status = 'queued' AND available_at > snap.now_ts "
                "THEN EXTRACT(EPOCH FROM (available_at - snap.now_ts)) "
                "WHEN status = 'claimed' AND lease_expires_at > snap.now_ts "
                "THEN EXTRACT(EPOCH FROM (lease_expires_at - snap.now_ts)) "
                "END) AS next_s, "
                "COALESCE(BOOL_OR("
                "(status = 'queued' AND available_at <= snap.now_ts) "
                "OR (status = 'claimed' AND lease_expires_at <= snap.now_ts)"
                "), FALSE) AS has_due_or_overdue "
                "FROM {tbl}, snap "
                "WHERE resource_class = %s AND status IN ('queued', 'claimed')"
            ).format(tbl=self._table),
            (resource_class,),
        ).fetchone()
        raw = row["next_s"] if row is not None else None
        deadline = (max(0.0, float(raw)) + _DEADLINE_PAD_S) if raw is not None else None
        if row is not None and bool(row["has_due_or_overdue"]):
            deadline = _LOCKED_ROW_RETRY_S if deadline is None else min(deadline, _LOCKED_ROW_RETRY_S)
        return None, deadline

    def _try_result_once(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        job_id: str,
    ) -> tuple[JobResult | None, float | None]:
        self._reclaim_expired(conn, job_id=job_id)
        row = conn.execute(
            sql.SQL(
                "SELECT *, EXTRACT(EPOCH FROM (lease_expires_at - clock_timestamp())) AS lease_delta_s, "
                "EXTRACT(EPOCH FROM (available_at - clock_timestamp())) AS avail_delta_s "
                "FROM {tbl} WHERE job_id = %s"
            ).format(tbl=self._table),
            (job_id,),
        ).fetchone()
        if row is None:
            raise JobNotFoundError(job_id)
        if row["status"] in TERMINAL_OUTCOMES:
            return row_to_result(row), None
        delta = row["lease_delta_s"] if row["status"] == "claimed" else row["avail_delta_s"]
        if delta is not None and float(delta) > 0.0:
            return None, float(delta) + _DEADLINE_PAD_S
        return None, None

    def claim_job(
        self,
        resource_class: str,
        worker_id: str,
        *,
        lease_s: float = 120.0,
        wait_s: float = 55.0,
        stop_event: threading.Event | None = None,
        lifecycle_hook: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> ClaimLease | None:
        """Block-claim the next job for resource_class; returns None on wait timeout."""
        clean_rc = resource_class.strip() if isinstance(resource_class, str) else ""
        clean_worker = worker_id.strip() if isinstance(worker_id, str) else ""
        if not clean_rc:
            raise ValueError("invalid_resource_class")
        if not clean_worker:
            raise ValueError("invalid_worker_id")
        lease_val = validate_positive_seconds("lease_s", lease_s)
        wait_val = validate_positive_seconds("wait_s", wait_s, allow_zero=True)

        def is_relevant(payload: str) -> bool:
            meta = parse_hint(payload)
            return meta is None or meta.get("resource_class") in (None, clean_rc)

        return blocking_wait(
            dsn=self._dsn,
            channel=self.jobs_channel,
            wait_s=wait_val,
            try_acquire=lambda conn: self._try_claim_once(conn, clean_rc, clean_worker, lease_val),
            is_relevant=is_relevant,
            stop_event=stop_event,
            lifecycle_hook=lifecycle_hook,
        )

    def heartbeat_job(self, job_id: str, claim_token: str, *, lease_s: float = 120.0) -> LeaseHeartbeat:
        """Extend an active, unexpired, matching-token lease."""
        lease_val = validate_positive_seconds("lease_s", lease_s)
        if not isinstance(claim_token, str) or not claim_token.strip():
            raise LeaseFenceError("invalid_claim_token")
        with open_worker_conn(self._dsn) as conn, conn.transaction():
            # Lock the row first so Statement 2 evaluates clock_timestamp() after any lock wait/rollback.
            locked = conn.execute(
                sql.SQL("SELECT resource_class, lease_expires_at AS prev_expires_at FROM {tbl} WHERE job_id = %s FOR UPDATE").format(tbl=self._table),
                (job_id,),
            ).fetchone()
            if locked is None:
                raise JobNotFoundError(job_id)
            row = conn.execute(
                sql.SQL(
                    "UPDATE {tbl} SET lease_expires_at = clock_timestamp() + make_interval(secs => %s), "
                    "updated_at = clock_timestamp() "
                    "WHERE job_id = %s AND status = 'claimed' AND claim_token = %s "
                    "AND lease_expires_at > clock_timestamp() "
                    "RETURNING job_id, attempt, worker_id, claim_token, resource_class, lease_expires_at, updated_at"
                ).format(tbl=self._table),
                (lease_val, job_id, claim_token),
            ).fetchone()
            if row is not None:
                prev_exp = locked["prev_expires_at"]
                if prev_exp is not None and row["lease_expires_at"] < prev_exp:
                    self._notify(conn, self.jobs_channel, {"job_id": job_id, "resource_class": row["resource_class"], "event": "lease_shortened"})
                    self._notify(conn, self.results_channel, {"job_id": job_id, "event": "lease_shortened"})
                return LeaseHeartbeat(
                    job_id=str(row["job_id"]), claim_token=str(row["claim_token"]),
                    attempt=int(row["attempt"]), worker_id=str(row["worker_id"]),
                    lease_expires_at=row["lease_expires_at"], updated_at=row["updated_at"],
                )
            self._raise_fence_or_not_found(conn, job_id)
            raise AssertionError("unreachable")

    def release_job(
        self,
        job_id: str,
        claim_token: str,
        *,
        retry_delay_s: float = 0.0,
        error_detail: str | None = None,
    ) -> JobRecord:
        """Release an active fenced lease for bounded retry or terminal failure if attempts exhausted."""
        delay_val = validate_positive_seconds("retry_delay_s", retry_delay_s, allow_zero=True)
        if not isinstance(claim_token, str) or not claim_token.strip():
            raise LeaseFenceError("invalid_claim_token")
        with open_worker_conn(self._dsn) as conn, conn.transaction():
            row = conn.execute(
                sql.SQL(
                    "SELECT * FROM {tbl} WHERE job_id = %s AND status = 'claimed' "
                    "AND claim_token = %s AND lease_expires_at > clock_timestamp() FOR UPDATE"
                ).format(tbl=self._table),
                (job_id, claim_token),
            ).fetchone()
            if row is None:
                self._raise_fence_or_not_found(conn, job_id)
            assert row is not None
            if int(row["attempt"]) < int(row["max_attempts"]):
                updated = conn.execute(
                    sql.SQL(
                        "UPDATE {tbl} SET status = 'queued', "
                        "available_at = clock_timestamp() + make_interval(secs => %s), "
                        "error_detail = %s, worker_id = NULL, claim_token = NULL, "
                        "claimed_at = NULL, lease_expires_at = NULL, updated_at = clock_timestamp() "
                        "WHERE job_id = %s AND status = 'claimed' AND claim_token = %s "
                        "AND lease_expires_at > clock_timestamp() RETURNING *"
                    ).format(tbl=self._table),
                    (delay_val, error_detail, job_id, claim_token),
                ).fetchone()
                if updated is None:
                    self._raise_fence_or_not_found(conn, job_id)
                self._notify(conn, self.jobs_channel, {"job_id": job_id, "resource_class": row["resource_class"], "event": "released"})
            else:
                updated = conn.execute(
                    sql.SQL(
                        "UPDATE {tbl} SET status = 'failed', outcome = 'failed', "
                        "error_detail = %s, worker_id = NULL, claim_token = NULL, "
                        "claimed_at = NULL, lease_expires_at = NULL, "
                        "completed_at = clock_timestamp(), updated_at = clock_timestamp() "
                        "WHERE job_id = %s AND status = 'claimed' AND claim_token = %s "
                        "AND lease_expires_at > clock_timestamp() RETURNING *"
                    ).format(tbl=self._table),
                    (error_detail or "attempts_exhausted", job_id, claim_token),
                ).fetchone()
                if updated is None:
                    self._raise_fence_or_not_found(conn, job_id)
                self._notify(conn, self.results_channel, {"job_id": job_id, "outcome": "failed"})
            assert updated is not None
            return row_to_record(updated)

    def complete_job(
        self,
        job_id: str,
        claim_token: str,
        *,
        outcome: str,
        result_ref: str | None = None,
        result_sha256: str | None = None,
        error_detail: str | None = None,
    ) -> JobResult:
        """Write one durable terminal result under strict claim_token + unexpired lease fencing."""
        valid_outcome = validate_outcome(outcome)
        if not isinstance(claim_token, str) or not claim_token.strip():
            raise LeaseFenceError("invalid_claim_token")
        clean_sha = validate_sha256("result_sha256", result_sha256) if result_sha256 is not None else None
        with open_worker_conn(self._dsn) as conn, conn.transaction():
            # Lock the row first so Statement 2 evaluates clock_timestamp() after any lock wait/rollback.
            locked = conn.execute(
                sql.SQL("SELECT status FROM {tbl} WHERE job_id = %s FOR UPDATE").format(tbl=self._table),
                (job_id,),
            ).fetchone()
            if locked is None:
                raise JobNotFoundError(job_id)
            row = conn.execute(
                sql.SQL(
                    "UPDATE {tbl} SET status = %s, outcome = %s, result_ref = %s, "
                    "result_sha256 = %s, error_detail = %s, claim_token = NULL, "
                    "lease_expires_at = NULL, completed_at = clock_timestamp(), "
                    "updated_at = clock_timestamp() "
                    "WHERE job_id = %s AND status = 'claimed' AND claim_token = %s "
                    "AND lease_expires_at > clock_timestamp() RETURNING *"
                ).format(tbl=self._table),
                (valid_outcome, valid_outcome, result_ref, clean_sha, error_detail, job_id, claim_token),
            ).fetchone()
            if row is not None:
                self._notify(conn, self.results_channel, {"job_id": job_id, "outcome": valid_outcome})
                return row_to_result(row)
            self._raise_fence_or_not_found(conn, job_id)
            raise AssertionError("unreachable")

    def wait_result(
        self,
        job_id: str,
        *,
        wait_s: float = 55.0,
        stop_event: threading.Event | None = None,
        lifecycle_hook: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> JobResult | None:
        """Block until job_id reaches a durable terminal result; returns None on wait timeout."""
        wait_val = validate_positive_seconds("wait_s", wait_s, allow_zero=True)

        def is_relevant(payload: str) -> bool:
            meta = parse_hint(payload)
            return meta is None or meta.get("job_id") in (None, job_id)

        return blocking_wait(
            dsn=self._dsn,
            channel=self.results_channel,
            wait_s=wait_val,
            try_acquire=lambda conn: self._try_result_once(conn, job_id),
            is_relevant=is_relevant,
            stop_event=stop_event,
            lifecycle_hook=lifecycle_hook,
        )

    def _raise_fence_or_not_found(self, conn: psycopg.Connection[dict[str, Any]], job_id: str) -> None:
        row = conn.execute(
            sql.SQL("SELECT status FROM {tbl} WHERE job_id = %s").format(tbl=self._table),
            (job_id,),
        ).fetchone()
        if row is None:
            raise JobNotFoundError(job_id)
        raise LeaseFenceError(f"lease_fenced:{row['status']}")
