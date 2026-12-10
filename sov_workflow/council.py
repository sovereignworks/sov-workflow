"""Reusable DBOS durable fan-out/fan-in deliberation workflow for sov-council and multi-model panels."""
from __future__ import annotations

import concurrent.futures
import secrets
from collections.abc import Callable
from typing import Any

from dbos import DBOS

from .council_deliberation import (
    anonymize_and_shuffle_seats,
    build_chairman_prompt,
    build_peer_review_prompt,
    compute_borda_leaderboard,
    parse_peer_ranking,
)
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


def _run_peer_stage(
    ok_seats: list[dict[str, Any]],
    *,
    topic: str,
    run_seed: str,
    safe_fn: Callable[[str, str, dict | None], dict[str, Any]],
    max_concurrency: int | None,
) -> list[dict[str, Any]]:
    if len(ok_seats) < 2:
        return []

    def _one(reviewer_fam: str) -> dict[str, Any]:
        labeled, label_map = anonymize_and_shuffle_seats(ok_seats, reviewer_family=reviewer_fam, seed=run_seed)
        if not labeled:
            return {"reviewer_family": reviewer_fam, "ok": False, "label_to_family": {}}
        peer_run = safe_fn(reviewer_fam, build_peer_review_prompt(topic=topic, labeled_responses=labeled), None)
        try:
            parsed = parse_peer_ranking(str(peer_run.get("answer") or ""), set(label_map)) if peer_run.get("ok") else {"ok": False}
        except Exception:  # noqa: BLE001
            parsed = {"ok": False}
        return {
            "reviewer_family": reviewer_fam, "call_id": peer_run.get("call_id"),
            "lane_key": peer_run.get("lane_key"), "label_to_family": label_map,
            "output_tokens": peer_run.get("output_tokens", 0), "error": peer_run.get("error", ""), **parsed,
        }

    workers = max(1, min(len(ok_seats), max_concurrency)) if max_concurrency else max(1, len(ok_seats))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_one, [str(s["family"]) for s in ok_seats]))


def run_sota_deliberation(
    *,
    topic: str,
    prompt: str,
    families: tuple[str, ...],
    seat_call_fn: Callable[[str, str, dict | None], dict[str, Any]],
    chair_alias: str | None = "blueprint_architect",
    max_concurrency: int | None = 3,
    seed: str | None = None,
) -> dict[str, Any]:
    """Run SOTA 3-stage multi-family deliberation: Independent Seats -> Blind Peer Ranking -> Chairman + Minority Report."""
    run_seed = seed or secrets.token_hex(8)
    norm_fams = tuple(dict.fromkeys(f.strip().lower() for f in families if f.strip()))

    def _safe(fam: str, text: str, sel: dict | None = None) -> dict[str, Any]:
        try:
            return seat_call_fn(fam, text, sel)
        except Exception as exc:  # noqa: BLE001
            return {"family": fam, "ok": False, "state": "client_error", "error": str(exc)[:300], "answer": ""}

    workers = max(1, min(len(norm_fams), max_concurrency)) if max_concurrency else max(1, len(norm_fams))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        seats = list(pool.map(lambda fam: _safe(fam, prompt, None), norm_fams))

    ok_seats = sorted(
        (s for s in seats if s.get("ok") and str(s.get("answer") or "").strip()),
        key=lambda s: str(s["family"]).lower(),
    )
    peer_reviews = _run_peer_stage(ok_seats, topic=topic, run_seed=run_seed, safe_fn=_safe, max_concurrency=max_concurrency)
    leaderboard = compute_borda_leaderboard(peer_reviews)
    chair_result: dict[str, Any] | None = None
    if ok_seats:
        chair_prompt = build_chairman_prompt(
            topic=topic, seat_results=seats, leaderboard=leaderboard, peer_reviews=peer_reviews
        )
        chair_sel = {"alias": chair_alias} if chair_alias else {"family": ok_seats[0]["family"], "review_tier": "top"}
        chair_result = _safe("chairman", chair_prompt, chair_sel)

    return {
        "ok": bool(ok_seats),
        "chairman_ok": bool(chair_result and chair_result.get("ok")),
        "topic": topic,
        "seed": run_seed,
        "seats": seats,
        "peer_reviews": peer_reviews,
        "leaderboard": leaderboard,
        "chairman": chair_result,
    }
