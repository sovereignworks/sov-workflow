"""JOB2 authenticated HTTP long-poll adapter over SharedEventQueue (loopback-first)."""
from __future__ import annotations

import hmac
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .event_queue import SharedEventQueue
from .event_queue_schema import (
    ClaimLease,
    ConflictingJobInputError,
    JobNotFoundError,
    JobRecord,
    JobResult,
    JobSpec,
    LeaseFenceError,
    LeaseHeartbeat,
    validate_positive_seconds,
)

DEFAULT_MAX_WAIT_S = 55.0
DEFAULT_MAX_BODY_BYTES = 65536
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


@dataclass(frozen=True)
class TokenPolicy:
    """Least-privilege synthetic/scoped token policy for HTTP callers."""

    principal: str
    scopes: frozenset[str]
    allowed_resource_classes: frozenset[str] | None = None
    allowed_programs: frozenset[str] | None = None

    def allows_resource(self, resource_class: str) -> bool:
        return self.allowed_resource_classes is None or resource_class in self.allowed_resource_classes

    def allows_program(self, program: str) -> bool:
        return self.allowed_programs is None or program in self.allowed_programs


def authenticate_bearer(auth_header: str | None, policies: Mapping[str, TokenPolicy]) -> TokenPolicy | None:
    """Constant-time bearer token authentication."""
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    presented = auth_header[7:].strip()
    if not presented:
        return None
    matched: TokenPolicy | None = None
    for secret, policy in policies.items():
        if hmac.compare_digest(presented, secret):
            matched = policy
    return matched


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _spec_dict(spec: JobSpec) -> dict[str, Any]:
    return spec.to_dict()


def _record_dict(rec: JobRecord) -> dict[str, Any]:
    return {
        "job_id": rec.job_id, "spec": _spec_dict(rec.spec), "status": rec.status,
        "attempt": rec.attempt, "available_at": _iso(rec.available_at), "worker_id": rec.worker_id,
        "lease_expires_at": _iso(rec.lease_expires_at), "outcome": rec.outcome,
        "result_ref": rec.result_ref, "result_sha256": rec.result_sha256,
        "error_detail": rec.error_detail, "created_at": _iso(rec.created_at),
        "updated_at": _iso(rec.updated_at), "completed_at": _iso(rec.completed_at),
        "execution_guarantee": rec.execution_guarantee,
    }


def _claim_dict(lease: ClaimLease) -> dict[str, Any]:
    return {
        "job_id": lease.job_id, "claim_token": lease.claim_token, "attempt": lease.attempt,
        "max_attempts": lease.max_attempts, "worker_id": lease.worker_id,
        "claimed_at": _iso(lease.claimed_at), "lease_expires_at": _iso(lease.lease_expires_at),
        "spec": _spec_dict(lease.spec), "execution_guarantee": lease.execution_guarantee,
    }


def _heartbeat_dict(hb: LeaseHeartbeat) -> dict[str, Any]:
    return {
        "job_id": hb.job_id, "claim_token": hb.claim_token, "attempt": hb.attempt,
        "worker_id": hb.worker_id, "lease_expires_at": _iso(hb.lease_expires_at),
        "updated_at": _iso(hb.updated_at),
    }


def _result_dict(res: JobResult) -> dict[str, Any]:
    return {
        "job_id": res.job_id, "outcome": res.outcome, "attempt": res.attempt,
        "max_attempts": res.max_attempts, "result_ref": res.result_ref,
        "result_sha256": res.result_sha256, "error_detail": res.error_detail,
        "completed_at": _iso(res.completed_at), "spec": _spec_dict(res.spec),
        "execution_guarantee": res.execution_guarantee,
    }


def _parse_bounded_wait(raw: object, max_wait_s: float) -> float:
    if isinstance(raw, str):
        try:
            raw = float(raw)
        except ValueError as exc:
            raise ValueError("invalid_wait_s") from exc
    val = validate_positive_seconds("wait_s", raw, allow_zero=True)
    if val > max_wait_s:
        raise ValueError("wait_s_exceeds_max")
    return val


