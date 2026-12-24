"""Read messages by recipient and explicit message IDs."""

import re
import sqlite3
from collections.abc import Sequence

_ID = re.compile(r"[0-9a-f]{12}")
_MAX_IDS = 200


def _validate_ids(ids: Sequence[str]) -> None:
    if not isinstance(ids, Sequence) or not 1 <= len(ids) <= _MAX_IDS:
        raise ValueError("Invalid message IDs")
    if any(not isinstance(value, str) or not _ID.fullmatch(value) for value in ids):
        raise ValueError("Invalid message IDs")


def parse_ids(text: str) -> tuple[str, ...]:
    """Validate comma-separated IDs and preserve their first occurrence."""
    if not isinstance(text, str):
        raise ValueError("Invalid message IDs")
    ids = tuple(dict.fromkeys(text.split(",")))
    _validate_ids(ids)
    return ids


def select_by_ids(
    connection: sqlite3.Connection, role: str, ids: Sequence[str], state: str = "all", kind: str | None = None
) -> list[dict]:
    """Return requested messages addressed to role in chronological order."""
    _validate_ids(ids)
    if state not in ("all", "unread", "acked"):
        raise ValueError("Invalid message state")

    placeholders = ",".join("?" for _ in ids)
    query = f"""
        SELECT id, frm AS "from", rcpt AS "to", ts, summary, body, reply_to, state, kind
        FROM msg
        WHERE rcpt = ? AND id IN ({placeholders})
    """
    params = [role, *ids]
    if state != "all":
        query += " AND state = ?"
        params.append(state)
    if kind is not None:
        query += " AND kind = ?"
        params.append(kind)

    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    cursor.execute(query + " ORDER BY ts, id", params)
    return [dict(row) for row in cursor]
