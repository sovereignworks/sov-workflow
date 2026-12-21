from collections.abc import Sequence


def attention(rows: Sequence[dict], now: int) -> list[str]:
    """Return blocked or stale story IDs, oldest update first and then by ID."""
    seen = set()
    pending = []
    for row in rows:
        story_id, state, updated = row["id"], row["state"], row["updated"]
        if not isinstance(story_id, str) or story_id in seen:
            raise ValueError("story IDs must be unique strings")
        seen.add(story_id)
        if not isinstance(state, str):
            raise ValueError("state must be a string")
        if isinstance(updated, bool) or not isinstance(updated, int):
            raise ValueError("updated must be an integer timestamp")
        if updated > now:
            raise ValueError("updated cannot be in the future")
        if state != "verified" and (state == "blocked" or now - updated >= 600):
            pending.append((updated, story_id))

    return [story_id for _, story_id in sorted(pending)]
