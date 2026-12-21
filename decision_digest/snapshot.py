from .view import digest_html


_UNAVAILABLE = (
    '<!DOCTYPE html>\n<html lang="en"><head>\n'
    '<meta charset="UTF-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>Decision digest</title>\n"
    "</head><body><pre>Decisions unavailable</pre></body></html>"
)


def render_snapshot(snapshot: object, now: int) -> str:
    """Render a trusted snapshot only if it was generated in the last 900 seconds."""
    if not isinstance(snapshot, dict) or snapshot.keys() != {"generated", "rows", "resolved"}:
        return _UNAVAILABLE

    generated = snapshot["generated"]
    rows = snapshot["rows"]
    resolved = snapshot["resolved"]
    if (
        type(now) is not int
        or type(generated) is not int
        or generated < 0
        or not 0 <= now - generated <= 900
        or not isinstance(rows, list)
        or not isinstance(resolved, list)
    ):
        return _UNAVAILABLE

    return digest_html(rows, resolved, now)
