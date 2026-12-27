from collections.abc import Iterable

_METRICS = ("elapsed_s", "calls", "rework", "interventions")


def _validate_attempt(row: dict) -> None:
    if not isinstance(row, dict):
        raise ValueError("each attempt must be a dict")
    if row.get("mode") not in ("fleet", "direct"):
        raise ValueError("mode must be fleet or direct")
    if not isinstance(row.get("verified"), bool):
        raise ValueError("verified must be a boolean")
    for field in _METRICS:
        value = row.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{field} must be a nonnegative integer")


def summarize(attempts: Iterable[dict]) -> dict[str, dict[str, int]]:
    """Total all attempts, including failures, in first-seen mode order."""
    result = {}
    for row in attempts:
        _validate_attempt(row)
        mode = row["mode"]
        if mode not in result:
            result[mode] = dict.fromkeys(("attempts", "verified", "failures", "unattended", *_METRICS), 0)
        totals = result[mode]
        for field in _METRICS:
            totals[field] += row[field]

        totals["attempts"] += 1
        if row["verified"]:
            totals["verified"] += 1
            if row["interventions"] == 0:
                totals["unattended"] += 1
        else:
            totals["failures"] += 1
    return result
