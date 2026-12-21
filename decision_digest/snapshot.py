from .view import digest_html

_UNAVAILABLE = (
    '<!DOCTYPE html>\n<html lang="en"><head>\n'
    '<meta charset="UTF-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>Decision digest</title>\n"
    "</head><body><pre>Decisions unavailable</pre></body></html>"
)


def render_snapshot(snapshot: object, now: int) -> str:
    """Render a trusted snapshot only when it is at most 15 minutes old."""
    if not isinstance(snapshot, dict) or snapshot.keys() != {"generated", "rows", "resolved"}:
        return _UNAVAILABLE

    generated = snapshot["generated"]
    if type(now) is not int or type(generated) is not int or generated < 0:
        return _UNAVAILABLE
    if not 0 <= now - generated <= 900:
        return _UNAVAILABLE

    rows, resolved = snapshot["rows"], snapshot["resolved"]
    if not isinstance(rows, list) or not isinstance(resolved, list):
        return _UNAVAILABLE
    return digest_html(rows, resolved, now)
