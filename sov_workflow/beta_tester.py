"""Generalized optional Simulated-User Beta Tester ('Lunduke Loop') for any SovWorks product repo.

Runs real authenticated Playwright user journeys at Desktop (1440x900) and Phone (390x844),
captures DOM/layout/HTTP/console telemetry + screenshots, invokes an independent top-tier
persona critic via sov-agent (zero /usage polling), and compiles a CSP-safe HTML5 Beta Field Report
ready to feed directly into Stage 8 Sprint Review.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .runtime import atomic_write_text, scrub_dsn

_VALID_VERDICTS = frozenset({"SHIP_IT", "POLISH_NEEDED", "BLOCK_RELEASE"})
_VALID_REF_MATCH = frozenset({"match", "material_mismatch", "missing_reference"})
_DEFAULT_VISION_CLIENTS = frozenset({"codex", "grok", "grok-build", "local"})
_MAX_ATT_COUNT = 4
_MAX_ATT_BYTES = 4 * 1024 * 1024
_ALLOWED_ACTIONS = frozenset({
    "goto",
    "click",
    "fill",
    "type_contenteditable",
    "press",
    "reload",
    "wait_ms",
    "assert_text",
    "assert_selector",
    "screenshot",
})

_REPORT_CSS = """
:root{--bg:#0f1117;--panel:#171b24;--panel2:#1f2533;--border:#2c3447;--text:#e8ecf5;--muted:#98a2b8;--accent:#7aa2ff;--ok:#34d399;--warn:#fbbf24;--bad:#f87171}
*{box-sizing:border-box}
body{margin:0;font-family:Inter,ui-sans-serif,system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.55}
.wrap{max-width:1280px;margin:0 auto;padding:24px 20px 64px}
header.hero{background:linear-gradient(135deg,#181f30,#21273a);border:1px solid var(--border);border-radius:16px;padding:24px 28px;margin-bottom:22px}
.eyebrow{text-transform:uppercase;letter-spacing:.1em;font-size:11px;color:var(--accent);font-weight:700}
h1{margin:6px 0 8px;font-size:26px;line-height:1.25}
h2{font-size:18px;margin:26px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--border)}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.pill{display:inline-flex;align-items:center;padding:4px 11px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--border);background:var(--panel2);color:var(--text)}
.pill.ok{color:var(--ok);border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.1)}
.pill.warn{color:var(--warn);border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.1)}
.pill.bad{color:var(--bad);border-color:rgba(248,113,113,.35);background:rgba(248,113,113,.1)}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr))}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:18px;min-width:0}
.muted{color:var(--muted);font-size:13px}
.table-wrap{overflow-x:auto;border:1px solid var(--border);border-radius:10px}
table{width:100%;border-collapse:collapse;font-size:13px;background:var(--panel)}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid var(--border);vertical-align:top}
th{background:var(--panel2);color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
tr:last-child td{border-bottom:none}
.shots{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(360px,100%),1fr))}
figure{margin:0;background:var(--panel);border:1px solid var(--border);border-radius:12px;overflow:hidden}
figure img{display:block;width:100%;height:auto;border-bottom:1px solid var(--border)}
figcaption{padding:10px 12px;font-size:12px;color:var(--muted)}
blockquote{margin:0;padding:14px 16px;border-left:3px solid var(--accent);background:var(--panel2);border-radius:0 10px 10px 0;font-size:14px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
footer{margin-top:36px;text-align:center;color:var(--muted);font-size:12px}
"""


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _now_utc() -> str:
    return datetime.now(UTC).isoformat()


_atomic_write_text = atomic_write_text


def validate_persona_spec(spec: dict[str, Any]) -> tuple[bool, list[str]]:
    """Fail-closed validation of a declarative beta-tester persona & journey spec."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return False, ["persona_spec must be a JSON object"]
    for req in ("persona_name", "persona_role", "persona_voice", "goals"):
        val = spec.get(req)
        if req == "goals":
            if not isinstance(val, list) or not val or not all(isinstance(g, str) and g.strip() for g in val):
                errors.append("goals must be a non-empty list of strings")
        elif not isinstance(val, str) or not val.strip():
            errors.append(f"{req} must be a non-empty string")
    journeys = spec.get("journeys")
    if not isinstance(journeys, list) or not journeys:
        errors.append("journeys must be a non-empty list")
    else:
        for idx, j in enumerate(journeys):
            if not isinstance(j, dict):
                errors.append(f"journeys[{idx}] must be an object")
                continue
            if not isinstance(j.get("name"), str) or not str(j["name"]).strip():
                errors.append(f"journeys[{idx}].name is required")
            vp = j.get("viewport")
            if vp is not None and (not isinstance(vp, dict) or not isinstance(vp.get("width"), int) or not isinstance(vp.get("height"), int)):
                errors.append(f"journeys[{idx}].viewport must have integer width and height")
            steps = j.get("steps")
            if not isinstance(steps, list) or not steps:
                errors.append(f"journeys[{idx}].steps must be a non-empty list")
                continue
            for s_idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    errors.append(f"journeys[{idx}].steps[{s_idx}] must be an object")
                    continue
                act = str(step.get("action") or "")
                if act not in _ALLOWED_ACTIONS:
                    errors.append(f"journeys[{idx}].steps[{s_idx}].action {act!r} not in {sorted(_ALLOWED_ACTIONS)}")
    return (len(errors) == 0), errors


def _detect_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _extract_view_captures(telemetry: dict[str, Any], screenshots_dir: Path) -> dict[str, Path]:
    """Resolve desktop and phone screenshot paths from Playwright telemetry without guessing blindly."""
    found: dict[str, Path] = {}
    shots = telemetry.get("screenshots") or []
    for item in shots:
        if isinstance(item, dict):
            raw_path = str(item.get("path") or item.get("file") or "").strip()
            vp = str(item.get("viewport") or item.get("view") or item.get("name") or "").lower()
        else:
            raw_path = str(item).strip()
            vp = raw_path.lower()
        if not raw_path:
            continue
        p = Path(raw_path)
        if not p.is_absolute():
            p = screenshots_dir / p
        if not p.is_file():
            continue
        if ("phone" in vp or "390" in vp or "mobile" in vp) and "phone" not in found:
            found["phone"] = p
        elif ("desktop" in vp or "1440" in vp) and "desktop" not in found:
            found["desktop"] = p
    return found


def build_visual_attachments(
    *,
    capture_paths: dict[str, Path],
    reference_paths: dict[str, Path] | None = None,
    build_id: str = "",
    require_reference: bool = False,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[str]]:
    """Load, magic-byte-check, and SHA256-bind capture + reference images for sov-agent."""
    ordered: list[tuple[str, str, Path]] = []
    missing: list[str] = []
    for view in ("desktop", "phone"):
        p = capture_paths.get(view)
        if p is None or not Path(p).is_file():
            missing.append(f"missing_capture:{view}")
        else:
            ordered.append(("capture", view, Path(p)))
    refs = reference_paths or {}
    for view in ("desktop", "phone"):
        p = refs.get(view)
        if p is not None and Path(p).is_file():
            ordered.append(("reference", view, Path(p)))
        elif require_reference:
            missing.append(f"missing_reference:{view}")
    if missing:
        return [], [], missing
    if len(ordered) > _MAX_ATT_COUNT:
        return [], [], ["too_many_images"]

    attachments: list[dict[str, str]] = []
    manifest: list[dict[str, Any]] = []
    total_bytes = 0
    for role, view, path in ordered:
        data = path.read_bytes()
        mime = _detect_image_mime(data)
        if not data or mime is None:
            return [], [], [f"invalid_image:{role}:{view}"]
        total_bytes += len(data)
        if total_bytes > _MAX_ATT_BYTES:
            return [], [], ["images_exceed_4mb_limit"]
        attachments.append({"mime": mime, "data_b64": base64.b64encode(data).decode("ascii")})
        manifest.append({
            "role": role,
            "view": view,
            "mime": mime,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "build_id": str(build_id),
        })
    return attachments, manifest, []


def validate_beta_critique(payload: Any, *, require_visual_fields: bool = False) -> tuple[bool, list[str]]:
    """Fail-closed validation of the AI beta-tester persona critique payload."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, ["beta_critique must be a JSON object"]
    verdict = str(payload.get("verdict") or "")
    if verdict not in _VALID_VERDICTS:
        errors.append(f"verdict must be one of {sorted(_VALID_VERDICTS)}, got {verdict!r}")
    score = payload.get("persona_score_10")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not (0 <= float(score) <= 10):
        errors.append("persona_score_10 must be a number between 0 and 10")
    for key in ("persona_summary", "stage8_feedback"):
        if not isinstance(payload.get(key), str) or len(payload[key].strip()) < 15:
            errors.append(f"{key} must be a non-empty string (>=15 chars)")
    for key in ("wins", "bugs", "ux_friction"):
        if not isinstance(payload.get(key), list):
            errors.append(f"{key} must be a list")
    if require_visual_fields or "reference_match" in payload:
        rm = str(payload.get("reference_match") or "")
        if rm not in _VALID_REF_MATCH:
            errors.append(f"reference_match must be one of {sorted(_VALID_REF_MATCH)}, got {rm!r}")
    if (require_visual_fields or "would_keep_using" in payload) and type(payload.get("would_keep_using")) is not bool:
        errors.append("would_keep_using must be a boolean")
    return (len(errors) == 0), errors


def evaluate_release_eligibility(
    *,
    telemetry: dict[str, Any],
    critique: dict[str, Any],
    image_manifest: list[dict[str, Any]],
    reviewer_family: str,
    builder_family: str | None = None,
    require_reference: bool = False,
) -> tuple[bool, list[str]]:
    """Separate evaluation execution success from release-graph eligibility."""
    reasons: list[str] = []
    seen_roles = {(str(m.get("role")), str(m.get("view"))) for m in image_manifest}
    for view in ("desktop", "phone"):
        if ("capture", view) not in seen_roles:
            reasons.append(f"missing_evidence:capture:{view}")
        if require_reference and ("reference", view) not in seen_roles:
            reasons.append(f"missing_evidence:reference:{view}")
    for j in telemetry.get("journeys") or []:
        if not isinstance(j, dict):
            continue
        vp = str(j.get("viewport") or j.get("name") or "view")
        for cc in j.get("control_checks") or []:
            if isinstance(cc, dict) and cc.get("ok") is not True:
                reasons.append(f"control_failed:{vp}:{cc.get('name') or 'unnamed'}:{cc.get('reason') or 'failed'}")
        if j.get("ok") is not True:
            reasons.append(f"required_journey_failed:{j.get('name') or 'unnamed'}")
    if builder_family:
        bf = builder_family.strip().lower()
        rf = reviewer_family.strip().lower()
        if not rf or rf == bf:
            reasons.append("reviewer_not_independent")
    if critique.get("verdict") == "BLOCK_RELEASE":
        reasons.append("block_release")
    rm = str(critique.get("reference_match") or "")
    if rm == "material_mismatch":
        reasons.append("material_mismatch")
    elif require_reference and rm == "missing_reference":
        reasons.append("missing_reference")
    return (not reasons), reasons


def run_playwright_beta_journeys(
    *,
    uat_url: str,
    uat_auth_file: Path | None,
    persona_spec: dict[str, Any],
    screenshots_dir: Path,
) -> dict[str, Any]:
    """Execute real authenticated Playwright journeys against uat_url and collect telemetry + screenshots."""
    pw_python = Path("/opt/sovworks/playwright-venv/bin/python")
    if not pw_python.is_file():
        return {"ok": False, "error": "playwright_venv_missing", "journeys": []}
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "uat_url": uat_url.rstrip("/"),
        "uat_auth_file": str(uat_auth_file) if uat_auth_file else "",
        "persona_spec": persona_spec,
        "screenshots_dir": str(screenshots_dir),
    }
    runner = (Path(__file__).resolve().parent / "assets" / "beta_driver.py.tmpl").read_text(
        encoding="utf-8"
    )
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": "/opt/sovworks/ms-playwright"}
    proc = subprocess.run(
        [str(pw_python), "-c", runner],
        input=json.dumps(cfg),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    if proc.returncode != 0:
        return {"ok": False, "error": scrub_dsn((proc.stderr or proc.stdout).strip())[:400], "journeys": [], "screenshots": []}
    try:
        return dict(json.loads(proc.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        return {"ok": False, "error": "invalid_playwright_beta_output", "journeys": [], "screenshots": []}


def _check_vision_lane_available(
    *,
    agent_url: str,
    agent_token: str,
    select_family: str,
    select_model: str,
    exclude_family: str | None = None,
) -> tuple[bool, str]:
    """Fail closed before calling a lane that does not support image attachments."""
    req = urllib.request.Request(
        f"{agent_url.rstrip('/')}/v1/capacity",
        headers={"Authorization": f"Bearer {agent_token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            cap = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return False, f"capacity_unavailable:{type(exc).__name__}"
    lanes = cap.get("lanes") if isinstance(cap, dict) else None
    if not isinstance(lanes, dict) or not lanes:
        return False, "vision_capacity_invalid"
    raw_vc = cap.get("vision_clients")
    vision_clients = (
        {str(c).strip().lower() for c in raw_vc if isinstance(c, str) and c.strip()}
        if isinstance(raw_vc, list) and raw_vc
        else set(_DEFAULT_VISION_CLIENTS)
    )
    now = time.time()
    want_fam = select_family.strip().lower()
    want_mod = select_model.strip()
    excl = (exclude_family or "").strip().lower()
    for spec in lanes.values():
        if not isinstance(spec, dict):
            continue
        fam = str(spec.get("family") or "").strip().lower()
        mod = str(spec.get("model") or "").strip()
        cli = str(spec.get("client") or "").strip().lower()
        paused = spec.get("paused_until")
        if (paused is not None and float(paused) > now) or int(spec.get("workers") or 0) <= 0:
            continue
        if excl and fam == excl:
            continue
        if want_fam and fam != want_fam:
            continue
        if want_mod and mod != want_mod:
            continue
        if cli in vision_clients:
            return True, "ok"
        return False, f"vision_unsupported_client:{cli}"
    return False, f"vision_lane_unavailable:{want_fam or 'any'}/{want_mod or 'any'}"


def _call_sov_agent(
    *,
    agent_url: str,
    agent_token: str,
    repo_slug: str,
    prompt: str,
    select_family: str,
    select_model: str,
    select_review_tier: str = "top",
    attachments: list[dict[str, str]] | None = None,
    exclude_family: str | None = None,
    timeout_s: float = 240.0,
) -> dict[str, Any]:
    if attachments:
        ok_vis, vis_err = _check_vision_lane_available(
            agent_url=agent_url,
            agent_token=agent_token,
            select_family=select_family,
            select_model=select_model,
            exclude_family=exclude_family,
        )
        if not ok_vis:
            return {"state": "vision_error", "error": vis_err, "id": ""}
    sel_obj: dict[str, Any] = {"family": select_family, "model": select_model}
    if select_review_tier.strip():
        sel_obj["review_tier"] = select_review_tier.strip()
    payload: dict[str, Any] = {
        "prompt": prompt,
        "input_tiers": ["external_ok"],
        "writable_workspace": False,
        "target_repo": repo_slug,
        "select": sel_obj,
        "timeout_s": timeout_s,
        "wait_s": 60,
    }
    if attachments:
        payload["attachments"] = attachments
    if exclude_family:
        payload["exclude_family"] = exclude_family.strip().lower()
    req = urllib.request.Request(
        f"{agent_url.rstrip('/')}/v1/calls",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {agent_token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90.0) as resp:
            run = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        return {"state": "http_error", "error": f"agent_http_{exc.code}:{body}", "id": ""}
    call_id = str(run.get("id") or "")
    deadline = datetime.now(UTC).timestamp() + timeout_s + 30.0
    while run.get("state") in ("queued", "running") and datetime.now(UTC).timestamp() < deadline:
        time.sleep(2.0)
        poll = urllib.request.Request(
            f"{agent_url.rstrip('/')}/v1/calls/{call_id}",
            headers={"Authorization": f"Bearer {agent_token}"},
            method="GET",
        )
        with urllib.request.urlopen(poll, timeout=20.0) as resp:
            run = json.loads(resp.read().decode("utf-8"))
    return dict(run)


def render_beta_report_html(record: dict[str, Any]) -> str:
    """Compile a self-contained, CSP-sandbox-safe HTML5 Simulated-User Beta Field Report."""
    program = _esc(record.get("program"))
    persona = record.get("persona") or {}
    critique = record.get("critique") or {}
    telemetry = record.get("telemetry") or {}
    verdict = str(critique.get("verdict") or "POLISH_NEEDED")
    v_cls = "ok" if verdict == "SHIP_IT" else ("bad" if verdict == "BLOCK_RELEASE" else "warn")

    j_rows = []
    for j in telemetry.get("journeys") or []:
        ok_cls = "ok" if j.get("ok") else "bad"
        errs = len(j.get("post_login_console_errors") or []) + len(j.get("post_login_page_errors") or []) + len(j.get("post_login_http_errors") or [])
        j_rows.append(
            f"<tr><td><strong>{_esc(j.get('name'))}</strong></td>"
            f"<td><code>{_esc(j.get('viewport'))}</code></td>"
            f"<td><span class='pill {ok_cls}'>{'PASS' if j.get('ok') else 'ISSUE'}</span></td>"
            f"<td>{int(j.get('steps_passed') or 0)}/{int(j.get('steps_total') or 0)}</td>"
            f"<td>{int(j.get('overflow_px') or 0)}px</td>"
            f"<td>{errs}</td></tr>"
        )

    def _bullet_list(items: list[Any], empty_msg: str) -> str:
        if not items:
            return f"<p class='muted'>{_esc(empty_msg)}</p>"
        lis = []
        for it in items:
            if isinstance(it, dict):
                sev = _esc(it.get("severity") or "")
                title = _esc(it.get("title") or it.get("issue") or json.dumps(it))
                detail = _esc(it.get("detail") or it.get("suggestion") or "")
                prefix = f"<strong>[{sev}]</strong> " if sev else ""
                lis.append(f"<li>{prefix}<strong>{title}</strong>" + (f" — {detail}" if detail else "") + "</li>")
            else:
                lis.append(f"<li>{_esc(it)}</li>")
        return f"<ul>{''.join(lis)}</ul>"

    shot_cards = []
    for sh in telemetry.get("screenshots") or []:
        sp = Path(str(sh.get("path") or ""))
        if sp.is_file():
            b64 = base64.b64encode(sp.read_bytes()).decode("ascii")
            shot_cards.append(
                f"<figure><img src='data:image/png;base64,{b64}' alt='{_esc(sh.get('caption'))}'>"
                f"<figcaption><strong>{_esc(sh.get('caption'))}</strong> · <code>{_esc(sh.get('viewport'))}</code></figcaption></figure>"
            )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{program} — Beta-Tester Field Report ({_esc(persona.get('persona_name'))})</title>"
        f"<style>{_REPORT_CSS}</style></head><body><div class='wrap'>"
        "<header class='hero'>"
        "<div class='eyebrow'>SovWorks Lunduke Beta-Testing Loop · Simulated Real-User Evaluation</div>"
        f"<h1>{_esc(persona.get('persona_name'))} ({_esc(persona.get('persona_role'))}) on {program}</h1>"
        f"<p class='muted'>{_esc(record.get('uat_url'))} · Model: <code>{_esc(record.get('model'))}</code> · Call: <code>{_esc(record.get('call_id'))}</code></p>"
        "<div class='meta'>"
        f"<span class='pill {v_cls}'>Verdict: {_esc(verdict)}</span>"
        f"<span class='pill'>Score: {_esc(critique.get('persona_score_10'))} / 10</span>"
        f"<span class='pill'>Journeys: {len(telemetry.get('journeys') or [])}</span>"
        f"<span class='pill'>Bugs: {len(critique.get('bugs') or [])}</span>"
        f"<span class='pill'>UX Friction: {len(critique.get('ux_friction') or [])}</span>"
        "</div></header>"
        "<h2>Persona Verdict</h2>"
        f"<blockquote>{_esc(critique.get('persona_summary'))}</blockquote>"
        "<h2>Live Playwright Journey Telemetry</h2>"
        f"<div class='table-wrap'><table><thead><tr><th>Journey</th><th>Viewport</th><th>Status</th><th>Steps</th><th>Overflow</th><th>Errors</th></tr></thead><tbody>{''.join(j_rows)}</tbody></table></div>"
        "<div class='grid' style='margin-top:18px'>"
        f"<div class='card'><h3>What Felt Great</h3>{_bullet_list(critique.get('wins') or [], 'No wins noted.')}</div>"
        f"<div class='card'><h3>Bugs Caught</h3>{_bullet_list(critique.get('bugs') or [], 'Zero reproducible bugs caught.')}</div>"
        f"<div class='card'><h3>UX Friction &amp; Polish Ideas</h3>{_bullet_list(critique.get('ux_friction') or [], 'No friction items noted.')}</div>"
        "</div>"
        "<h2>Ready-to-Feed Stage 8 Sprint Review Feedback</h2>"
        f"<div class='card'><p style='margin:0'>{_esc(critique.get('stage8_feedback'))}</p></div>"
        + (f"<h2>Captured Live Browser Evidence</h2><div class='shots'>{''.join(shot_cards)}</div>" if shot_cards else "")
        + f"<footer>SovWorks Optional Beta-Tester Evaluation · Generated {_esc(record.get('generated_at'))}</footer>"
        "</div></body></html>"
    )


def _build_critic_prompt(
    *,
    persona_spec: dict[str, Any],
    program_code: str,
    uat_url: str,
    build_id: str,
    view_label: str,
    manifest: list[dict[str, Any]],
    telemetry: dict[str, Any],
) -> str:
    img_desc = "\n".join(
        f"- Image {i + 1}: {m['role']} ({m['view']}, {m['mime']})"
        for i, m in enumerate(manifest)
    )
    return (
        f"You are {persona_spec['persona_name']}, {persona_spec['persona_role']}.\n"
        f"Voice & mindset: {persona_spec['persona_voice']}\n"
        f"View under review: {view_label}\n"
        f"Your goals while testing {program_code} ({uat_url}, build_id={build_id or 'unspecified'}):\n- "
        + "\n- ".join(str(g) for g in persona_spec["goals"])
        + "\n\nAttached screenshots (real rendered output — inspect them directly):\n"
        + img_desc
        + "\n\nAnswer both questions directly based on the pixels you see:\n"
        "1. Does it match the approved reference? Set reference_match to 'match', 'material_mismatch', or 'missing_reference'.\n"
        "2. Would a stranger keep using it? Set would_keep_using to true or false.\n"
        "Treat preference-only polish as POLISH_NEEDED + match (advisory); concrete broken layout/missing key elements are material_mismatch or BLOCK_RELEASE.\n"
        "\n\nTelemetry:\n"
        f"```json\n{json.dumps(telemetry, indent=2)[:24000]}\n```\n\n"
        "Return STRICT JSON only:\n"
        "{\n"
        '  "verdict": "SHIP_IT" | "POLISH_NEEDED" | "BLOCK_RELEASE",\n'
        '  "reference_match": "match" | "material_mismatch" | "missing_reference",\n'
        '  "would_keep_using": true | false,\n'
        '  "persona_score_10": 8.5,\n'
        '  "persona_summary": "candid first-person beta-tester verdict (2-4 sentences)",\n'
        '  "wins": ["concrete thing that worked smoothly"],\n'
        '  "bugs": [{"severity": "high|medium|low", "title": "...", "detail": "..."}],\n'
        '  "ux_friction": [{"title": "...", "suggestion": "..."}],\n'
        '  "stage8_feedback": "concise actionable feedback paragraph ready for Stage 8 Sprint Review"\n'
        "}\n"
    )


def _merge_critiques(per_view: dict[str, dict[str, Any]]) -> dict[str, Any]:
    verdict_rank = {"SHIP_IT": 0, "POLISH_NEEDED": 1, "BLOCK_RELEASE": 2}
    match_rank = {"match": 0, "missing_reference": 1, "material_mismatch": 2}
    items = list(per_view.items())
    verdict = max((c["verdict"] for _, c in items), key=lambda v: verdict_rank[v])
    ref_match = max((c["reference_match"] for _, c in items), key=lambda m: match_rank[m])
    return {
        "verdict": verdict,
        "reference_match": ref_match,
        "would_keep_using": all(bool(c["would_keep_using"]) for _, c in items),
        "persona_score_10": min(float(c["persona_score_10"]) for _, c in items),
        "persona_summary": " | ".join(f"[{v}] {c['persona_summary']}" for v, c in items),
        "wins": [f"[{v}] {w}" for v, c in items for w in (c.get("wins") or [])],
        "bugs": [{**b, "view": v} if isinstance(b, dict) else {"title": str(b), "view": v} for v, c in items for b in (c.get("bugs") or [])],
        "ux_friction": [{**u, "view": v} if isinstance(u, dict) else {"title": str(u), "view": v} for v, c in items for u in (c.get("ux_friction") or [])],
        "stage8_feedback": " | ".join(f"[{v}] {c['stage8_feedback']}" for v, c in items),
    }


def _invoke_and_parse_critique(
    *,
    agent_url: str,
    agent_token: str,
    repo_slug: str,
    prompt: str,
    select_family: str,
    select_model: str,
    select_review_tier: str,
    attachments: list[dict[str, str]],
    builder_family: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    run = _call_sov_agent(
        agent_url=agent_url, agent_token=agent_token, repo_slug=repo_slug, prompt=prompt,
        select_family=select_family, select_model=select_model, select_review_tier=select_review_tier,
        attachments=attachments, exclude_family=builder_family,
    )
    if run.get("state") != "done":
        return None, run, f"agent_call_failed:{run.get('state')}:{run.get('error')}"
    reviewer_family = str(run.get("family") or "").strip().lower()
    if builder_family and (not reviewer_family or reviewer_family == builder_family.strip().lower()):
        return None, run, "reviewer_not_independent"
    raw_ans = str(run.get("answer") or "").strip()
    start, end = raw_ans.find("{"), raw_ans.rfind("}")
    if start == -1 or end <= start:
        return None, run, "unparseable_beta_critique"
    try:
        critique = json.loads(raw_ans[start : end + 1])
    except ValueError:
        return None, run, "invalid_beta_critique_json"
    ok_c, c_errs = validate_beta_critique(critique, require_visual_fields=True)
    if not ok_c:
        return None, run, f"beta_critique_validation_failed:{','.join(c_errs)}"
    return critique, run, None


def run_beta_evaluation(
    *,
    program_code: str,
    repo_slug: str,
    uat_url: str,
    uat_auth_file: Path | None,
    persona_spec: dict[str, Any],
    agent_url: str,
    agent_token: str,
    html_out: Path,
    json_out: Path,
    screenshots_dir: Path,
    select_family: str = "codex",
    select_model: str = "gpt-6.3-astra",
    select_review_tier: str = "top",
    builder_family: str | None = None,
    build_id: str = "",
    reference_desktop: Path | None = None,
    reference_phone: Path | None = None,
    require_reference: bool = False,
    separate_view_calls: bool = True,
) -> dict[str, Any]:
    """Execute Playwright journeys -> vision-grounded independent critique -> release-eligible gate."""
    ok_spec, spec_errs = validate_persona_spec(persona_spec)
    if not ok_spec:
        return {"ok": False, "execution_ok": False, "release_eligible": False, "error": "invalid_persona_spec", "validation_errors": spec_errs, "hold_reasons": ["invalid_persona_spec"]}

    telemetry = run_playwright_beta_journeys(
        uat_url=uat_url,
        uat_auth_file=uat_auth_file,
        persona_spec=persona_spec,
        screenshots_dir=screenshots_dir,
    )
    if not telemetry.get("ok"):
        err = str(telemetry.get("error") or "playwright_beta_failed")
        return {"ok": False, "execution_ok": False, "release_eligible": False, "error": err, "telemetry": telemetry, "hold_reasons": [err]}

    capture_paths = _extract_view_captures(telemetry, screenshots_dir)
    ref_paths = {k: v for k, v in (("desktop", reference_desktop), ("phone", reference_phone)) if v is not None}
    attachments, image_manifest, img_errs = build_visual_attachments(
        capture_paths=capture_paths,
        reference_paths=ref_paths,
        build_id=build_id,
        require_reference=require_reference,
    )
    if img_errs:
        return {"ok": False, "execution_ok": False, "release_eligible": False, "error": "missing_visual_evidence", "hold_reasons": img_errs, "images": image_manifest}

    if separate_view_calls:
        view_critiques: dict[str, dict[str, Any]] = {}
        view_call_ids: dict[str, str] = {}
        reviewer_family = ""
        model_used = select_model
        for view in ("desktop", "phone"):
            v_atts = [att for att, m in zip(attachments, image_manifest, strict=True) if m["view"] == view]
            v_man = [m for m in image_manifest if m["view"] == view]
            prompt = _build_critic_prompt(
                persona_spec=persona_spec, program_code=program_code, uat_url=uat_url,
                build_id=build_id, view_label=view, manifest=v_man, telemetry=telemetry,
            )
            crit, run, err = _invoke_and_parse_critique(
                agent_url=agent_url, agent_token=agent_token, repo_slug=repo_slug, prompt=prompt,
                select_family=select_family, select_model=select_model, select_review_tier=select_review_tier,
                attachments=v_atts, builder_family=builder_family,
            )
            if err or crit is None or run is None:
                return {"ok": False, "execution_ok": False, "release_eligible": False, "error": err or "view_review_failed", "view": view, "call_id": (run or {}).get("id"), "hold_reasons": [f"{view}:{err}"]}
            view_critiques[view] = crit
            view_call_ids[view] = str(run.get("id") or "")
            reviewer_family = str(run.get("family") or "").strip().lower()
            model_used = str(run.get("lane_key") or select_model)
        critique = _merge_critiques(view_critiques)
        primary_call_id = ",".join(f"{v}:{cid}" for v, cid in view_call_ids.items())
    else:
        prompt = _build_critic_prompt(
            persona_spec=persona_spec, program_code=program_code, uat_url=uat_url,
            build_id=build_id, view_label="desktop+phone", manifest=image_manifest, telemetry=telemetry,
        )
        crit, run, err = _invoke_and_parse_critique(
            agent_url=agent_url, agent_token=agent_token, repo_slug=repo_slug, prompt=prompt,
            select_family=select_family, select_model=select_model, select_review_tier=select_review_tier,
            attachments=attachments, builder_family=builder_family,
        )
        if err or crit is None or run is None:
            return {"ok": False, "execution_ok": False, "release_eligible": False, "error": err or "review_failed", "call_id": (run or {}).get("id"), "hold_reasons": [err or "review_failed"]}
        critique = crit
        view_critiques = {}
        view_call_ids = {"combined": str(run.get("id") or "")}
        primary_call_id = str(run.get("id") or "")
        reviewer_family = str(run.get("family") or "").strip().lower()
        model_used = str(run.get("lane_key") or select_model)

    release_eligible, hold_reasons = evaluate_release_eligibility(
        telemetry=telemetry,
        critique=critique,
        image_manifest=image_manifest,
        reviewer_family=reviewer_family,
        builder_family=builder_family,
        require_reference=require_reference,
    )
    record = {
        "schema_version": 2,
        "program": program_code,
        "repo": repo_slug,
        "build_id": str(build_id),
        "uat_url": uat_url,
        "generated_at": _now_utc(),
        "model": model_used,
        "reviewer_family": reviewer_family,
        "builder_family": (builder_family or "").strip().lower(),
        "call_id": primary_call_id,
        "view_call_ids": view_call_ids,
        "view_critiques": view_critiques,
        "images": image_manifest,
        "persona": {
            "persona_name": persona_spec["persona_name"],
            "persona_role": persona_spec["persona_role"],
            "goals": persona_spec["goals"],
        },
        "telemetry": telemetry,
        "critique": critique,
        "release_eligible": release_eligible,
        "hold_reasons": hold_reasons,
    }
    html_text = render_beta_report_html(record)
    _atomic_write_text(html_out, html_text, mode=0o644)
    _atomic_write_text(json_out, json.dumps(record, indent=2) + "\n", mode=0o644)
    return {
        "ok": release_eligible,
        "execution_ok": True,
        "release_eligible": release_eligible,
        "hold_reasons": hold_reasons,
        "program": program_code,
        "build_id": str(build_id),
        "persona_name": persona_spec["persona_name"],
        "verdict": critique["verdict"],
        "reference_match": critique["reference_match"],
        "would_keep_using": critique["would_keep_using"],
        "persona_score_10": critique["persona_score_10"],
        "call_id": record["call_id"],
        "view_call_ids": view_call_ids,
        "model": record["model"],
        "reviewer_family": reviewer_family,
        "images": image_manifest,
        "html_out": str(html_out),
        "json_out": str(json_out),
        "bugs_count": len(critique.get("bugs") or []),
        "ux_friction_count": len(critique.get("ux_friction") or []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sov-workflow-beta-tester")
    for flag, kw in (
        ("--program", {"required": True}), ("--repo", {"required": True}),
        ("--uat-url", {"required": True}), ("--uat-auth-file", {"default": ""}),
        ("--persona-file", {"required": True}), ("--agent-url", {"default": "http://127.0.0.1:18790"}),
        ("--agent-token-file", {"required": True}), ("--html-out", {"required": True}),
        ("--json-out", {"required": True}), ("--screenshots-dir", {"required": True}),
        ("--select-family", {"default": "codex"}), ("--select-model", {"default": "gpt-6.3-astra"}),
        ("--select-review-tier", {"default": "top"}),
        ("--builder-family", {"default": ""}), ("--build-id", {"default": ""}),
        ("--reference-desktop", {"default": ""}), ("--reference-phone", {"default": ""}),
        ("--require-reference", {"action": "store_true"}),
        ("--combined-views", {"action": "store_true"}),
    ):
        parser.add_argument(flag, **kw)  # type: ignore[arg-type]
    args = parser.parse_args(argv)
    res = run_beta_evaluation(
        program_code=args.program, repo_slug=args.repo, uat_url=args.uat_url,
        uat_auth_file=Path(args.uat_auth_file) if args.uat_auth_file else None,
        persona_spec=json.loads(Path(args.persona_file).read_text(encoding="utf-8")),
        agent_url=args.agent_url, agent_token=Path(args.agent_token_file).read_text(encoding="utf-8").strip(),
        html_out=Path(args.html_out), json_out=Path(args.json_out), screenshots_dir=Path(args.screenshots_dir),
        select_family=args.select_family, select_model=args.select_model,
        select_review_tier=args.select_review_tier,
        builder_family=args.builder_family or None, build_id=args.build_id,
        reference_desktop=Path(args.reference_desktop) if args.reference_desktop else None,
        reference_phone=Path(args.reference_phone) if args.reference_phone else None,
        require_reference=bool(args.require_reference),
        separate_view_calls=not bool(args.combined_views),
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("release_eligible") else 1


if __name__ == "__main__":
    sys.exit(main())
