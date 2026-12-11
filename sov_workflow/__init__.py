"""Shared SovWorks durable workflow runtime, QA runners, and sov-exam harness."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .runtime import (
        DEFAULT_WORKFLOW_SCHEMAS,
        DBOSRuntime,
        enqueue_partitioned,
        launch_service_dbos,
        load_dsn_file,
        make_queue,
        scrub_dsn,
        scrub_secrets_obj,
        send_signal,
        validate_schema_name,
        wait_signal,
    )

__version__ = "0.1.0"

_RUNTIME_EXPORTS = frozenset({
    "DEFAULT_WORKFLOW_SCHEMAS",
    "DBOSRuntime",
    "enqueue_partitioned",
    "launch_service_dbos",
    "load_dsn_file",
    "make_queue",
    "scrub_dsn",
    "scrub_secrets_obj",
    "send_signal",
    "validate_schema_name",
    "wait_signal",
})

__all__ = [
    "DEFAULT_WORKFLOW_SCHEMAS",
    "DBOSRuntime",
    "__version__",
    "enqueue_partitioned",
    "launch_service_dbos",
    "load_dsn_file",
    "make_queue",
    "scrub_dsn",
    "scrub_secrets_obj",
    "send_signal",
    "validate_schema_name",
    "wait_signal",
]


def __getattr__(name: str) -> Any:
    if name in _RUNTIME_EXPORTS:
        from . import runtime

        return getattr(runtime, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
