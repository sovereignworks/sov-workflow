"""Add gated, read-only advisory memory to an engineering author brief."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from .specialist_memory import build_gated_memory_context, render_gated_memory_block


def _receipt(bundle: Mapping[str, Any], brief: str, appended_chars: int, base_trimmed: bool) -> dict[str, Any]:
    """Project only revision identifiers and outcomes into telemetry."""
    excluded = [
        {"memory_id": item["memory_id"], "reason": item["reason"]}
        for item in bundle["excluded"]
    ]
    return {
        "read_only": True,
        "scope": dict(bundle["scope"]),
        "context_digest": str(bundle["context_digest"]),
        "included_revisions": [
            {key: item[key] for key in ("memory_id", "version", "entry_digest")}
            for item in bundle["provenance"]
        ],
        "excluded_count": len(excluded),
        "excluded_reasons": excluded,
        "truncated": base_trimmed or bundle["truncated"],
        "appended": appended_chars > 0,
        "appended_chars": appended_chars,
        "decision_brief_sha256": hashlib.sha256(brief.encode("utf-8")).hexdigest(),
    }


def prepare_author_memory(
    records: Iterable[Mapping[str, Any]], *, program: str, caller: str, role_id: str = "author",
    base_brief: str = "", now_utc: datetime | str | None = None, max_entries: int = 8,
    max_total_chars: int = 1600,
) -> dict[str, Any]:
    """Prepare a fresh snapshot. Reuse the admitted result for durable retries.

    The receipt describes the gated candidate even when the brief already contains
    memory. Appended characters include the separator.
    """
    if type(max_total_chars) is not int or max_total_chars < 0:
        raise ValueError("invalid_memory_limit")
    base = base_brief[:max_total_chars]
    separator = "\n\n" if base else ""
    remaining = max(0, max_total_chars - len(base) - len(separator))
    bundle = build_gated_memory_context(
        records, target_scope={"program": program, "role_id": role_id, "caller": caller},
        now_utc=now_utc, max_entries=max_entries, max_chars=remaining,
    )
    block = render_gated_memory_block(bundle)
    brief = base
    if block and len(block) <= remaining:
        header = block.partition("\n")[0]
        if header not in base and bundle["context_digest"] not in base:
            brief += separator + block
    return {
        "decision_brief": brief,
        "memory_block": block,
        "receipt": _receipt(bundle, brief, len(brief) - len(base), len(base) < len(base_brief)),
    }
