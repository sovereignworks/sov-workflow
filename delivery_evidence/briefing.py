from collections.abc import Sequence


def _is_ready(brief: dict) -> bool:
    ids = brief.get("evidence_ids")
    return (
        brief.get("state") == "ready"
        and isinstance(ids, list)
        and bool(ids)
        and all(isinstance(item, str) and item.strip() for item in ids)
    )


def briefing(expected: Sequence[str], briefs: Sequence[dict]) -> list[str]:
    """Return expected dates without exactly one valid, ready brief, in input order."""
    covered = dict.fromkeys(expected, False)
    seen = set()
    for brief in briefs:
        date = brief["date"]
        if date in covered:
            covered[date] = date not in seen and _is_ready(brief)
            seen.add(date)
    return [date for date, ready in covered.items() if not ready]
