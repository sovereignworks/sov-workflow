def _project_request(row: dict) -> dict | None:
    source = row.get("source")
    state = row.get("state")
    kind = row.get("kind")
    if source not in ("inbox", "board") or state != "waiting-mark":
        return None
    if kind not in ("scope", "access", "spend", "production"):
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


def select_requests(rows: list[object]) -> list[dict]:
    """Return eligible requests in input order with only the public digest fields."""
    selected = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        request = _project_request(row)
        if request is not None:
            selected.append(request)
    return selected