def _job_access_allowed(policy: TokenPolicy, job: JobRecord) -> bool:
    return policy.allows_resource(job.spec.resource_class) and policy.allows_program(job.spec.program)


class EventQueueHTTPServer(ThreadingHTTPServer):
    """Loopback-first threaded HTTP server wrapping SharedEventQueue."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        queue: SharedEventQueue,
        token_policies: Mapping[str, TokenPolicy],
        *,
        max_wait_s: float = DEFAULT_MAX_WAIT_S,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        allow_non_loopback: bool = False,
        lifecycle_hook: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        host = server_address[0]
        if not allow_non_loopback and host not in _LOOPBACK_HOSTS:
            raise ValueError(f"non_loopback_bind_forbidden:{host!r}")
        self.queue = queue
        self.token_policies = dict(token_policies)
        self.max_wait_s = validate_positive_seconds("max_wait_s", max_wait_s)
        self.max_body_bytes = int(max_body_bytes)
        self.stop_event = threading.Event()
        self.lifecycle_hook = lifecycle_hook
        super().__init__(server_address, _EventQueueHandler)

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class _EventQueueHandler(BaseHTTPRequestHandler):
    server: EventQueueHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        _ = (format, args)

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            return None
        if length < 0 or length > self.server.max_body_bytes:
            self._send_json(413, {"ok": False, "error": "payload_too_large"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return None
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "invalid_json_object"})
            return None
        return body

    def _require_auth(self, *allowed_scopes: str) -> TokenPolicy | None:
        policy = authenticate_bearer(self.headers.get("Authorization"), self.server.token_policies)
        if policy is None:
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return None
        if allowed_scopes and not (policy.scopes & set(allowed_scopes)):
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return None
        return policy

    def _load_authorized_job(self, policy: TokenPolicy, job_id: str) -> JobRecord | None:
        job = self.server.queue.get_job(job_id)
        if job is None:
            self._send_json(404, {"ok": False, "error": "job_not_found"})
            return None
        if not _job_access_allowed(policy, job):
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return None
        return job

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        parts = [seg for seg in parsed.path.split("/") if seg]
        if parsed.path == "/health":
            self._send_json(200, {"ok": True, "schema": self.server.queue.schema})
            return
        if len(parts) == 3 and parts[:2] == ["v1", "jobs"]:
            self._handle_get_job(parts[2])
            return
        if len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "result":
            self._handle_wait_result(parts[2], parse_qs(parsed.query))
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        parts = [seg for seg in urlparse(self.path).path.split("/") if seg]
        if parts == ["v1", "jobs"]:
            self._handle_submit()
            return
        if parts == ["v1", "jobs", "claim"]:
            self._handle_claim()
            return
        if len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] in ("heartbeat", "release", "complete"):
            self._handle_lease_action(parts[2], parts[3])
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def _handle_get_job(self, job_id: str) -> None:
        policy = self._require_auth("read", "submit", "claim")
        if policy is None:
            return
        job = self._load_authorized_job(policy, job_id)
        if job is not None:
            self._send_json(200, {"ok": True, "job": _record_dict(job)})

    def _handle_wait_result(self, job_id: str, query: dict[str, list[str]]) -> None:
        policy = self._require_auth("read", "submit")
        if policy is None:
            return
        if self._load_authorized_job(policy, job_id) is None:
            return
        raw_wait = query.get("wait_s", ["0"])[0]
        try:
            wait_s = _parse_bounded_wait(raw_wait, self.server.max_wait_s)
            res = self.server.queue.wait_result(
                job_id, wait_s=wait_s, stop_event=self.server.stop_event,
                lifecycle_hook=self.server.lifecycle_hook,
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except JobNotFoundError:
            self._send_json(404, {"ok": False, "error": "job_not_found"})
            return
        if res is None:
            self._send_json(200, {"ok": True, "completed": False, "result": None})
            return
        self._send_json(200, {"ok": True, "completed": True, "result": _result_dict(res)})

    def _handle_submit(self) -> None:
        policy = self._require_auth("submit")
        if policy is None or (body := self._read_json()) is None:
            return
        prog = str(body.get("program") or "")
        rc = str(body.get("resource_class") or "")
        if not policy.allows_program(prog) or not policy.allows_resource(rc):
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return
        try:
            rec = self.server.queue.submit_job(
                program=body.get("program"),  # type: ignore[arg-type]
                work_id=body.get("work_id"),  # type: ignore[arg-type]
                revision=body.get("revision"),  # type: ignore[arg-type]
                resource_class=body.get("resource_class"),  # type: ignore[arg-type]
                payload_ref=body.get("payload_ref"),  # type: ignore[arg-type]
                payload_sha256=body.get("payload_sha256"),  # type: ignore[arg-type]
                max_attempts=body.get("max_attempts", 3),  # type: ignore[arg-type]
                dedup_key=body.get("dedup_key"),
            )
        except ConflictingJobInputError:
            self._send_json(409, {"ok": False, "error": "conflicting_job_input"})
            return
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        self._send_json(201 if rec.created else 200, {"ok": True, "created": rec.created, "job": _record_dict(rec)})

    def _handle_claim(self) -> None:
        policy = self._require_auth("claim")
        if policy is None or (body := self._read_json()) is None:
            return
        rc = str(body.get("resource_class") or "").strip()
        if not rc:
            self._send_json(400, {"ok": False, "error": "invalid_resource_class"})
            return
        if not policy.allows_resource(rc):
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return
        worker_id = str(body.get("worker_id") or policy.principal).strip()
        try:
            wait_s = _parse_bounded_wait(body.get("wait_s", 0.0), self.server.max_wait_s)
            lease_s = validate_positive_seconds("lease_s", body.get("lease_s", 120.0))
            lease = self.server.queue.claim_job(
                rc, worker_id, lease_s=lease_s, wait_s=wait_s,
                stop_event=self.server.stop_event, lifecycle_hook=self.server.lifecycle_hook,
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        if lease is None:
            self._send_json(200, {"ok": True, "claimed": False, "lease": None})
            return
        self._send_json(200, {"ok": True, "claimed": True, "lease": _claim_dict(lease)})

    def _handle_lease_action(self, job_id: str, action: str) -> None:
        policy = self._require_auth("claim")
        if policy is None or (body := self._read_json()) is None:
            return
        if self._load_authorized_job(policy, job_id) is None:
            return
        claim_token = str(body.get("claim_token") or "")
        try:
            if action == "heartbeat":
                hb = self.server.queue.heartbeat_job(job_id, claim_token, lease_s=body.get("lease_s", 120.0))
                self._send_json(200, {"ok": True, "heartbeat": _heartbeat_dict(hb)})
            elif action == "release":
                rec = self.server.queue.release_job(
                    job_id, claim_token,
                    retry_delay_s=body.get("retry_delay_s", 0.0), error_detail=body.get("error_detail"),
                )
                self._send_json(200, {"ok": True, "job": _record_dict(rec)})
            else:
                res = self.server.queue.complete_job(
                    job_id, claim_token,
                    outcome=body.get("outcome"),  # type: ignore[arg-type]
                    result_ref=body.get("result_ref"),
                    result_sha256=body.get("result_sha256"),
                    error_detail=body.get("error_detail"),
                )
                self._send_json(200, {"ok": True, "result": _result_dict(res)})
        except LeaseFenceError:
            self._send_json(409, {"ok": False, "error": "lease_fenced"})
        except JobNotFoundError:
            self._send_json(404, {"ok": False, "error": "job_not_found"})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})


def create_event_queue_server(
    queue: SharedEventQueue,
    token_policies: Mapping[str, TokenPolicy],
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    max_wait_s: float = DEFAULT_MAX_WAIT_S,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    allow_non_loopback: bool = False,
    lifecycle_hook: Callable[[str, dict[str, Any]], None] | None = None,
) -> EventQueueHTTPServer:
    """Create a loopback-bound authenticated HTTP long-poll server for SharedEventQueue."""
    return EventQueueHTTPServer(
        (host, port), queue, token_policies,
        max_wait_s=max_wait_s, max_body_bytes=max_body_bytes,
        allow_non_loopback=allow_non_loopback, lifecycle_hook=lifecycle_hook,
    )
