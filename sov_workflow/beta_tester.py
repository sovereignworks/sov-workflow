"""Generalized optional Simulated-User Beta Tester ('Lunduke Loop') for any SovWorks product repo.

Runs real authenticated Playwright user journeys at Desktop (1440x900) and Phone (390x844),
captures DOM/layout/HTTP/console telemetry + screenshots, invokes an independent top-tier
persona critic via sov-agent (zero /usage polling), and compiles a CSP-safe HTML5 Beta Field Report
ready to feed directly into Stage 8 Sprint Review.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .runtime import scrub_dsn

_VALID_VERDICTS = frozenset({"SHIP_IT", "POLISH_NEEDED", "BLOCK_RELEASE"})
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


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tp = Path(tmp)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tp, path)
    except BaseException:
        tp.unlink(missing_ok=True)
        raise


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


def validate_beta_critique(payload: Any) -> tuple[bool, list[str]]:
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
    if not isinstance(payload.get("persona_summary"), str) or len(payload["persona_summary"].strip()) < 15:
        errors.append("persona_summary must be a non-empty string (>=15 chars)")
    if not isinstance(payload.get("stage8_feedback"), str) or len(payload["stage8_feedback"].strip()) < 15:
        errors.append("stage8_feedback must be a non-empty string (>=15 chars)")
    for key in ("wins", "bugs", "ux_friction"):
        if not isinstance(payload.get(key), list):
            errors.append(f"{key} must be a list")
    return (len(errors) == 0), errors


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
    runner = r"""
import json, pathlib, re, sys, time
from playwright.sync_api import sync_playwright

cfg = json.loads(sys.stdin.read())
base_url = cfg["uat_url"]
auth_path = cfg["uat_auth_file"]
spec = cfg["persona_spec"]
shots_dir = pathlib.Path(cfg["screenshots_dir"])

creds = None
if auth_path:
    raw = pathlib.Path(auth_path).read_text(encoding="utf-8").strip()
    if raw.startswith("{"):
        d = json.loads(raw)
        creds = (str(d.get("username") or d.get("user") or ""), str(d.get("password") or d.get("pass") or ""))
    else:
        mu = re.search(r"(?:username|user)\s*[:=]\s*(\S+)", raw, re.I)
        mp = re.search(r"(?:password|pass)\s*[:=]\s*(\S+)", raw, re.I)
        if mu and mp:
            creds = (mu.group(1), mp.group(1))

