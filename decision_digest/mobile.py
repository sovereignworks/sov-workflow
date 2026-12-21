import re


def _plain(value: str) -> str:
    text = " ".join(value.split())
    return re.sub(r"\b(?:[a-z][a-z0-9+.-]*://\S+|auto[-_ ]?accept\w*)", "[removed]", text, flags=re.I)


def render_text(pairs: list[tuple[dict, int]], *, rejected_count: int = 0) -> str:
    """Render the longest whole-item prefix under 1024 UTF-8 bytes."""
    total = len(pairs)
    warning = f"Not shown: {rejected_count} (unrecognized)" if rejected_count > 0 else ""
    if not total:
        return warning or "No decisions pending"

    lines = [f"Pending {total}"]
    if warning:
        lines.insert(0, warning)
    size = len("\n".join(lines).encode("utf-8"))
    for index, (request, age) in enumerate(pairs, start=1):
        request_id, kind, owner, question, default = (
            _plain(request[key]) for key in ("id", "kind", "owner", "question", "default")
        )
        line = f"{request_id} | {kind} | {owner} | {age}m | {question} | Suggested: {default}"
        remaining = total - index
        footer = f"\n+{remaining} more" if remaining else ""
        size += 1 + len(line.encode("utf-8"))
        if size + len(footer) >= 1024:
            lines.append(f"+{remaining + 1} more")
            break
        lines.append(line)
    return "\n".join(lines)
