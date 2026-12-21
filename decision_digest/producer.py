import re
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from .intake import KIND_ORDER

_NEW_YORK = ZoneInfo("America/New_York")
_HOLD = "Hold for Mark"


def _source(source: object, now: int) -> tuple[int, list]:
    if not isinstance(source, dict) or source.get("complete") is not True:
        raise ValueError
    fetched = source.get("fetched")
    if type(fetched) is not int or fetched < 0 or not 0 <= now - fetched <= 900:
        raise ValueError
    if not isinstance(source.get("items"), list):
        raise ValueError
    return fetched, source["items"]


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _required(record: dict, field: str) -> str:
    if not _nonempty(record.get(field)):
        raise ValueError
    return record[field]


def _labels(flags: object) -> tuple[str | None, str]:
    if not isinstance(flags, list):
        raise ValueError
    kinds, defaults = set(), set()
    for flag in flags:
        if not isinstance(flag, str):
            raise ValueError
        if flag.startswith("kind:"):
            kinds.add(flag[5:].strip())
        elif flag.startswith("default:"):
            defaults.add(flag[8:].strip())
    if "" in defaults or len(defaults) > 1:
        raise ValueError
    return (kinds.pop() if len(kinds) == 1 else None, defaults.pop() if defaults else _HOLD)


def _pending(key: dict, source: str, owner: str, question: str, kind: object, default: str) -> dict:
    if kind not in KIND_ORDER:
        return {}  # Preserve the renderer's unrecognized count without exposing text.
    return key | {
        "state": "waiting-mark",
        "source": source,
        "owner": owner,
        "question": question,
        "kind": kind,
        "default": default,
    }


def _board_event(node: str, event: object, rows: list, resolved: list) -> None:
    if not isinstance(event, dict):
        raise ValueError
    event_id = _required(event, "id")
    owner = _required(event, "owner")
    question = event.get("next step")
    if not _nonempty(question):
        question = _required(event, "item")
    updated = _required(event, "updated")
    day = date.fromisoformat(updated)
    if day.isoformat() != updated:
        raise ValueError
    timestamp = int(datetime.combine(day, time.min, _NEW_YORK).timestamp())
    key = {"id": f"board:{node}/{event_id}", "updated": timestamp}
    kind, default = _labels(event.get("flags", []))
    status = event.get("status")
    if status == "waiting-mark":
        rows.append(_pending(key, "board", owner, question.strip(), kind, default))
    elif status in ("done", "dropped"):
        resolved.append(key)
    elif status not in ("todo", "doing", "blocked"):
        raise ValueError


def _board_records(areas: list, rows: list, resolved: list) -> None:
    for area in areas:
        if not isinstance(area, dict) or not isinstance(area.get("items"), list):
            raise ValueError
        node = _required(area, "node")
        for event in area["items"]:
            _board_event(node, event, rows, resolved)


def _inbox_timestamp(value: str) -> int:
    # fromisoformat accepts arbitrary separators and normalizes invalid offset minutes.
    if not re.search(r"[Tt ][0-9:.,]+(?:Z|[+-][0-9]{2}(?::?[0-5][0-9])?)\Z", value):
        raise ValueError
    updated = datetime.fromisoformat(value)
    if updated.tzinfo is None:
        raise ValueError
    return int(updated.timestamp())


def _inbox_records(handoffs: list, rows: list, resolved: list) -> None:
    for handoff in handoffs:
        if not isinstance(handoff, dict):
            raise ValueError
        if handoff.get("needs_human_approval") is not True:
            continue
        handoff_id = _required(handoff, "id")
        sender = _required(handoff, "sender_id")
        topic = _required(handoff, "topic")
        key = {"id": f"inbox:{handoff_id}", "updated": _inbox_timestamp(_required(handoff, "updated_at"))}
        status = handoff.get("status")
        if status == "open":
            rows.append(_pending(key, "inbox", sender, topic, handoff.get("kind"), _HOLD))
        elif status == "replied":
            resolved.append(key)
        else:
            raise ValueError


def build_snapshot(board: object, inbox: object, now: int) -> dict | None:
    """Project complete, fresh sources or discard the entire snapshot on invalid data."""
    if type(now) is not int or now < 0:
        return None
    rows, resolved = [], []
    try:
        board_time, areas = _source(board, now)
        inbox_time, handoffs = _source(inbox, now)
        _board_records(areas, rows, resolved)
        _inbox_records(handoffs, rows, resolved)
    except (ValueError, OverflowError):
        return None
    return {
        "schema_version": 1,
        "generated": min(board_time, inbox_time),
        "rows": rows,
        "resolved": resolved,
    }