login_cfg = spec.get("login") or {}
results = []
all_screenshots = []
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    for j_idx, journey in enumerate(spec.get("journeys") or []):
        vp = journey.get("viewport") or {"width": 1440, "height": 900}
        ctx = browser.new_context(viewport={"width": int(vp["width"]), "height": int(vp["height"])})
        page = ctx.new_page()
        console_errors, page_errors, http_errors = [], [], []
        post_login = {"ready": not bool(creds)}

        def _on_console(msg):
            if msg.type == "error" and post_login["ready"]:
                console_errors.append(msg.text[:300])

        def _on_pageerror(err):
            if post_login["ready"]:
                page_errors.append(str(err)[:300])

        def _on_response(resp):
            if post_login["ready"] and resp.status >= 400:
                http_errors.append({"status": resp.status, "url": resp.url[:200], "method": resp.request.method})

        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
        page.on("response", _on_response)

        step_logs = []
        j_ok = True
        try:
            if creds:
                login_url = base_url + str(login_cfg.get("path") or "/login")
                page.goto(login_url, wait_until="networkidle", timeout=20000)
                if page.locator('input[type="password"]').count() > 0:
                    page.fill(str(login_cfg.get("user_selector") or 'input[name="username"], input[type="text"]'), creds[0])
                    page.fill(str(login_cfg.get("pass_selector") or 'input[type="password"]'), creds[1])
                    page.click(str(login_cfg.get("submit_selector") or 'button[type="submit"]'))
                    page.wait_for_load_state("networkidle", timeout=20000)
                    page.wait_for_timeout(300)
                post_login["ready"] = True

            for s_idx, step in enumerate(journey.get("steps") or []):
                t0 = time.monotonic()
                act = step["action"]
                label = str(step.get("label") or f"{act}_{s_idx + 1}")
                try:
                    if act == "goto":
                        target = str(step["url"])
                        url = target if target.startswith("http") else (base_url + target)
                        page.goto(url, wait_until="networkidle", timeout=20000)
                    elif act == "click":
                        loc = page.locator(step["selector"])
                        if step.get("has_text"):
                            loc = loc.filter(has_text=re.compile(str(step["has_text"]), re.I))
                        loc.first.click(timeout=10000)
                        page.wait_for_timeout(int(step.get("wait_after_ms", 250)))
                    elif act == "fill":
                        page.locator(step["selector"]).first.fill(str(step["value"]), timeout=10000)
                    elif act == "type_contenteditable":
                        el = page.locator(step["selector"]).first
                        el.click(timeout=10000)
                        page.keyboard.type(str(step["value"]), delay=5)
                        page.wait_for_timeout(int(step.get("wait_after_ms", 400)))
                    elif act == "press":
                        if step.get("selector"):
                            page.locator(step["selector"]).first.press(str(step["key"]), timeout=10000)
                        else:
                            page.keyboard.press(str(step["key"]))
                        page.wait_for_timeout(int(step.get("wait_after_ms", 250)))
                    elif act == "reload":
                        page.reload(wait_until="networkidle", timeout=20000)
                        page.wait_for_timeout(300)
                    elif act == "wait_ms":
                        page.wait_for_timeout(int(step.get("ms", 500)))
                    elif act == "assert_text":
                        body_txt = page.locator("body").inner_text(timeout=10000)
                        needle = str(step["text"])
                        if needle.lower() not in body_txt.lower():
                            raise AssertionError(f"text_not_found:{needle}")
                    elif act == "assert_selector":
                        cnt = page.locator(step["selector"]).count()
                        min_c = int(step.get("min_count", 1))
                        if cnt < min_c:
                            raise AssertionError(f"selector_count_{cnt}_lt_{min_c}:{step['selector']}")
                    elif act == "screenshot":
                        fname = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(step.get("name") or f"j{j_idx + 1}_s{s_idx + 1}")) + ".png"
                        sp = shots_dir / fname
                        page.screenshot(path=str(sp), full_page=False)
                        all_screenshots.append({"name": fname, "path": str(sp), "caption": label, "viewport": f"{vp['width']}x{vp['height']}"})
                    step_logs.append({"label": label, "action": act, "ok": True, "ms": int((time.monotonic() - t0) * 1000)})
                except Exception as exc:
                    j_ok = False
                    step_logs.append({"label": label, "action": act, "ok": False, "error": str(exc)[:300], "ms": int((time.monotonic() - t0) * 1000)})
                    if not step.get("optional"):
                        break

            overflow_px = int(page.evaluate("() => Math.max(0, document.documentElement.scrollWidth - window.innerWidth)"))
            small_targets = 0
            if int(vp["width"]) <= 480:
                small_targets = int(page.evaluate('''() => {
                    let bad = 0;
                    for (const el of document.querySelectorAll('button, a')) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0 && (r.height < 40 || r.width < 40)) bad++;
                    }
                    return bad;
                }'''))
            visible_excerpt = str(page.evaluate("() => (document.body.innerText || '').slice(0, 1200)"))
        finally:
            ctx.close()

        results.append({
            "name": journey["name"],
            "viewport": f"{vp['width']}x{vp['height']}",
            "ok": j_ok and not console_errors and not page_errors and not http_errors and overflow_px <= 2,
            "steps_passed": sum(1 for s in step_logs if s["ok"]),
            "steps_total": len(step_logs),
            "steps": step_logs,
            "overflow_px": overflow_px,
            "small_mobile_touch_targets": small_targets,
            "post_login_console_errors": console_errors,
            "post_login_page_errors": page_errors,
            "post_login_http_errors": http_errors,
            "final_text_excerpt": visible_excerpt[:800],
        })
    browser.close()

