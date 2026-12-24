from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .view import digest_html

_LIFETIME = 900
_NEW_YORK = ZoneInfo("America/New_York")
_WEEKDAYS = "Mon Tue Wed Thu Fri Sat Sun".split()
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()

_UNAVAILABLE = (
    '<!DOCTYPE html>\n<html lang="en"><head>\n'
    '<meta charset="UTF-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>Decision digest</title>\n"
    "</head><body><pre>Decisions unavailable</pre></body></html>"
)


def _local_time(value: datetime, *, include_date: bool) -> str:
    period = "AM" if value.hour < 12 else "PM"
    text = f"{value.hour % 12 or 12}:{value.minute:02}:{value.second:02} {period} {value.tzname()}"
    if include_date:
        text += f", {_WEEKDAYS[value.weekday()]} {_MONTHS[value.month - 1]} {value.day}"
    return text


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
        or not 0 <= now - generated <= _LIFETIME
        or not isinstance(rows, list)
        or not isinstance(resolved, list)
    ):
        return _UNAVAILABLE

    try:
        utc = datetime.fromtimestamp(generated, UTC)
        checked = utc.astimezone(_NEW_YORK)
        expires = datetime.fromtimestamp(generated + _LIFETIME, UTC).astimezone(_NEW_YORK)
    except (OverflowError, OSError, ValueError):
        return _UNAVAILABLE

    expiry = _local_time(expires, include_date=expires.date() != checked.date())
    header = (
        f"<div>Checked {_local_time(checked, include_date=True)} ({utc:%H:%M:%S} UTC)</div>"
        f"<div>Good until {expiry}. After that, reload.</div>"
    )
    return digest_html(rows, resolved, now).replace("<pre>", header + "<pre>", 1)
