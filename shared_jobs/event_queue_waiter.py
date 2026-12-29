"""PostgreSQL 17 LISTEN-first blocking waiter with reconnect and deadline wakeups."""
from __future__ import annotations

import json
import select
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

_RECONNECT_BASE_S = 0.05
_RECONNECT_MAX_S = 1.0
_STOP_CHECK_SLICE_S = 0.1
_CONNECT_TIMEOUT_S = 5


def open_worker_conn(dsn: str) -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(dsn, autocommit=False, row_factory=dict_row, connect_timeout=_CONNECT_TIMEOUT_S)


def parse_hint(payload: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(payload)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _emit(hook: Callable[[str, dict[str, Any]], None] | None, event: str, data: dict[str, Any]) -> None:
    if hook is not None:
        hook(event, data)


def _close_quietly(conn: psycopg.Connection[Any] | None) -> None:
    if conn is not None:
        with suppress(OSError, psycopg.Error):
            conn.close()


def _open_listener(
    dsn: str,
    channel: str,
    hook: Callable[[str, dict[str, Any]], None] | None,
) -> psycopg.Connection[dict[str, Any]]:
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=_CONNECT_TIMEOUT_S)
    try:
        conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
    except Exception:
        _close_quietly(conn)
        raise
    _emit(hook, "listen_committed", {"channel": channel, "pid": conn.info.backend_pid})
    return conn


def _drain_relevant(conn: psycopg.Connection[Any], is_relevant: Callable[[str], bool]) -> bool:
    relevant = False
    for note in conn.notifies(timeout=0, stop_after=256):
        if is_relevant(note.payload):
            relevant = True
    if conn.closed or conn.broken:
        raise psycopg.OperationalError("listener_connection_closed")
    return relevant


def _wait_readable(fd: int, timeout_s: float, stop_event: threading.Event | None) -> bool:
    if timeout_s <= 0.0:
        return False
    if stop_event is None:
        readable, _, _ = select.select([fd], [], [], timeout_s)
        return bool(readable)
    end = time.monotonic() + timeout_s
    while not stop_event.is_set():
        rem = end - time.monotonic()
        if rem <= 0.0:
            return False
        readable, _, _ = select.select([fd], [], [], min(rem, _STOP_CHECK_SLICE_S))
        if readable:
            return True
    return False


def _sleep_backoff(delay_s: float, remaining_s: float, stop_event: threading.Event | None) -> None:
    pause = min(delay_s, max(0.0, remaining_s))
    if pause <= 0.0:
        return
    if stop_event is not None:
        stop_event.wait(pause)
    else:
        time.sleep(pause)


class _WaitSession:
    """Manages one blocking LISTEN + fresh-transaction recheck session."""

    def __init__(
        self,
        dsn: str,
        channel: str,
        is_relevant: Callable[[str], bool],
        stop_event: threading.Event | None,
        hook: Callable[[str, dict[str, Any]], None] | None,
    ) -> None:
        self._dsn = dsn
        self._channel = channel
        self._is_relevant = is_relevant
        self._stop_event = stop_event
        self._hook = hook
        self.listen_conn: psycopg.Connection[dict[str, Any]] | None = None
        self.work_conn: psycopg.Connection[dict[str, Any]] | None = None
        self.need_recheck = True
        self.next_deadline_mono: float | None = None
        self.backoff_s = _RECONNECT_BASE_S

    def close(self) -> None:
        _close_quietly(self.listen_conn)
        _close_quietly(self.work_conn)
        self.listen_conn = None
        self.work_conn = None

    def ensure_connected(self) -> None:
        if (
            self.listen_conn is not None
            and self.work_conn is not None
            and not self.listen_conn.closed
            and not self.work_conn.closed
        ):
            return
        self.close()
        # PostgreSQL 17 LISTEN rule: commit LISTEN first, then recheck durable rows.
        self.listen_conn = _open_listener(self._dsn, self._channel, self._hook)
        self.work_conn = open_worker_conn(self._dsn)
        self.need_recheck = True
        self.backoff_s = _RECONNECT_BASE_S

    def step_wait(self, remaining_s: float) -> None:
        assert self.listen_conn is not None
        if _drain_relevant(self.listen_conn, self._is_relevant):
            self.need_recheck = True
            return
        now = time.monotonic()
        sleep_s = (
            remaining_s
            if self.next_deadline_mono is None
            else min(remaining_s, max(0.0, self.next_deadline_mono - now))
        )
        if sleep_s <= 0.0:
            self.need_recheck = True
            return
        if not _wait_readable(self.listen_conn.fileno(), sleep_s, self._stop_event):
            self.need_recheck = True
            return
        if _drain_relevant(self.listen_conn, self._is_relevant) or (
            self.next_deadline_mono is not None and time.monotonic() >= self.next_deadline_mono
        ):
            self.need_recheck = True

    def recheck[T](
        self,
        try_acquire: Callable[[psycopg.Connection[dict[str, Any]]], tuple[T | None, float | None]],
    ) -> T | None:
        if not self.need_recheck:
            return None
        assert self.work_conn is not None
        with self.work_conn.transaction():
            item, next_s = try_acquire(self.work_conn)
        _emit(self._hook, "recheck_durable", {"found": item is not None, "next_deadline_s": next_s})
        self.next_deadline_mono = (time.monotonic() + next_s) if next_s is not None else None
        self.need_recheck = False
        return item

    def handle_disconnect(self, exc: Exception, deadline: float) -> bool:
        self.close()
        _emit(self._hook, "reconnect", {"channel": self._channel, "error": type(exc).__name__})
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return False
        _sleep_backoff(self.backoff_s, rem, self._stop_event)
        self.backoff_s = min(_RECONNECT_MAX_S, self.backoff_s * 2.0)
        return True


def blocking_wait[T](
    *,
    dsn: str,
    channel: str,
    wait_s: float,
    try_acquire: Callable[[psycopg.Connection[dict[str, Any]]], tuple[T | None, float | None]],
    is_relevant: Callable[[str], bool],
    stop_event: threading.Event | None,
    lifecycle_hook: Callable[[str, dict[str, Any]], None] | None,
) -> T | None:
    """Commit LISTEN first, recheck durable rows in a fresh transaction, then block without polling."""
    deadline = time.monotonic() + wait_s
    session = _WaitSession(dsn, channel, is_relevant, stop_event, lifecycle_hook)
    try:
        while stop_event is None or not stop_event.is_set():
            try:
                session.ensure_connected()
                item = session.recheck(try_acquire)
                if item is not None:
                    return item
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None
                session.step_wait(rem)
            except (psycopg.OperationalError, psycopg.InterfaceError, OSError) as exc:
                if not session.handle_disconnect(exc, deadline):
                    return None
        return None
    finally:
        session.close()