print(json.dumps({"ok": True, "journeys": results, "screenshots": all_screenshots}))
"""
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


def _call_sov_agent(
    *,
    agent_url: str,
    agent_token: str,
    repo_slug: str,
    prompt: str,
    select_family: str,
    select_model: str,
    timeout_s: float = 240.0,
) -> dict[str, Any]:
    payload = {
        "prompt": prompt,
        "input_tiers": ["external_ok"],
        "writable_workspace": False,
        "target_repo": repo_slug,
        "select": {"family": select_family, "model": select_model, "review_tier": "top"},
        "timeout_s": timeout_s,
        "wait_s": 60,
    }
    req = urllib.request.Request(
        f"{agent_url.rstrip('/')}/v1/calls",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {agent_token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90.0) as resp:
        run = json.loads(resp.read().decode("utf-8"))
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
    select_family: str = "anthropic",
    select_model: str = "claude-fable-5-2",
) -> dict[str, Any]:
    """Execute full Lunduke Beta-Tester Loop: Playwright journeys -> sov-agent persona critique -> HTML5 report."""
    ok_spec, spec_errs = validate_persona_spec(persona_spec)
    if not ok_spec:
        return {"ok": False, "error": "invalid_persona_spec", "validation_errors": spec_errs}

    telemetry = run_playwright_beta_journeys(
        uat_url=uat_url,
        uat_auth_file=uat_auth_file,
        persona_spec=persona_spec,
        screenshots_dir=screenshots_dir,
    )
    if not telemetry.get("ok"):
        return {"ok": False, "error": str(telemetry.get("error") or "playwright_beta_failed"), "telemetry": telemetry}

    prompt = (
        f"You are {persona_spec['persona_name']}, {persona_spec['persona_role']}.\n"
        f"Voice & mindset: {persona_spec['persona_voice']}\n"
        f"Your goals while testing {program_code} ({uat_url}):\n- "
        + "\n- ".join(str(g) for g in persona_spec["goals"])
        + "\n\nBelow is the REAL telemetry from your live Playwright browser session (Desktop 1440x900 + Phone 390x844). "
        "Critique the real app honestly like a picky beta user — never invent bugs that aren't evidenced, and never hide real errors, "
        "failed steps, HTTP 4xx/5xx responses, console errors, overflow, or clunky UX.\n\n"
        f"```json\n{json.dumps(telemetry, indent=2)[:24000]}\n```\n\n"
        "Return STRICT JSON only:\n"
        "{\n"
        '  "verdict": "SHIP_IT" | "POLISH_NEEDED" | "BLOCK_RELEASE",\n'
        '  "persona_score_10": 8.5,\n'
        '  "persona_summary": "candid first-person beta-tester verdict (2-4 sentences)",\n'
        '  "wins": ["concrete thing that worked smoothly"],\n'
        '  "bugs": [{"severity": "high|medium|low", "title": "...", "detail": "..."}],\n'
        '  "ux_friction": [{"title": "...", "suggestion": "..."}],\n'
        '  "stage8_feedback": "concise actionable feedback paragraph ready for Stage 8 Sprint Review"\n'
        "}\n"
    )
    run = _call_sov_agent(
        agent_url=agent_url,
        agent_token=agent_token,
        repo_slug=repo_slug,
        prompt=prompt,
        select_family=select_family,
        select_model=select_model,
    )
    if run.get("state") != "done":
        return {"ok": False, "error": f"agent_call_failed:{run.get('state')}:{run.get('error')}", "call_id": run.get("id")}
    raw_ans = str(run.get("answer") or "").strip()
    start, end = raw_ans.find("{"), raw_ans.rfind("}")
    if start == -1 or end <= start:
        return {"ok": False, "error": "unparseable_beta_critique", "call_id": run.get("id")}
    try:
        critique = json.loads(raw_ans[start : end + 1])
    except ValueError:
        return {"ok": False, "error": "invalid_beta_critique_json", "call_id": run.get("id")}
    ok_c, c_errs = validate_beta_critique(critique)
    if not ok_c:
        return {"ok": False, "error": "beta_critique_validation_failed", "validation_errors": c_errs, "call_id": run.get("id")}

    record = {
        "schema_version": 1,
        "program": program_code,
        "repo": repo_slug,
        "uat_url": uat_url,
        "generated_at": _now_utc(),
        "model": str(run.get("lane_key") or select_model),
        "call_id": str(run.get("id") or ""),
        "persona": {
            "persona_name": persona_spec["persona_name"],
            "persona_role": persona_spec["persona_role"],
            "goals": persona_spec["goals"],
        },
        "telemetry": telemetry,
        "critique": critique,
    }
    html_text = render_beta_report_html(record)
    _atomic_write_text(html_out, html_text, mode=0o644)
    _atomic_write_text(json_out, json.dumps(record, indent=2) + "\n", mode=0o644)
    return {
        "ok": True,
        "program": program_code,
        "persona_name": persona_spec["persona_name"],
        "verdict": critique["verdict"],
        "persona_score_10": critique["persona_score_10"],
        "call_id": record["call_id"],
        "model": record["model"],
        "html_out": str(html_out),
        "json_out": str(json_out),
        "bugs_count": len(critique.get("bugs") or []),
        "ux_friction_count": len(critique.get("ux_friction") or []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sov-workflow-beta-tester")
    parser.add_argument("--program", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--uat-url", required=True)
    parser.add_argument("--uat-auth-file", default="")
    parser.add_argument("--persona-file", required=True)
    parser.add_argument("--agent-url", default="http://127.0.0.1:18790")
    parser.add_argument("--agent-token-file", required=True)
    parser.add_argument("--html-out", required=True)
    parser.add_argument("--json-out", required=True)
    parser.add_argument("--screenshots-dir", required=True)
    parser.add_argument("--select-family", default="anthropic")
    parser.add_argument("--select-model", default="claude-fable-5-2")
    args = parser.parse_args(argv)

    spec = json.loads(Path(args.persona_file).read_text(encoding="utf-8"))
    tok = Path(args.agent_token_file).read_text(encoding="utf-8").strip()
    res = run_beta_evaluation(
        program_code=args.program,
        repo_slug=args.repo,
        uat_url=args.uat_url,
        uat_auth_file=Path(args.uat_auth_file) if args.uat_auth_file else None,
        persona_spec=spec,
        agent_url=args.agent_url,
        agent_token=tok,
        html_out=Path(args.html_out),
        json_out=Path(args.json_out),
        screenshots_dir=Path(args.screenshots_dir),
        select_family=args.select_family,
        select_model=args.select_model,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
