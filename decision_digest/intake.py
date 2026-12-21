KIND_ORDER = ("production", "access", "delete", "spend", "purchase", "scope", "design", "canon")


def _project_request(row: dict) -> dict | None:
    source = row.get("source")
    state = row.get("state")
    kind = row.get("kind")
    if source not in ("inbox", "board") or state != "waiting-mark":
        return None
    if kind not in KIND_ORDER:
        return None

    updated = row.get("updated")
    if isinstance(updated, bool) or not isinstance(updated, int) or updated < 0:
        return None

    request = {"source": source, "state": state, "kind": kind}
    for field in ("id", "owner", "question", "default"):
        value = row.get(field)
        if not isinstance(value, str) or not value.strip():
            return None
        request[field] = value.strip()
    request["updated"] = updated
    return request


def partition_requests(rows: list[object]) -> tuple[list[dict], int]:
    """Project eligible rows and count rejections before reconciliation."""
    selected = []
    rejected = 0
    for row in rows:
        request = _project_request(row) if isinstance(row, dict) else None
        if request is None:
            rejected += 1
        else:
            selected.append(request)
    return selected, rejected


def select_requests(rows: list[object]) -> list[dict]:
    """Return eligible requests in input order with only the public digest fields."""
    selected, _ = partition_requests(rows)
    return selected
