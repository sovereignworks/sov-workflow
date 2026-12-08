"""Reusable DBOS durable fan-out/fan-in deliberation workflow for sov-council and multi-model panels."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from dbos import DBOS

from .runtime import make_queue

CouncilMemberFn = Callable[[str, str, str], dict[str, Any]]
CouncilSynthesizerFn = Callable[[str, list[dict[str, Any]]], dict[str, Any]]

_member_runner: CouncilMemberFn | None = None
_synthesizer: CouncilSynthesizerFn | None = None

COUNCIL_QUEUE_NAME = "council_models"


def register_council_queue(*, global_concurrency: int = 4) -> None:
    """Register the bounded council fan-out queue after DBOS.launch()."""
    make_queue(COUNCIL_QUEUE_NAME, partition_concurrency=None, global_concurrency=global_concurrency)


def configure_council_handlers(
    *,
    member_fn: CouncilMemberFn,
    synthesizer_fn: CouncilSynthesizerFn,
) -> None:
    """Register process-local model call & synthesis handlers (keeps tokens out of PG17 state)."""
    global _member_runner, _synthesizer
    _member_runner = member_fn
    _synthesizer = synthesizer_fn


@DBOS.step()
def _query_member_step(member_id: str, topic: str, prompt: str) -> dict[str, Any]:
    if _member_runner is None:
        raise RuntimeError("council_member_handler_not_configured")
    return _member_runner(member_id, topic, prompt)


@DBOS.workflow()
def _member_child_workflow(member_id: str, topic: str, prompt: str) -> dict[str, Any]:
    res = _query_member_step(member_id, topic, prompt)
    return {"member_id": member_id, "result": res}


@DBOS.step()
def _synthesize_step(topic: str, responses: list[dict[str, Any]]) -> dict[str, Any]:
    if _synthesizer is None:
        raise RuntimeError("council_synthesizer_not_configured")
    return _synthesizer(topic, responses)


@DBOS.workflow()
def run_council_deliberation(topic: str, prompt: str, members: list[str]) -> dict[str, Any]:
    """Durably fan out a prompt across council members on a bounded queue, then synthesize."""
    if not members:
        raise ValueError("council_members_required")
    if DBOS.retrieve_queue(COUNCIL_QUEUE_NAME) is None:
        register_council_queue()
    DBOS.set_event("progress", {"stage": "fanout", "topic": topic, "members": members})
    handles = [DBOS.enqueue_workflow(COUNCIL_QUEUE_NAME, _member_child_workflow, m, topic, prompt) for m in members]
    responses = [h.get_result() for h in handles]
    DBOS.set_event("progress", {"stage": "synthesis", "topic": topic, "responses_count": len(responses)})
    synthesis = _synthesize_step(topic, responses)
    DBOS.set_event("progress", {"stage": "completed", "topic": topic})
    return {"ok": True, "topic": topic, "responses": responses, "synthesis": synthesis}
