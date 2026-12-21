def _priority(request: dict) -> tuple[int, bool]:
    return request["updated"], request["source"] == "board"


def _latest_requests(requests: list[dict]) -> dict[str, dict]:
    latest = {}
    for request in requests:
        request_id = request["id"]
        current = latest.get(request_id)
        if current is None or _priority(request) > _priority(current):
            latest[request_id] = request
    return latest


def reconcile(requests: list[dict], resolved: list[object]) -> list[dict]:
    """Return the latest pending requests by ID. Pass only trusted decisions in resolved."""
    pending = _latest_requests(requests)
    for decision in resolved:
        if not isinstance(decision, dict):
            continue
        request_id = decision.get("id")
        updated = decision.get("updated")
        if not isinstance(request_id, str) or not request_id.strip():
            continue
        if isinstance(updated, bool) or not isinstance(updated, int) or updated < 0:
            continue
        current = pending.get(request_id)
        if current is not None and updated >= current["updated"]:
            del pending[request_id]

    return [pending[key].copy() for key in sorted(pending)]
