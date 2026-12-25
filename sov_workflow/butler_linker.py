"""OP1: Rules-first deterministic event-to-Matter linker operating on opaque evidence IDs."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

ALLOWED_EVENT_KINDS = frozenset({"email", "calendar", "transaction"})
ALLOWED_STATUSES = frozenset({"new", "updated", "cancelled", "pending", "posted"})
DEFAULT_FEED_MAX_AGE_S = 3600.0


def _parse_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    norm = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else None


@dataclass(frozen=True)
class MatterRef:
    """Opaque Matter reference metadata (no private household prose stored in SovWorks)."""

    matter_id: str
    sender_keys: tuple[str, ...] = ()
    thread_keys: tuple[str, ...] = ()
    event_keys: tuple[str, ...] = ()
    active: bool = True


@dataclass(frozen=True)
class DeltaEvent:
    """Normalized opaque delta envelope for email, calendar, or transaction events."""

    evidence_id: str
    event_kind: str
    source_feed: str
    occurred_at: str
    freshness_at: str
    status: str = "new"
    sender_key: str = ""
    thread_key: str = ""
    appointment_key: str = ""
    txn_key: str = ""
    real_date: str | None = None
    matter_hints: tuple[str, ...] = ()
    ambiguous_sender: bool = False
    noise_tag: bool = False

    def __post_init__(self) -> None:
        if not self.evidence_id.strip():
            raise ValueError("missing_evidence_id")
        if self.event_kind not in ALLOWED_EVENT_KINDS:
            raise ValueError(f"invalid_event_kind:{self.event_kind!r}")
        if self.status not in ALLOWED_STATUSES:
            raise ValueError(f"invalid_event_status:{self.status!r}")


@dataclass
class LinkProposal:
    """Read-only proposal linking an opaque evidence ID to a Matter (zero autonomous writes)."""

    proposal_id: str
    evidence_id: str
    event_kind: str
    action: str
    target_matter_id: str | None
    candidate_matter_ids: list[str]
    reasons: list[str]
    real_date: str | None
    stale_feed: bool
    deduplicated: bool = False
    supersedes_evidence_id: str | None = None
    autonomous_write: bool = False
    guessed_closure: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def _dedup_fingerprint(ev: DeltaEvent) -> str:
    key = ev.txn_key or ev.appointment_key or ev.evidence_id
    blob = f"{ev.event_kind}|{ev.source_feed}|{key}|{ev.status}|{ev.occurred_at}|{ev.real_date or ''}"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _proposal_id(ev: DeltaEvent) -> str:
    return hashlib.sha256(f"prop|{ev.evidence_id}|{ev.status}".encode()).hexdigest()[:16]


def _is_feed_stale(freshness_at: str, now_dt: datetime, max_age_s: float) -> bool:
    f_dt = _parse_utc(freshness_at)
    return f_dt is None or (now_dt - f_dt).total_seconds() > max_age_s


def _match_matters(ev: DeltaEvent, matters: list[MatterRef]) -> list[str]:
    active = [m for m in matters if m.active]
    by_id = {m.matter_id for m in active}
    hint_hits = sorted({h for h in ev.matter_hints if h in by_id})
    if hint_hits:
        return hint_hits
    hits: set[str] = set()
    for m in active:
        matched = (
            (ev.thread_key and ev.thread_key in m.thread_keys)
            or (ev.appointment_key and ev.appointment_key in m.event_keys)
            or (ev.txn_key and ev.txn_key in m.event_keys)
            or (ev.sender_key and ev.sender_key in m.sender_keys)
        )
        if matched:
            hits.add(m.matter_id)
    return sorted(hits)


def _record_link_keys(
    ev: DeltaEvent,
    proposal: LinkProposal,
    prior_by_txn: dict[str, LinkProposal],
    prior_by_appt: dict[str, LinkProposal],
) -> None:
    if ev.txn_key:
        prior_by_txn[ev.txn_key] = proposal
    if ev.appointment_key:
        prior_by_appt[ev.appointment_key] = proposal


@dataclass
class LinkerState:
    """Durable state preserved across separate sync calls for dedup and supersession."""

    seen_evidence: dict[str, LinkProposal] = field(default_factory=dict)
    seen_fps: dict[str, LinkProposal] = field(default_factory=dict)
    prior_by_txn: dict[str, LinkProposal] = field(default_factory=dict)
    prior_by_appt: dict[str, LinkProposal] = field(default_factory=dict)


def _proposal_from_prior(
    ev: DeltaEvent,
    prior: LinkProposal,
    *,
    reason: str,
    stale: bool,
) -> LinkProposal:
    is_cancel = ev.status == "cancelled"
    action = prior.action
    out_reason = reason
    if is_cancel and prior.action == "new_matter":
        action = "needs_review" if stale else "superseded_cancelled"
        out_reason = "appointment_cancelled_supersedes_pending"
    elif is_cancel and prior.action == "link_existing":
        out_reason = "appointment_cancelled"
    reasons = [out_reason, *(["stale_feed"] if stale else [])]
    real_date = None if is_cancel else ev.real_date
    return LinkProposal(
        proposal_id=_proposal_id(ev),
        evidence_id=ev.evidence_id,
        event_kind=ev.event_kind,
        action=action,
        target_matter_id=prior.target_matter_id,
        candidate_matter_ids=list(prior.candidate_matter_ids),
        reasons=reasons,
        real_date=real_date,
        stale_feed=stale,
        supersedes_evidence_id=prior.evidence_id,
    )


def _classify_fresh_event(
    ev: DeltaEvent,
    candidates: list[str],
    *,
    stale: bool,
) -> LinkProposal:
    reasons: list[str] = ["stale_feed"] if stale else []
    if stale and len(candidates) != 1:
        return LinkProposal(
            proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
            action="needs_review", target_matter_id=None, candidate_matter_ids=candidates,
            reasons=reasons, real_date=ev.real_date, stale_feed=True,
        )
    if ev.ambiguous_sender:
        return LinkProposal(
            proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
            action="needs_review", target_matter_id=None, candidate_matter_ids=candidates,
            reasons=[*reasons, "ambiguous_sender"], real_date=ev.real_date, stale_feed=stale,
        )
    if len(candidates) > 1:
        return LinkProposal(
            proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
            action="needs_review", target_matter_id=None, candidate_matter_ids=candidates,
            reasons=[*reasons, "multiple_matter_matches"], real_date=ev.real_date, stale_feed=stale,
        )
    is_cancel = ev.status == "cancelled"
    out_date = None if is_cancel else ev.real_date
    if len(candidates) == 1:
        r_list = [*reasons, "appointment_cancelled"] if is_cancel else [*reasons, "unique_matter_match"]
        return LinkProposal(
            proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
            action="link_existing", target_matter_id=candidates[0], candidate_matter_ids=candidates,
            reasons=r_list, real_date=out_date, stale_feed=stale,
        )
    if is_cancel:
        return LinkProposal(
            proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
            action="needs_review" if stale else "superseded_cancelled",
            target_matter_id=None, candidate_matter_ids=[],
            reasons=[*reasons, "unmatched_cancelled_appointment"], real_date=None, stale_feed=stale,
        )
    if ev.noise_tag:
        return LinkProposal(
            proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
            action="noise", target_matter_id=None, candidate_matter_ids=[],
            reasons=["noise_rule"], real_date=None, stale_feed=False,
        )
    return LinkProposal(
        proposal_id=_proposal_id(ev), evidence_id=ev.evidence_id, event_kind=ev.event_kind,
        action="new_matter", target_matter_id=None, candidate_matter_ids=[],
        reasons=[*reasons, "no_existing_match"], real_date=ev.real_date, stale_feed=stale,
    )


def link_delta_events(
    events: list[DeltaEvent],
    matters: list[MatterRef],
    *,
    now_utc: str,
    feed_max_age_s: float = DEFAULT_FEED_MAX_AGE_S,
    state: LinkerState | None = None,
) -> list[LinkProposal]:
    """Deterministically link opaque delta events to Matters; never mutates Matters or guesses closures/dates."""
    now_dt = _parse_utc(now_utc)
    if now_dt is None:
        raise ValueError(f"invalid_now_utc:{now_utc!r}")
    st = state if state is not None else LinkerState()
    proposals: list[LinkProposal] = []
    for ev in events:
        fp = _dedup_fingerprint(ev)
        dup = st.seen_evidence.get(ev.evidence_id) or st.seen_fps.get(fp)
        if dup is not None:
            proposals.append(LinkProposal(**{**dup.__dict__, "deduplicated": True, "reasons": [*dup.reasons, "duplicate_replayed"]}))
            continue
        stale = _is_feed_stale(ev.freshness_at, now_dt, feed_max_age_s)
        if ev.txn_key and ev.status == "posted" and ev.txn_key in st.prior_by_txn:
            prop = _proposal_from_prior(ev, st.prior_by_txn[ev.txn_key], reason="pending_to_posted", stale=stale)
        elif ev.appointment_key and ev.appointment_key in st.prior_by_appt and ev.status in ("updated", "cancelled"):
            prop = _proposal_from_prior(ev, st.prior_by_appt[ev.appointment_key], reason=f"appointment_{ev.status}", stale=stale)
        else:
            prop = _classify_fresh_event(ev, _match_matters(ev, matters), stale=stale)
        st.seen_evidence[ev.evidence_id] = prop
        st.seen_fps[fp] = prop
        _record_link_keys(ev, prop, st.prior_by_txn, st.prior_by_appt)
        proposals.append(prop)
    return proposals
