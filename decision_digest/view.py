import html

from .intake import select_requests
from .mobile import render_text
from .priority import prioritize
from .reconcile import reconcile


def digest_html(rows: list[object], resolved: list[object], now: int) -> str:
    """Return a self-contained, read-only HTML digest of pending requests."""
    pending = reconcile(select_requests(rows), resolved)
    text = render_text(prioritize(pending, now))
    return (
        '<!DOCTYPE html>\n<html lang="en"><head>\n'
        '<meta charset="UTF-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Decision digest</title>\n"
        "<style>pre { white-space: pre-wrap; overflow-wrap: anywhere; }</style>\n"
        f"</head><body><pre>{html.escape(text)}</pre></body></html>"
    )
