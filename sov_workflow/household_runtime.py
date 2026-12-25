"""OP0: Isolated durable household execution primitives built on SOV-Workflow DBOS."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HOUSEHOLD_QUEUE_NAME = "household_operator"
DEFAULT_HOUSEHOLD_SCHEMA = "dbos_household_operator"
FACTORY_RESERVED_SCHEMAS = frozenset({
    "dbos_qa", "dbos_sov_qa", "dbos_factory", "dbos_sov_control", "dbos_sov_agile", "public",
})
FACTORY_RESERVED_SCHEMA_PREFIXES = ("wf_qa_", "dbos_qa", "dbos_sov_", "dbos_factory")
FACTORY_RESERVED_QUEUES = frozenset({"qa_sprints", "council_models", "callable_roles"})
FACTORY_RESERVED_QUEUE_PREFIXES = ("qa_sprints", "council_models", "callable_roles")
ALLOWED_OCCURRENCE_KINDS = frozenset({"reminder", "sync"})
_SCHEMA_NAME_ALLOWED = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_schema_name_local(schema: str) -> str:
    clean = str(schema or "").strip()
    if not clean or clean[0].isdigit() or any(c not in _SCHEMA_NAME_ALLOWED for c in clean) or len(clean) > 63:
        raise ValueError(f"invalid_schema_name:{schema!r}")
    return clean


def _parse_utc(raw: str) -> datetime:
    text = str(raw or "").strip()
    norm = text[:-1] + "+00:00" if text.endswith("Z") else text
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        raise ValueError(f"naive_timestamp:{text!r}")
    return dt.astimezone(UTC)


def validate_household_isolation(schema: str, queue_name: str) -> tuple[str, str]:
    """Fail closed if household execution attempts to share a factory schema or queue."""
    clean_schema = _validate_schema_name_local(schema)
    clean_queue = str(queue_name or "").strip()
    if clean_schema in FACTORY_RESERVED_SCHEMAS or clean_schema.startswith(FACTORY_RESERVED_SCHEMA_PREFIXES):
        raise ValueError(f"household_schema_collides_with_factory:{clean_schema}")
    if not clean_queue or clean_queue in FACTORY_RESERVED_QUEUES or clean_queue.startswith(FACTORY_RESERVED_QUEUE_PREFIXES):
        raise ValueError(f"household_queue_invalid_or_shared:{clean_queue!r}")
    return clean_schema, clean_queue


def make_effect_id(occurrence_id: str, kind: str, source_revision: str) -> str:
    """Deterministic idempotency key for one expected occurrence revision."""
    raw = f"{occurrence_id}|{kind}|{source_revision}".encode()
    return hashlib.sha256(raw).hexdigest()[:24]


@dataclass
class ExpectedOccurrence:
    """One scheduled household occurrence tracked independently of worker restarts."""

    occurrence_id: str
    kind: str
    due_at: str
    source_revision: str
    status: str = "expected"
    effect_id: str = ""
    attempt_count: int = 0
    receipt_at: str = ""
    runtime_version: str = "1"
    reconciled_after_upgrade: bool = False
    meta: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.occurrence_id.strip():
            raise ValueError("missing_occurrence_id")
        if self.kind not in ALLOWED_OCCURRENCE_KINDS:
            raise ValueError(f"invalid_occurrence_kind:{self.kind!r}")
        _parse_utc(self.due_at)
        if not str(self.source_revision).strip():
            raise ValueError("missing_source_revision")
        if not self.effect_id:
            self.effect_id = make_effect_id(self.occurrence_id, self.kind, self.source_revision)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class FileHouseholdStore:
    """Crash-safe atomic-file durable state store for isolated synthetic execution and host integration."""

    def __init__(self, state_dir: Path, *, schema: str = DEFAULT_HOUSEHOLD_SCHEMA, queue_name: str = HOUSEHOLD_QUEUE_NAME) -> None:
        self.schema, self.queue_name = validate_household_isolation(schema, queue_name)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "household_state.json"
        self.receipts_file = self.state_dir / "effect_receipts.json"
        self.health_file = self.state_dir / "health_redacted.json"
        self.lock_file = self.state_dir / ".household.lock"

    @contextmanager
    def state_lock(self) -> Iterator[None]:
        """Serialize read-modify-write across threads and processes (never held across callbacks)."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_file.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def load_state(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {"schema": self.schema, "queue_name": self.queue_name, "runtime_version": "1", "occurrences": {}, "deduplicated_count": 0, "reconciled_count": 0, "last_heartbeat_at": ""}
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def save_state(self, state: dict[str, Any]) -> None:
        _atomic_write_json(self.state_file, state)

    def load_receipts(self) -> dict[str, dict[str, Any]]:
        if not self.receipts_file.is_file():
            return {}
        return json.loads(self.receipts_file.read_text(encoding="utf-8"))

    def persist_receipt(self, effect_id: str, occurrence_id: str, kind: str, *, recorded_at: str) -> dict[str, Any]:
        receipts = self.load_receipts()
        if effect_id not in receipts:
            receipts[effect_id] = {"effect_id": effect_id, "occurrence_id": occurrence_id, "kind": kind, "recorded_at": recorded_at}
            _atomic_write_json(self.receipts_file, receipts)
            fd = os.open(str(self.state_dir), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return receipts[effect_id]

    def write_health(self, health: dict[str, Any]) -> None:
        _atomic_write_json(self.health_file, health)


class FileIdempotentInbox:
    """Persisted idempotent destination/inbox keyed by effect_id (at-most-once observable effect)."""

    def __init__(self, inbox_file: Path) -> None:
        self.inbox_file = Path(inbox_file)

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.inbox_file.is_file():
            return {}
        return json.loads(self.inbox_file.read_text(encoding="utf-8"))

    def has_delivered(self, effect_id: str) -> bool:
        return effect_id in self.load()

    def deliver(self, effect_id: str, payload: dict[str, Any]) -> bool:
        """Record effect_id exactly once; returns True only on first observable delivery."""
        rows = self.load()
        if effect_id in rows:
            return False
        rows[effect_id] = dict(payload)
        _atomic_write_json(self.inbox_file, rows)
        return True


def register_expected_occurrence(store: FileHouseholdStore, occ: ExpectedOccurrence) -> dict[str, Any]:
    """Durably record an expected occurrence (idempotent on occurrence_id + source_revision)."""
    with store.state_lock():
        state = store.load_state()
        existing = state["occurrences"].get(occ.occurrence_id)
        if existing and existing.get("source_revision") == occ.source_revision:
            return dict(existing)
        rec = asdict(occ)
        state["occurrences"][occ.occurrence_id] = rec
        store.save_state(state)
        return rec


def _reconcile_one_occurrence(
    oid: str, rec: dict[str, Any], *, now_dt: datetime, runtime_version: str,
    upgraded: bool, receipts: dict[str, dict[str, Any]],
    reconcile_effect_fn: Callable[[str], str] | None,
) -> str:
    if rec.get("status") == "completed":
        return ""
    eid = str(rec.get("effect_id") or "")
    if eid in receipts:
        rec["status"] = "completed"
        rec["receipt_at"] = str(receipts[eid]["recorded_at"])
        rec["reconciled_after_upgrade"] = bool(rec.get("reconciled_after_upgrade") or upgraded)
        return "completed_from_receipt"
    if rec.get("status") in ("running", "reconciliation_hold"):
        outcome = reconcile_effect_fn(eid) if reconcile_effect_fn is not None else "unknown"
        if outcome == "delivered":
            rec["status"] = "completed"
            rec["reconciled_after_upgrade"] = bool(rec.get("reconciled_after_upgrade") or upgraded)
            return "completed_from_reconcile"
        if outcome != "not_delivered":
            rec["status"] = "reconciliation_hold"
            return "held_unknown_effect"
    if _parse_utc(str(rec["due_at"])) <= now_dt:
        rec["status"] = "queued"
        rec["runtime_version"] = str(runtime_version)
        rec["reconciled_after_upgrade"] = bool(rec.get("reconciled_after_upgrade") or upgraded)
        return "requeued"
    if upgraded:
        rec["runtime_version"] = str(runtime_version)
        rec["reconciled_after_upgrade"] = True
        return "upgraded"
    return ""


def _mutate_reconcile_entry(
    cur: dict[str, Any], act: str, *, receipt: dict[str, Any] | None,
    runtime_version: str, upgraded: bool,
) -> int:
    if act in ("completed_from_receipt", "completed_from_reconcile"):
        cur["status"] = "completed"
        if receipt:
            cur["receipt_at"] = str(receipt["recorded_at"])
        cur["reconciled_after_upgrade"] = bool(cur.get("reconciled_after_upgrade") or upgraded)
        return 1
    if act == "held_unknown_effect":
        cur["status"] = "reconciliation_hold"
        return 1
    if act == "requeued":
        cur["status"] = "queued"
        cur["runtime_version"] = str(runtime_version)
        cur["reconciled_after_upgrade"] = bool(cur.get("reconciled_after_upgrade") or upgraded)
        return 1
    if act == "upgraded" or upgraded:
        cur["runtime_version"] = str(runtime_version)
        cur["reconciled_after_upgrade"] = True
    return 0


def _apply_reconcile_outcome(
    store: FileHouseholdStore, oid: str, expected_eid: str, act: str, *,
    now_dt: datetime, runtime_version: str, upgraded: bool,
) -> bool:
    """Apply a single reconciled transition under state_lock only if effect_id still matches."""
    if act == "completed_from_reconcile":
        rec_snap = store.load_state()["occurrences"].get(oid) or {}
        if rec_snap.get("effect_id") != expected_eid:
            return False
        store.persist_receipt(expected_eid, oid, str(rec_snap.get("kind") or "reminder"), recorded_at=now_dt.isoformat())
    with store.state_lock():
        fresh = store.load_state()
        cur = fresh["occurrences"].get(oid)
        if not cur or cur.get("effect_id") != expected_eid:
            return False
        receipt = store.load_receipts().get(expected_eid)
        delta = _mutate_reconcile_entry(cur, act, receipt=receipt, runtime_version=runtime_version, upgraded=upgraded)
        fresh["reconciled_count"] = int(fresh.get("reconciled_count") or 0) + delta
        store.save_state(fresh)
    return True


def reconcile_overdue_jobs(
    store: FileHouseholdStore,
    *,
    now_utc: str,
    runtime_version: str,
    reconcile_effect_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Reconcile overdue or interrupted jobs without locking across callbacks or clobbering new revisions."""
    now_dt = _parse_utc(now_utc)
    snap = store.load_state()
    receipts = store.load_receipts()
    upgraded = str(snap.get("runtime_version") or "1") != str(runtime_version)
    completed_from_receipt: list[str] = []
    held_unknown: list[str] = []
    requeued: list[str] = []
    for oid, rec in list(snap["occurrences"].items()):
        eid = str(rec.get("effect_id") or "")
        act = _reconcile_one_occurrence(
            oid, dict(rec), now_dt=now_dt, runtime_version=runtime_version,
            upgraded=upgraded, receipts=receipts, reconcile_effect_fn=reconcile_effect_fn,
        )
        if not act:
            continue
        if not _apply_reconcile_outcome(store, oid, eid, act, now_dt=now_dt, runtime_version=runtime_version, upgraded=upgraded):
            continue
        if act in ("completed_from_receipt", "completed_from_reconcile"):
            completed_from_receipt.append(oid)
        elif act == "held_unknown_effect":
            held_unknown.append(oid)
        elif act == "requeued":
            requeued.append(oid)
    with store.state_lock():
        fresh = store.load_state()
        fresh["runtime_version"] = str(runtime_version)
        fresh["last_heartbeat_at"] = now_dt.isoformat()
        store.save_state(fresh)
    return {
        "upgraded": upgraded,
        "completed_from_receipt": completed_from_receipt,
        "held_unknown_effect": held_unknown,
        "requeued": requeued,
    }


def _check_interrupted_effect(
    eid: str, rec: dict[str, Any], *,
    inbox: FileIdempotentInbox | None,
    reconcile_effect_fn: Callable[[str], str] | None,
) -> str:
    if inbox is not None and inbox.has_delivered(eid):
        return "delivered"
    if reconcile_effect_fn is not None:
        return reconcile_effect_fn(eid)
    return "unknown" if rec.get("status") in ("running", "reconciliation_hold") else "not_delivered"


def _merge_occurrence_update(
    store: FileHouseholdStore, occurrence_id: str, expected_effect_id: str,
    updates: dict[str, Any], *, heartbeat_at: str, inc_dedup: bool = False,
) -> bool:
    """Locked read-modify-write updating occurrence_id ONLY if its effect_id still matches expected_effect_id."""
    with store.state_lock():
        fresh = store.load_state()
        cur = fresh["occurrences"].get(occurrence_id)
        updated = False
        if isinstance(cur, dict) and cur.get("effect_id") == expected_effect_id:
            fresh["occurrences"][occurrence_id] = {**cur, **updates}
            updated = True
        if inc_dedup:
            fresh["deduplicated_count"] = int(fresh.get("deduplicated_count") or 0) + 1
        fresh["last_heartbeat_at"] = heartbeat_at
        store.save_state(fresh)
        return updated


def _finalize_from_receipt(
    store: FileHouseholdStore, rec: dict[str, Any],
    eid: str, occurrence_id: str, ts: str, *, persist: bool,
) -> dict[str, Any]:
    receipt = store.persist_receipt(eid, occurrence_id, str(rec["kind"]), recorded_at=ts) if persist else store.load_receipts()[eid]
    _merge_occurrence_update(
        store, occurrence_id, eid,
        {"status": "completed", "receipt_at": str(receipt["recorded_at"])},
        heartbeat_at=ts, inc_dedup=True,
    )
    return {"ok": True, "deduplicated": True, "effect_id": eid, "occurrence_id": occurrence_id}


def execute_occurrence(
    store: FileHouseholdStore,
    occurrence_id: str,
    *,
    effect_fn: Callable[[dict[str, Any]], Any] | None = None,
    inbox: FileIdempotentInbox | None = None,
    reconcile_effect_fn: Callable[[str], str] | None = None,
    now_utc: str | None = None,
    simulate_crash_before_receipt: bool = False,
    simulate_crash_after_receipt: bool = False,
) -> dict[str, Any]:
    """Execute one occurrence with idempotent inbox/receipt dedup; holds unknown interrupted effects."""
    ts = now_utc or _utc_now_iso()
    rec = store.load_state()["occurrences"].get(occurrence_id)
    if rec is None:
        raise KeyError(f"unknown_occurrence:{occurrence_id}")
    eid = str(rec["effect_id"])
    if eid in store.load_receipts():
        return _finalize_from_receipt(store, rec, eid, occurrence_id, ts, persist=False)
    prior_outcome = _check_interrupted_effect(eid, rec, inbox=inbox, reconcile_effect_fn=reconcile_effect_fn)
    if prior_outcome == "delivered":
        return _finalize_from_receipt(store, rec, eid, occurrence_id, ts, persist=True)
    if prior_outcome != "not_delivered":
        _merge_occurrence_update(store, occurrence_id, eid, {"status": "reconciliation_hold"}, heartbeat_at=ts)
        return {"ok": False, "reason": "reconciliation_hold", "deduplicated": False, "effect_id": eid, "occurrence_id": occurrence_id}
    next_attempt = int(rec.get("attempt_count") or 0) + 1
    _merge_occurrence_update(store, occurrence_id, eid, {"status": "running", "attempt_count": next_attempt}, heartbeat_at=ts)
    payload = {"occurrence_id": occurrence_id, "kind": rec["kind"], "source_revision": rec["source_revision"], "effect_id": eid}
    already_delivered = inbox is not None and inbox.has_delivered(eid)
    if not already_delivered:
        if effect_fn is not None:
            effect_fn(payload)
        if inbox is not None:
            inbox.deliver(eid, payload)
    if simulate_crash_before_receipt:
        raise RuntimeError("simulated_crash_before_receipt")
    receipt = store.persist_receipt(eid, occurrence_id, str(rec["kind"]), recorded_at=ts)
    if simulate_crash_after_receipt:
        raise RuntimeError("simulated_crash_after_receipt")
    _merge_occurrence_update(
        store, occurrence_id, eid,
        {"status": "completed", "receipt_at": str(receipt["recorded_at"])},
        heartbeat_at=ts,
    )
    return {"ok": True, "deduplicated": already_delivered, "effect_id": eid, "occurrence_id": occurrence_id}


def build_redacted_health(store: FileHouseholdStore, *, now_utc: str) -> dict[str, Any]:
    """Emit redacted operational counts only — zero occurrence payloads or household content."""
    now_dt = _parse_utc(now_utc)
    state = store.load_state()
    occs = list((state.get("occurrences") or {}).values())
    counts = {"expected": 0, "queued": 0, "running": 0, "completed": 0, "overdue": 0}
    for rec in occs:
        st = str(rec.get("status") or "expected")
        if st in counts:
            counts[st] += 1
        if st != "completed" and _parse_utc(str(rec["due_at"])) <= now_dt:
            counts["overdue"] += 1
    health = {
        "ok": counts["overdue"] == 0,
        "schema": state["schema"],
        "queue_name": state["queue_name"],
        "runtime_version": str(state.get("runtime_version") or "1"),
        "last_heartbeat_at": str(state.get("last_heartbeat_at") or ""),
        "expected_count": len(occs),
        "queued_count": counts["queued"],
        "running_count": counts["running"],
        "completed_count": counts["completed"],
        "overdue_count": counts["overdue"],
        "deduplicated_count": int(state.get("deduplicated_count") or 0),
        "reconciled_count": int(state.get("reconciled_count") or 0),
    }
    store.write_health(health)
    return health


def _load_detector_inputs(state_dir: Path, now_utc: str) -> tuple[dict[str, Any], dict[str, Any], datetime, str | None]:
    state_path = state_dir / "household_state.json"
    receipts_path = state_dir / "effect_receipts.json"
    if not state_path.is_file():
        return {}, {}, datetime.now(UTC), "snapshot_missing"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        receipts = json.loads(receipts_path.read_text(encoding="utf-8")) if receipts_path.is_file() else {}
        return state, receipts, _parse_utc(now_utc), None
    except (OSError, ValueError):
        return {}, {}, datetime.now(UTC), "snapshot_invalid"


def _collect_missed(occs: dict[str, Any], receipts: dict[str, Any], now_dt: datetime, grace_s: float) -> list[dict[str, Any]]:
    missed: list[dict[str, Any]] = []
    for oid, rec in occs.items():
        if rec.get("status") == "completed" or str(rec.get("effect_id") or "") in receipts:
            continue
        overdue_s = (now_dt - _parse_utc(str(rec["due_at"]))).total_seconds()
        if overdue_s > grace_s:
            missed.append({"occurrence_id": oid, "kind": str(rec.get("kind") or ""), "due_at": str(rec["due_at"]), "overdue_s": round(overdue_s, 1)})
    return missed


def detect_missed_runs(
    state_dir: Path,
    *,
    now_utc: str,
    grace_s: float = 300.0,
    heartbeat_max_age_s: float = 900.0,
) -> dict[str, Any]:
    """Independent missed-run detector reading persisted files outside the worker process."""
    state, receipts, now_dt, err = _load_detector_inputs(Path(state_dir), now_utc)
    if err is not None:
        return {"ok": False, "reason": err, "worker_heartbeat_stale": True, "missed_occurrences": []}
    hb_raw = str(state.get("last_heartbeat_at") or "").strip()
    hb_stale = (not hb_raw) or ((now_dt - _parse_utc(hb_raw)).total_seconds() > heartbeat_max_age_s)
    missed = _collect_missed(state.get("occurrences") or {}, receipts, now_dt, grace_s)
    healthy = (not hb_stale) and (not missed)
    return {"ok": healthy, "reason": "ok" if healthy else "missed_or_stale", "worker_heartbeat_stale": hb_stale, "missed_occurrences": missed}


def launch_household_dbos(
    *,
    dsn: str | None = None,
    dsn_file: str | Path | None = None,
    schema: str = DEFAULT_HOUSEHOLD_SCHEMA,
    queue_name: str = HOUSEHOLD_QUEUE_NAME,
    app_version: str = "household-v1",
    concurrency: int = 1,
):
    """Launch isolated household DBOSRuntime + dedicated queue (never shares factory schemas/queues)."""
    from .runtime import launch_service_dbos, make_queue

    clean_schema, clean_queue = validate_household_isolation(schema, queue_name)
    rt = launch_service_dbos(
        "household-operator",
        dsn=dsn,
        dsn_file=dsn_file,
        schema=clean_schema,
        app_version=app_version,
    )
    queue = make_queue(clean_queue, partition_concurrency=1, global_concurrency=max(1, int(concurrency)))
    return rt, queue
