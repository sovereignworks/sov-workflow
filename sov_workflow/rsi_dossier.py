"""Prompt builders, dossier synthesis, and Markdown rendering for sov-rsi v0."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "sov.rsi.dossier@1"


def build_discovery_prompt(
    *,
    repos: list[str],
    mission: str,
    cycle: int,
    max_cycles: int,
    research_brief: str,
    history: list[dict[str, Any]],
    live_manifest: dict[str, Any] | None,
) -> str:
    hist = "\n".join(f"- Cycle {h['cycle']} [{h['kind']} / {h['status']}]: {h['title']}" for h in history[-12:])
    slim = {k: live_manifest.get(k) for k in ("sov_agent", "sov_shell") if live_manifest and live_manifest.get(k)}
    blocks = [
        f"You are the Lead Chair in Cycle {cycle}/{max_cycles} of a bounded Proof-Gated RSI Council.",
        f"Mounted read-only repos: {', '.join(repos)}. Use native workspace tools; never guess.",
        f"Mission: {mission}",
        "Rules: solo-operator private Tailnet system; ignore enterprise multi-tenant RBAC noise.\n"
        "Never repeat prior items listed below. Prefer 0-2 high-signal Lane A targets + 0-3 Lane B extensions.",
        f"Air-Gapped Research Brief:\n{research_brief.strip()[:2400]}" if research_brief.strip() else "",
        f"Disposable Live Stack Manifest:\n```json\n{json.dumps(slim, indent=2)}\n```" if slim else "",
        f"Prior Cycle History (do NOT repeat):\n{hist}" if hist else "",
        "Return ONLY one ```json block:\n"
        '{"lane_a_targets":[{"id":"A-01","repo":"sov-shell","title":"short title",'
        '"category":"bug|ux|data_safety|reliability|improvement","file":"rel/path.py","line":1,'
        '"hypothesis":"concrete reproducible defect or tight improvement","minimal_fix_plan":"minimal fix"}],'
        '"lane_b_extensions":[{"id":"B-01","repo":"sov-shell","title":"short title",'
        '"value_prop":"why this matters for authors/operators","effort":"S|M|L","risk":"low|medium|high",'
        '"next_goal":"concrete next /goal","research_refs":["url_or_citation"]}]}',
    ]
    return "\n\n".join(b for b in blocks if b)


def build_patch_prompt(
    *,
    target: dict[str, Any],
    mission: str,
    live_manifest: dict[str, Any] | None,
) -> str:
    shell_url = str((live_manifest or {}).get("sov_shell", {}).get("url") or "")
    lines = [
        f"You are the Lead Chair implementing Lane A candidate {target.get('id', 'A-01')} in `{target.get('repo')}`.",
        f"Mission: {mission}",
        f"Target: {target.get('title')} ({target.get('file')}:{target.get('line')})",
        f"Hypothesis: {target.get('hypothesis')}",
        f"Minimal Fix Plan: {target.get('minimal_fix_plan')}",
        "Edit the target repo directly in your writable sandbox workspace (keep diffs minimal and readable).",
        "Do NOT touch .git, .github, or .sovworks. Respect repo style, tests, and statement/complexity caps.",
        "Emit a standalone Python 3 `verify_script` reading `os.environ['RSI_REPO_DIR']` (the throwaway clone).",
        "`verify_script` MUST exit non-zero on unpatched main (RED) and exit 0 after your patch (GREEN).",
        f"Live shell reference URL: {shell_url}" if shell_url else "",
        'Return ONLY one ```json block:\n{"summary":"one-line summary","verify_script":"import os, sys..."}',
    ]
    return "\n".join(ln for ln in lines if ln)


def build_veto_prompt(
    *,
    target: dict[str, Any],
    diff_text: str,
    verification: dict[str, Any],
    mission: str,
) -> str:
    return "\n".join(
        [
            "You are the Simplicity & Anti-Bloat Veto Advisor on a Proof-Gated RSI Council.",
            f"Mission: {mission}",
            f"Candidate: {target.get('title')} in `{target.get('repo')}` ({target.get('category')})",
            f"Deterministic Verification: ok={verification.get('ok')} red_rc={verification.get('red_rc')} "
            f"green_rc={verification.get('green_rc')} gates_ok={verification.get('gates_ok')} "
            f"diff_stat={verification.get('diff_stat')}",
            f"Patch:\n```diff\n{diff_text[:4500]}\n```",
            "VETO any speculative abstraction, YAGNI feature creep, code-golf, or weak/tautological test.",
            "APPROVE only tight, readable, high-value fixes or clear improvements with honest Red->Green proof.",
            'Return ONLY one ```json block:\n{"verdict":"APPROVE|VETO","rationale":"concise reason","bloat_flags":[]}',
        ]
    )


def build_breaker_prompt(
    *,
    target: dict[str, Any],
    diff_text: str,
    verification: dict[str, Any],
) -> str:
    return "\n".join(
        [
            "You are the Adversarial Breaker Advisor on a Proof-Gated RSI Council.",
            f"Candidate: {target.get('title')} in `{target.get('repo')}`",
            f"Verification: red_rc={verification.get('red_rc')} green_rc={verification.get('green_rc')} "
            f"gates_ok={verification.get('gates_ok')}",
            f"Patch:\n```diff\n{diff_text[:4500]}\n```",
            "Inspect the mounted read-only workspace and hunt for regressions, edge cases, concurrency bugs, "
            "or scope/security holes introduced by this patch.",
            'Return ONLY one ```json block:\n{"verdict":"PASS|BREAK","rationale":"concise reason","findings":[]}',
        ]
    )


def build_extension_review_prompt(
    *,
    role: str,
    extensions: list[dict[str, Any]],
    mission: str,
    research_brief: str,
) -> str:
    lens = (
        "Simplicity, YAGNI, and solo-operator maintenance cost (VETO bloat!)"
        if role == "simplicity"
        else "Architectural risk, blast radius, feasibility, and failure modes"
    )
    blocks = [
        f"You are evaluating Lane B Logical Extension proposals through the lens of: {lens}.",
        f"Mission: {mission}",
        f"Proposals:\n```json\n{json.dumps(extensions, indent=2)}\n```",
        f"Research context:\n{research_brief.strip()[:1600]}" if research_brief.strip() else "",
        'Return ONLY one ```json block:\n{"reviews":[{"id":"B-01","verdict":"endorse|revise|veto",'
        '"score":8,"rationale":"concise critique"}]}',
    ]
    return "\n\n".join(b for b in blocks if b)


def build_rsi_dossier(
    *,
    mission: str,
    repos: list[str],
    chair_select: dict[str, Any],
    veto_select: dict[str, Any],
    breaker_select: dict[str, Any],
    stop_reason: str,
    cycles: list[dict[str, Any]],
    lane_a_verified: list[dict[str, Any]],
    lane_b_extensions: list[dict[str, Any]],
    vetoed_ledger: list[dict[str, Any]],
    research_brief: str,
    wall_time_s: float,
) -> dict[str, Any]:
    ranked_b = sorted(lane_b_extensions, key=lambda x: (-float(x.get("combined_score") or 0), str(x.get("id") or "")))
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "mission": mission,
        "repos": list(repos),
        "council": {"chair": chair_select, "simplicity_veto": veto_select, "breaker": breaker_select},
        "stop_reason": stop_reason,
        "wall_time_s": round(wall_time_s, 2),
        "research_brief_chars": len(research_brief or ""),
        "summary": {
            "cycles_run": len(cycles),
            "lane_a_verified_count": len(lane_a_verified),
            "lane_b_endorsed_count": len(ranked_b),
            "vetoed_or_rejected_count": len(vetoed_ledger),
        },
        "lane_a_verified": lane_a_verified,
        "lane_b_extensions": ranked_b,
        "vetoed_ledger": vetoed_ledger,
        "cycles": cycles,
    }


def _fmt_lane_a(lane_a: list[dict[str, Any]]) -> list[str]:
    if not lane_a:
        return ["_No Lane A candidates graduated all gates (Red->Green + repo gates + Opus APPROVE + Breaker PASS)._"]
    return [
        f"- **[{i.get('id')}] {i.get('title')}** (`{i.get('repo')}` · `{i.get('file')}:{i.get('line')}` · `{(i.get('verification') or {}).get('diff_stat', '')}`)\n"
        f"  - Proof: Red `rc={(i.get('verification') or {}).get('red_rc')}` -> Green `rc={(i.get('verification') or {}).get('green_rc')}`, Repo Gates `ok={(i.get('verification') or {}).get('gates_ok')}`\n"
        f"  - Simplicity Veto: `APPROVE` — {i.get('opus_rationale', '')}\n"
        f"  - Breaker: `PASS` — {i.get('breaker_rationale', '')}"
        + (f"\n  - Patch Artifact: `{i['patch_file']}`" if i.get("patch_file") else "")
        for i in lane_a
    ]


def _fmt_lane_b(lane_b: list[dict[str, Any]]) -> list[str]:
    if not lane_b:
        return ["_No Lane B extensions endorsed._"]
    return [
        f"- **[{item.get('id')}] {item.get('title')}** (`{item.get('repo')}` · Effort `{item.get('effort', '?')}` · Risk `{item.get('risk', '?')}` · Score `{item.get('combined_score', 0)}/10`)\n"
        f"  - Value: {item.get('value_prop', '')}\n"
        f"  - Simplicity Advisor (`{item.get('opus_verdict', '')}`): {item.get('opus_rationale', '')}\n"
        f"  - Breaker Advisor (`{item.get('breaker_verdict', '')}`): {item.get('breaker_rationale', '')}\n"
        f"  - Suggested Next `/goal`: `{item.get('next_goal', '')}`"
        for item in lane_b
    ]


def render_morning_dossier(dossier: dict[str, Any]) -> str:
    s = dossier.get("summary") or {}
    c = dossier.get("council") or {}
    vetoed = dossier.get("vetoed_ledger") or []
    lines = [
        "# SovereignWorks RSI Council — Morning Dossier",
        "",
        f"- **Mission:** {dossier.get('mission', '')}",
        f"- **Repos:** `{', '.join(dossier.get('repos') or [])}`",
        f"- **Stop Reason:** `{dossier.get('stop_reason', '')}` ({s.get('cycles_run', 0)} cycles, {dossier.get('wall_time_s', 0)}s)",
        f"- **Council:** Chair `{json.dumps(c.get('chair', {}))}` · Veto `{json.dumps(c.get('simplicity_veto', {}))}` · Breaker `{json.dumps(c.get('breaker', {}))}`",
        f"- **Results:** **{s.get('lane_a_verified_count', 0)}** Lane A Verified Fixes · **{s.get('lane_b_endorsed_count', 0)}** Lane B Council-Vetted Extensions · **{s.get('vetoed_or_rejected_count', 0)}** Vetoed/Rejected",
        "",
        "## Lane A — Verified Fixes & Tight Improvements (Ready for Review, Zero Auto-Merge)",
        *_fmt_lane_a(dossier.get("lane_a_verified") or []),
        "",
        "## Lane B — Council-Vetted Logical Extensions (Ranked, No Unapproved Code)",
        *_fmt_lane_b(dossier.get("lane_b_extensions") or []),
        "",
        "## Vetoed / Rejected Candidates Ledger",
        *(
            [f"- **[{i.get('kind')}] {i.get('title')}** (`{i.get('stage')}`): {i.get('reason', '')}" for i in vetoed]
            if vetoed
            else ["_None._"]
        ),
    ]
    return "\n".join(lines) + "\n"
