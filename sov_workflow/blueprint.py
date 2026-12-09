"""Repeatable, Poteto-compliant Whole-App Visual Blueprint generator, validator, renderer & self-verifier."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .runtime import scrub_dsn

_FORBIDDEN_HTML_RE = re.compile(
    r"(<script\b|</script>|javascript:|vbscript:|\bon[a-z]+\s*=|<iframe\b|<object\b|<embed\b|https?://)",
    re.IGNORECASE,
)
_STORY_CODE_RE = re.compile(r"\b([A-Z]{2,12}-\d+[A-Za-z0-9]*)\b")
_EPIC_CODE_RE = re.compile(r"^([A-Z]{2,12}-\d+)")
_COLOR_RE = re.compile(r"^(#[0-9a-fA-F]{3,8}|rgba?\([^)]{1,40}\)|[a-zA-Z]{3,20})$")
_MAX_HTML_BYTES = 120_000

_BLUEPRINT_CSS = """
:root{--bg:#0f1117;--panel:#171b24;--panel2:#1f2533;--border:#2c3447;--text:#e8ecf5;--muted:#98a2b8;--accent:#7aa2ff;--ok:#34d399;--warn:#fbbf24;--bad:#f87171}
*{box-sizing:border-box}
body{margin:0;font-family:Inter,ui-sans-serif,system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.55}
.wrap{max-width:1440px;margin:0 auto;padding:24px 20px 64px}
header.hero{background:linear-gradient(135deg,#171d2c,#1c2438);border:1px solid var(--border);border-radius:16px;padding:24px 28px;margin-bottom:22px}
.eyebrow{text-transform:uppercase;letter-spacing:.1em;font-size:11px;color:var(--accent);font-weight:700}
h1{margin:6px 0 8px;font-size:28px;line-height:1.2}
h2{font-size:19px;margin:28px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--border)}
h3{font-size:15px;margin:0 0 8px}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.pill{display:inline-flex;align-items:center;padding:4px 11px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--border);background:var(--panel2);color:var(--text)}
.pill.ok{color:var(--ok);border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.1)}
.pill.warn{color:var(--warn);border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.1)}
.pill.bad{color:var(--bad);border-color:rgba(248,113,113,.35);background:rgba(248,113,113,.1)}
.toolbar{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:14px}
.tabs{display:flex;flex-wrap:wrap;gap:8px}
.tab-btn,.vp-btn{background:var(--panel2);color:var(--text);border:1px solid var(--border);padding:8px 13px;border-radius:8px;cursor:pointer;font-size:13px;font-weight:600}
.tab-btn.active,.vp-btn.active{background:var(--accent);color:#0c1020;border-color:var(--accent)}
.screen-panel{display:none}.screen-panel.active{display:block}
.vp-grid{display:grid;gap:18px;grid-template-columns:1fr}
.vp-grid.both{grid-template-columns:minmax(0,1fr) 410px;align-items:start}
@media(max-width:1040px){.vp-grid.both{grid-template-columns:1fr}}
.frame{border:1px solid var(--border);border-radius:12px;overflow:hidden;background:#0b0e14;box-shadow:0 12px 32px rgba(0,0,0,.35)}
.frame.phone{max-width:410px;border-radius:22px;border:2px solid #3c4863;margin:0 auto;width:100%}
.bar{background:#1e2433;color:#cbd5e1;padding:8px 12px;display:flex;align-items:center;gap:8px;font-size:12px}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block}.dot.r{background:#f87171}.dot.y{background:#fbbf24}.dot.g{background:#34d399}
.url{background:#0f131d;padding:3px 10px;border-radius:6px;flex:1;font-family:ui-monospace,monospace;color:#94a3b8;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
iframe.bp-frame{width:100%;border:0;display:block;background:#11141b}
iframe.bp-frame.desktop{height:640px}
iframe.bp-frame.mobile{height:640px}
.hidden-vp{display:none !important}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr))}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:18px;min-width:0}
.table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--border);border-radius:10px}
.table-wrap table{border:0;border-radius:0}
.muted{color:var(--muted);font-size:13px}
.swatches{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.swatch{display:flex;align-items:center;gap:6px;background:var(--panel2);border:1px solid var(--border);border-radius:8px;padding:5px 9px;font-size:12px}
.chip{width:14px;height:14px;border-radius:4px;border:1px solid rgba(255,255,255,.2);display:inline-block}
table{width:100%;border-collapse:collapse;font-size:13px;background:var(--panel);border:1px solid var(--border);border-radius:10px;overflow:hidden}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid var(--border);vertical-align:top}
th{background:var(--panel2);color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
tr:last-child td{border-bottom:none}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
footer{margin-top:36px;text-align:center;color:var(--muted);font-size:12px}
"""

_BLUEPRINT_JS = """
const tabs = document.querySelectorAll('.tab-btn');
const panels = document.querySelectorAll('.screen-panel');
tabs.forEach(btn => btn.addEventListener('click', () => {
  const id = btn.dataset.screen;
  tabs.forEach(b => b.classList.toggle('active', b === btn));
  panels.forEach(p => p.classList.toggle('active', p.dataset.screen === id));
}));
const vpBtns = document.querySelectorAll('.vp-btn');
function setViewport(mode) {
  vpBtns.forEach(b => b.classList.toggle('active', b.dataset.vp === mode));
  document.querySelectorAll('.vp-grid').forEach(g => {
    g.classList.toggle('both', mode === 'both');
    g.querySelectorAll('.vp-desktop').forEach(el => el.classList.toggle('hidden-vp', mode === 'mobile'));
    g.querySelectorAll('.vp-mobile').forEach(el => el.classList.toggle('hidden-vp', mode === 'desktop'));
  });
}
vpBtns.forEach(b => b.addEventListener('click', () => setViewport(b.dataset.vp)));
"""


def _esc(val: object, default: str = "") -> str:
    return html.escape(default if val is None else str(val), quote=True)


def _now_utc() -> str:
    return datetime.now(UTC).isoformat()


def _extract_json_block(text: str) -> dict[str, Any]:
    raw = text.strip()
    m = re.search(r"<blueprint_json>\s*(\{.*\})\s*</blueprint_json>", raw, re.DOTALL)
    if m:
        raw = m.group(1).strip()
    else:
        fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.DOTALL)
        if fence:
            raw = fence.group(1).strip()
        else:
            start, end = raw.find("{"), raw.rfind("}")
            if start != -1 and end > start:
                raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("blueprint_payload_must_be_json_object")
    return parsed


_CONTAINER_TAGS = frozenset({"div", "section", "main", "aside", "header", "footer", "nav", "article", "table", "ul", "ol", "form"})


class _TagBalanceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.mismatch: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        t = tag.lower()
        if t in _CONTAINER_TAGS:
            self.stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _CONTAINER_TAGS and not self.mismatch:
            if not self.stack:
                self.mismatch = f"unexpected_closing_</{t}>"
            elif self.stack[-1] != t:
                self.mismatch = f"mismatched_</{t}>_expected_</{self.stack[-1]}>"
            else:
                self.stack.pop()


def _check_html_tag_balance(fragment: str, label: str, errors: list[str]) -> None:
    parser = _TagBalanceParser()
    parser.feed(fragment)
    parser.close()
    if parser.mismatch:
        errors.append(f"{label}: unbalanced HTML ({parser.mismatch})")
    elif parser.stack:
        errors.append(f"{label}: unclosed HTML container tag(s): {', '.join(parser.stack[-3:])}")


def _check_safe_html(fragment: object, label: str, errors: list[str]) -> str:
    if not isinstance(fragment, str) or len(fragment.strip()) < 40:
        errors.append(f"{label}: must be a non-empty HTML fragment (>= 40 chars)")
        return ""
    if len(fragment.encode("utf-8")) > _MAX_HTML_BYTES:
        errors.append(f"{label}: exceeds max size {_MAX_HTML_BYTES} bytes")
        return ""
    bad = _FORBIDDEN_HTML_RE.search(fragment)
    if bad:
        errors.append(f"{label}: contains forbidden token {bad.group(0)!r} (no scripts, inline event handlers, iframes, or external URLs)")
        return ""
    _check_html_tag_balance(fragment, label, errors)
    return fragment.strip()


def compute_epic_coverage(screens: list[dict[str, Any]], expected_epics: list[str]) -> dict[str, Any]:
    """Deterministically verify which backlog epics are mapped to at least one Blueprint screen."""
    screen_epics: set[str] = set()
    by_epic: dict[str, list[str]] = {}
    for scr in screens:
        sname = str(scr.get("name") or scr.get("id") or "")
        for raw_code in scr.get("story_codes") or []:
            code = str(raw_code).strip().upper()
            m = _EPIC_CODE_RE.match(code)
            if m:
                epic = m.group(1)
                screen_epics.add(epic)
                by_epic.setdefault(epic, [])
                if sname and sname not in by_epic[epic]:
                    by_epic[epic].append(sname)
    norm_expected = sorted({e.strip().upper() for e in expected_epics if _EPIC_CODE_RE.match(e.strip().upper())})
    covered = [e for e in norm_expected if e in screen_epics]
    missing = [e for e in norm_expected if e not in screen_epics]
    pct = 100 if not norm_expected else int(round(100.0 * len(covered) / len(norm_expected)))
    return {
        "expected_epics": norm_expected,
        "covered_epics": covered,
        "missing_epics": missing,
        "coverage_pct": pct,
        "by_epic": by_epic,
    }


def validate_blueprint_payload(payload: dict[str, Any], *, expected_epics: list[str] | None = None) -> tuple[bool, list[str], dict[str, Any]]:
    """Fail-closed validation of a Whole-App Blueprint JSON contract."""
    errors: list[str] = []
    if not str(payload.get("product_name") or "").strip():
        errors.append("product_name is required")
    if not str(payload.get("tagline") or "").strip():
        errors.append("tagline is required")

    ds = payload.get("design_system")
    if not isinstance(ds, dict):
        errors.append("design_system must be an object")
    else:
        themes = ds.get("themes")
        if not isinstance(themes, dict) or not themes:
            errors.append("design_system.themes must define at least one theme palette")
        else:
            for tname, palette in themes.items():
                if not isinstance(palette, dict) or len(palette) < 4:
                    errors.append(f"design_system.themes.{tname} must define at least 4 color tokens")
                else:
                    for tk, tv in palette.items():
                        if not isinstance(tv, str) or not _COLOR_RE.match(tv.strip()):
                            errors.append(f"design_system.themes.{tname}.{tk} invalid CSS color {tv!r}")

    shell = payload.get("shell")
    if not isinstance(shell, dict) or not str(shell.get("desktop_layout") or "").strip() or not str(shell.get("mobile_layout") or "").strip():
        errors.append("shell must include desktop_layout and mobile_layout descriptions")

    screens = payload.get("screens")
    valid_screens: list[dict[str, Any]] = []
    if not isinstance(screens, list) or len(screens) < 3:
        errors.append("screens must be a list of at least 3 whole-app screens")
    else:
        seen_ids: set[str] = set()
        for idx, scr in enumerate(screens):
            if not isinstance(scr, dict):
                errors.append(f"screens[{idx}] must be an object")
                continue
            sid = str(scr.get("id") or f"screen_{idx + 1}").strip()
            if sid in seen_ids:
                errors.append(f"duplicate screen id: {sid}")
            seen_ids.add(sid)
            if not str(scr.get("name") or "").strip():
                errors.append(f"screens[{idx}].name is required")
            codes = scr.get("story_codes")
            if not isinstance(codes, list) or not codes:
                errors.append(f"screens[{idx}].story_codes must list mapped story/epic codes")
            _check_safe_html(scr.get("desktop_html"), f"screens[{idx}].desktop_html", errors)
            _check_safe_html(scr.get("mobile_html"), f"screens[{idx}].mobile_html", errors)
            valid_screens.append(scr)

    invariants = payload.get("ui_invariants")
    if not isinstance(invariants, list) or len(invariants) < 3:
        errors.append("ui_invariants must list at least 3 machine-checkable UI invariants (Poteto P1/P3)")

    coverage = compute_epic_coverage(valid_screens, expected_epics or [])
    if expected_epics and coverage["missing_epics"]:
        errors.append(f"uncovered backlog epics: {', '.join(coverage['missing_epics'])}")

    return (len(errors) == 0), errors, coverage


def _sandbox_srcdoc(fragment: str) -> str:
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'unsafe-inline'; img-src data:\">"
        "</head><body style='margin:0;overflow-x:hidden'>"
        f"{fragment}</body></html>"
    )
    return html.escape(doc, quote=True)


def render_blueprint_html(record: dict[str, Any]) -> str:
    """Deterministically compile a validated Whole-App Blueprint record into an interactive HTML5 bundle."""
    bp = record["blueprint"]
    program = str(record.get("program") or "")
    version = int(record.get("version") or 1)
    model = str(record.get("model") or "top-model")
    cov = record.get("coverage") or {}
    screens = bp.get("screens") or []
    ds = bp.get("design_system") or {}
    shell = bp.get("shell") or {}
    invariants = bp.get("ui_invariants") or []
    history = record.get("history") or []

    tab_btns: list[str] = []
    screen_panels: list[str] = []
    for idx, scr in enumerate(screens):
        sid = _esc(scr.get("id"), f"s{idx + 1}")
        act = " active" if idx == 0 else ""
        mvp_tag = f" · {scr['mvp']}" if scr.get("mvp") else ""
        tab_btns.append(f'<button class="tab-btn{act}" data-screen="{sid}">{_esc(scr.get("name"))}{_esc(mvp_tag)}</button>')
        codes_html = " ".join(f'<span class="pill">{_esc(c)}</span>' for c in (scr.get("story_codes") or []))
        route = _esc(scr.get("route"), "/")
        d_doc = _sandbox_srcdoc(str(scr.get("desktop_html") or ""))
        m_doc = _sandbox_srcdoc(str(scr.get("mobile_html") or ""))
        screen_panels.append(
            f'<div class="screen-panel{act}" data-screen="{sid}">'
            f'<div class="meta" style="margin:0 0 12px"><span class="pill ok">{_esc(scr.get("mvp"), "Whole App")}</span>{codes_html}</div>'
            f'<p class="muted" style="margin:0 0 12px">{_esc(scr.get("caption"))}</p>'
            f'<div class="vp-grid both">'
            f'<div class="vp-desktop"><div class="frame"><div class="bar"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>'
            f'<span class="url">Desktop 1440px · {route}</span></div>'
            f'<iframe class="bp-frame desktop" sandbox="" srcdoc="{d_doc}" title="Desktop {_esc(scr.get("name"))}"></iframe></div></div>'
            f'<div class="vp-mobile"><div class="frame phone"><div class="bar"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>'
            f'<span class="url">Phone 390px · {route}</span></div>'
            f'<iframe class="bp-frame mobile" sandbox="" srcdoc="{m_doc}" title="Phone {_esc(scr.get("name"))}"></iframe></div></div>'
            f'</div></div>'
        )

    theme_cards: list[str] = []
    for tname, palette in (ds.get("themes") or {}).items():
        if not isinstance(palette, dict):
            continue
        sw = "".join(
            f'<span class="swatch"><span class="chip" style="background:{_esc(cv)}"></span><code>{_esc(ck)}</code> <span class="muted">{_esc(cv)}</span></span>'
            for ck, cv in palette.items()
        )
        theme_cards.append(f'<div class="card"><h3>Theme: {_esc(tname)}</h3><div class="swatches">{sw}</div></div>')

    nav_rows = "".join(
        f'<tr><td><code>{_esc(n.get("id"))}</code></td><td><strong>{_esc(n.get("label"))}</strong></td>'
        f'<td><span class="pill">{_esc(n.get("mvp"), "-")}</span></td><td class="muted">{_esc(n.get("summary"))}</td></tr>'
        for n in (shell.get("nav_items") or [])
        if isinstance(n, dict)
    )
    inv_rows = "".join(
        f'<tr><td><code>{_esc(inv.get("id"))}</code></td><td><strong>{_esc(inv.get("rule"))}</strong></td>'
        f'<td><code>{_esc(inv.get("enforcer"), "playwright_e2e")}</code></td><td>{_esc(inv.get("target"), "desktop+mobile")}</td></tr>'
        for inv in invariants
        if isinstance(inv, dict)
    )
    cov_rows = "".join(
        f'<tr><td><code>{_esc(ep)}</code></td><td><span class="pill {"ok" if ep in (cov.get("covered_epics") or []) else "bad"}">'
        f'{"MAPPED" if ep in (cov.get("covered_epics") or []) else "MISSING"}</span></td>'
        f'<td>{_esc(", ".join((cov.get("by_epic") or {}).get(ep) or []))}</td></tr>'
        for ep in (cov.get("expected_epics") or sorted((cov.get("by_epic") or {}).keys()))
    )
    hist_rows = "".join(
        f'<tr><td><code>v{int(h.get("version") or 1)}</code></td><td><code>{_esc(h.get("model"))}</code></td>'
        f'<td>{_esc(h.get("created_at"))}</td><td>{_esc(h.get("revision_summary"))}</td></tr>'
        for h in history
    )

    cov_pct = int(cov.get("coverage_pct", 100))
    cov_tone = "ok" if cov_pct == 100 else "warn"
    gen_at = _esc(record.get("updated_at") or _now_utc())
    return (
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(bp.get('product_name'), program)} — Whole-App Visual Blueprint v{version}</title>"
        f"<style>{_BLUEPRINT_CSS}</style></head><body><div class='wrap'>"
        f"<header class='hero'><div class='eyebrow'>SovWorks Big Chungus · Whole-App Visual Blueprint (All MVPs)</div>"
        f"<h1>{_esc(bp.get('product_name'), program)} — Whole-App UX Blueprint</h1>"
        f"<p class='muted' style='margin:0;font-size:15px'>{_esc(bp.get('tagline'))}</p>"
        f"<div class='meta'><span class='pill ok'>Blueprint v{version}</span>"
        f"<span class='pill'>Model: {_esc(model)}</span>"
        f"<span class='pill {cov_tone}'>Backlog Coverage: {cov_pct}%</span>"
        f"<span class='pill'>Screens: {len(screens)} (Desktop 1440px + Phone 390px)</span>"
        f"<span class='pill'>UI Invariants: {len(invariants)}</span></div></header>"
        f"<h2>Interactive Whole-App Prototype (Desktop 1440px &amp; Phone 390px)</h2>"
        f"<div class='toolbar'><div class='tabs'>{''.join(tab_btns)}</div>"
        f"<div class='tabs'><button class='vp-btn active' data-vp='both'>Desktop + Phone</button>"
        f"<button class='vp-btn' data-vp='desktop'>Desktop Only</button>"
        f"<button class='vp-btn' data-vp='mobile'>Phone Only</button></div></div>"
        f"{''.join(screen_panels)}"
        f"<h2>Unified Shell &amp; Design System</h2><div class='grid'>"
        f"<div class='card'><h3>Desktop Layout</h3><p class='muted'>{_esc(shell.get('desktop_layout'))}</p>"
        f"<h3>Mobile (&lt;768px) Layout</h3><p class='muted' style='margin:0'>{_esc(shell.get('mobile_layout'))}</p></div>"
        f"{''.join(theme_cards)}</div>"
        + (f"<h2>Whole-App Navigation Destinations</h2><div class='table-wrap'><table><thead><tr><th>ID</th><th>Destination</th><th>MVP</th><th>Purpose</th></tr></thead><tbody>{nav_rows}</tbody></table></div>" if nav_rows else "")
        + f"<h2>Enforceable UI Invariants (Poteto P1 / P3)</h2><div class='table-wrap'><table><thead><tr><th>ID</th><th>Invariant</th><th>Enforcer</th><th>Target</th></tr></thead><tbody>{inv_rows}</tbody></table></div>"
        + (f"<h2>Backlog Epic Coverage Matrix</h2><div class='table-wrap'><table><thead><tr><th>Epic</th><th>Status</th><th>Screens</th></tr></thead><tbody>{cov_rows}</tbody></table></div>" if cov_rows else "")
        + (f"<h2>Blueprint Evolution History</h2><div class='table-wrap'><table><thead><tr><th>Version</th><th>Model</th><th>Timestamp</th><th>Summary</th></tr></thead><tbody>{hist_rows}</tbody></table></div>" if hist_rows else "")
        + f"<footer>SovWorks Whole-App Blueprint · Poteto P1/P3/P7 · Generated {gen_at}</footer>"
        f"</div><script>{_BLUEPRINT_JS}</script></body></html>"
    )


def verify_blueprint_html_playwright(html_path: Path) -> dict[str, Any]:
    """Self-verify the rendered HTML5 Blueprint in headless Chromium at Desktop & Phone widths."""
    pw_python = Path("/opt/sovworks/playwright-venv/bin/python")
    if not pw_python.is_file():
        return {"verified": False, "skipped": True, "reason": "playwright_venv_missing"}
    script = r"""
import json, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

url = Path(sys.argv[1]).resolve().as_uri()
console_errors, page_errors = [], []
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    for w, h in ((1440, 900), (390, 844)):
        page = b.new_page(viewport={"width": w, "height": h})
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.goto(url, wait_until="load")
        if w == 1440:
            tabs = page.locator(".tab-btn")
            for i in range(tabs.count()):
                tabs.nth(i).click()
                page.locator('.vp-btn[data-vp="desktop"]').click()
                d_frame = page.locator(".screen-panel.active iframe.bp-frame.desktop").first.content_frame
                if d_frame is not None:
                    d_text_len = d_frame.locator("body").evaluate("el => (el.innerText || '').trim().length")
                    if d_text_len < 10:
                        page_errors.append(f"empty_desktop_iframe_tab_{i + 1}")
                page.locator('.vp-btn[data-vp="mobile"]').click()
                m_frame = page.locator(".screen-panel.active iframe.bp-frame.mobile").first.content_frame
                if m_frame is not None:
                    m_text_len = m_frame.locator("body").evaluate("el => (el.innerText || '').trim().length")
                    if m_text_len < 10:
                        page_errors.append(f"empty_mobile_iframe_tab_{i + 1}")
            for vp in ("desktop", "mobile", "both"):
                page.locator(f'.vp-btn[data-vp="{vp}"]').click()
        overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        if overflow > 2:
            page_errors.append(f"outer_horizontal_overflow_{w}px:{overflow}")
        page.close()
    b.close()
print(json.dumps({"verified": not console_errors and not page_errors, "console_errors": console_errors, "page_errors": page_errors}))
"""
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": "/opt/sovworks/ms-playwright"}
    proc = subprocess.run([str(pw_python), "-c", script, str(html_path)], env=env, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        return {"verified": False, "error": scrub_dsn((proc.stderr or proc.stdout).strip())[:300]}
    try:
        return dict(json.loads(proc.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        return {"verified": False, "error": "invalid_playwright_verify_output"}


def _agile_rpc(agile_url: str, token: str, op: str, **args: Any) -> Any:
    req = urllib.request.Request(
        f"{agile_url.rstrip('/')}/v1/rpc",
        data=json.dumps({"schema_version": 1, "op": op, "args": args}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"agile_rpc_failed:{op}")
    return data.get("result")


def _agent_call_and_wait(agent_url: str, token: str, payload: dict[str, Any], *, max_wait_s: float = 630.0) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{agent_url.rstrip('/')}/v1/calls",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90.0) as resp:
        run = json.loads(resp.read().decode("utf-8"))
    call_id = str(run.get("id") or "")
    deadline = datetime.now(UTC).timestamp() + max_wait_s
    while run.get("state") in ("queued", "running") and datetime.now(UTC).timestamp() < deadline:
        time.sleep(2.0)
        poll_req = urllib.request.Request(
            f"{agent_url.rstrip('/')}/v1/calls/{call_id}",
            headers={"Authorization": f"Bearer {token}"},
            method="GET",
        )
        with urllib.request.urlopen(poll_req, timeout=20.0) as resp:
            run = json.loads(resp.read().decode("utf-8"))
    return dict(run)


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


def _collect_expected_epics(backlog: list[dict[str, Any]], program_code: str) -> tuple[list[str], list[dict[str, Any]]]:
    prefix = f"{program_code.upper()}-"
    epics: set[str] = set()
    compact: list[dict[str, Any]] = []
    for st in backlog:
        if not isinstance(st, dict):
            continue
        title = str(st.get("title") or "")
        m = _STORY_CODE_RE.search(title)
        code = m.group(1).upper() if m else ""
        if code.startswith(prefix):
            em = _EPIC_CODE_RE.match(code)
            if em:
                epics.add(em.group(1))
        compact.append({"code": code or str(st.get("id") or "")[:8], "status": st.get("status"), "title": title[:140]})
    return sorted(epics, key=lambda c: (c.split("-")[0], int(c.split("-")[1]))), compact


def _build_blueprint_prompt(
    *,
    program_code: str,
    repo_slug: str,
    mvps: list[dict[str, Any]],
    backlog_summary: list[dict[str, Any]],
    expected_epics: list[str],
    previous_record: dict[str, Any] | None,
    human_feedback: str,
    repair_errors: list[str] | None = None,
) -> str:
    parts = [
        "You are the Principal Product Designer & Frontend Architect for SovereignWorks.",
        f"Program: {program_code} | Repo (mounted read-only on disk): {repo_slug}",
        "Read specs/architecture.md, specs/statechart.md, and specs/mvp*/spec.md on disk (and existing frontend/ if present) before designing.",
        "Design the COMPLETE, cohesive Whole-App Visual Blueprint covering ALL MVPs and ALL backlog epics below so the human can inspect and approve the finished product's look, navigation shell, Desktop (1440px) AND Phone (390px) experience BEFORE code is written.",
        f"\nMVPs ({len(mvps)}):\n{json.dumps([{'title': m.get('title'), 'goal': str(m.get('goal') or '')[:220]} for m in mvps], indent=2)}",
        f"\nRequired Epics to map 100% across screens ({len(expected_epics)}): {', '.join(expected_epics)}",
        f"\nBacklog index ({len(backlog_summary)} stories):\n{json.dumps(backlog_summary[:60], indent=2)}",
    ]
    if previous_record:
        prev_bp = previous_record.get("blueprint") or {}
        parts.append(
            f"\nPrevious Blueprint v{previous_record.get('version', 1)} summary (evolve cleanly, do not lose mapped epics):\n"
            + json.dumps({"shell": prev_bp.get("shell"), "design_system": prev_bp.get("design_system"), "screens": [s.get("name") for s in (prev_bp.get("screens") or [])]}, indent=2)
        )
    if human_feedback.strip():
        parts.append(f"\nHuman Operator Design Direction & Lessons Learned (MUST honor faithfully):\n{human_feedback.strip()[:4000]}")
    if repair_errors:
        parts.append("\nPREVIOUS OUTPUT FAILED DETERMINISTIC VALIDATION — FIX ALL OF THESE:\n- " + "\n- ".join(repair_errors))
    parts.append(
        "\nReturn ONLY valid JSON wrapped in <blueprint_json>...</blueprint_json> matching this exact schema:\n"
        '{\n'
        '  "product_name": "string",\n'
        '  "tagline": "string",\n'
        '  "revision_summary": "concise summary of design or changes",\n'
        '  "design_system": {\n'
        '    "default_theme": "dark",\n'
        '    "themes": {\n'
        '      "dark": {"bg": "#...", "surface": "#...", "surface2": "#...", "border": "#...", "text": "#...", "muted": "#...", "accent": "#...", "success": "#..."},\n'
        '      "light": {"bg": "#...", "surface": "#...", "surface2": "#...", "border": "#...", "text": "#...", "muted": "#...", "accent": "#...", "success": "#..."}\n'
        '    },\n'
        '    "typography": {"ui_font": "...", "prose_font": "...", "mono_font": "..."},\n'
        '    "layout_rules": ["..."]\n'
        '  },\n'
        '  "shell": {\n'
        '    "desktop_layout": "string",\n'
        '    "mobile_layout": "string",\n'
        '    "nav_items": [{"id": "outline", "label": "Outline", "mvp": "MVP 1", "summary": "..."}]\n'
        '  },\n'
        '  "screens": [\n'
        '    {\n'
        '      "id": "slug",\n'
        '      "name": "Screen Name",\n'
        '      "mvp": "MVP 1-2",\n'
        '      "story_codes": ["CODEX-01", "CODEX-02"],\n'
        '      "route": "/path",\n'
        '      "caption": "plain-English explanation",\n'
        '      "desktop_html": "<div style=\'...\'>high-fidelity realistic desktop UI mockup using inline CSS ONLY, NO <script>, NO event handlers, NO external URLs, NO <iframe></div>",\n'
        '      "mobile_html": "<div style=\'...\'>high-fidelity realistic 390px phone UI mockup using inline CSS ONLY, 44px touch targets, 0 horizontal overflow, NO <script>, NO external URLs</div>"\n'
        '    }\n'
        '  ],\n'
        '  "ui_invariants": [\n'
        '    {"id": "UI-01", "rule": "concrete enforceable UI invariant", "enforcer": "playwright_e2e | static_lint | css_tokens", "target": "desktop+mobile"}\n'
        '  ]\n'
        '}\n'
        "CRITICAL RULES:\n"
        "- Include 5 to 7 polished screens covering ALL MVPs (100% of Required Epics listed above must appear in screens[].story_codes!).\n"
        "- Every desktop_html and mobile_html must look like a real, refined, modern product UI (inline styles only; NEVER use <script>, on*=, <iframe>, or http(s):// URLs).\n"
        "- Keep each HTML fragment crisp and compact (<20 KB each) so the entire blueprint JSON is fast and clean."
    )
    return "\n".join(parts)


def generate_whole_app_blueprint(
    *,
    program_code: str,
    repo_slug: str,
    agile_url: str,
    agile_token: str,
    agent_url: str,
    agent_token: str,
    blueprint_json_out: Path,
    html_out: Path,
    prior_blueprint_json: Path | None = None,
    target_version: int | None = None,
    select_family: str = "google",
    select_model: str = "gemini-4-neon-high",
    human_feedback: str = "",
    timeout_s: float = 600.0,
    verify_playwright: bool = True,
) -> dict[str, Any]:
    """Run top-model Whole-App Blueprint synthesis via sov-agent, validate deterministically, render & verify HTML5."""
    short = repo_slug.split("/")[-1]
    mvps = _agile_rpc(agile_url, agile_token, "list_mvps", program_code=program_code) or []
    backlog = _agile_rpc(agile_url, agile_token, "query_backlog", program_code=program_code) or []
    expected_epics, backlog_summary = _collect_expected_epics(backlog, program_code)

    prev_source = prior_blueprint_json if prior_blueprint_json is not None else blueprint_json_out
    prev_record: dict[str, Any] | None = None
    if prev_source.is_file():
        try:
            loaded = json.loads(prev_source.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("blueprint"), dict):
                prev_record = loaded
        except ValueError:
            prev_record = None

    repair_errors: list[str] | None = None
    validated_bp: dict[str, Any] | None = None
    coverage: dict[str, Any] = {}
    last_run: dict[str, Any] = {}

    for _attempt in range(2):
        prompt = _build_blueprint_prompt(
            program_code=program_code,
            repo_slug=repo_slug,
            mvps=mvps,
            backlog_summary=backlog_summary,
            expected_epics=expected_epics,
            previous_record=prev_record,
            human_feedback=human_feedback,
            repair_errors=repair_errors,
        )
        select_spec: dict[str, Any] = {"review_tier": "top"}
        if select_family:
            select_spec["family"] = select_family
        if select_model:
            select_spec["model"] = select_model
        payload = {
            "prompt": prompt,
            "input_tiers": ["external_ok"],
            "writable_workspace": False,
            "workspace_repo": short,
            "workspace_ref": "main",
            "target_repo": repo_slug,
            "select": select_spec,
            "timeout_s": timeout_s,
            "wait_s": 60,
        }
        last_run = _agent_call_and_wait(agent_url, agent_token, payload, max_wait_s=timeout_s + 30.0)
        if last_run.get("state") != "done":
            return {
                "ok": False,
                "stage": "blueprint",
                "error": f"agent_call_failed:{last_run.get('state')}:{str(last_run.get('error') or '')[:200]}",
                "call_id": last_run.get("id"),
                "lane_key": last_run.get("lane_key"),
            }
        try:
            parsed = _extract_json_block(str(last_run.get("answer") or ""))
        except ValueError as exc:
            repair_errors = [f"invalid_json_output:{exc}"]
            continue
        ok, errs, cov = validate_blueprint_payload(parsed, expected_epics=expected_epics)
        if ok:
            validated_bp = parsed
            coverage = cov
            break
        repair_errors = errs

    if validated_bp is None:
        return {
            "ok": False,
            "stage": "blueprint",
            "error": "blueprint_validation_failed",
            "validation_errors": repair_errors or [],
            "call_id": last_run.get("id"),
            "lane_key": last_run.get("lane_key"),
        }

    if target_version is not None:
        if target_version < 1:
            raise ValueError(f"invalid_target_version:{target_version}")
        new_version = int(target_version)
    else:
        new_version = (int(prev_record.get("version") or 0) + 1) if prev_record else 1
    history = list((prev_record or {}).get("history") or [])
    now = _now_utc()
    model_used = str(last_run.get("lane_key") or select_model or "top")
    history.append({
        "version": new_version,
        "model": model_used,
        "call_id": str(last_run.get("id") or ""),
        "created_at": now,
        "revision_summary": str(validated_bp.get("revision_summary") or "Whole-App Visual Blueprint"),
    })
    record = {
        "schema_version": 1,
        "program": program_code,
        "repo": repo_slug,
        "version": new_version,
        "model": model_used,
        "call_id": str(last_run.get("id") or ""),
        "updated_at": now,
        "coverage": coverage,
        "blueprint": validated_bp,
        "history": history[-20:],
    }
    html_text = render_blueprint_html(record)
    _atomic_write_text(html_out, html_text, mode=0o644)
    pw_res = verify_blueprint_html_playwright(html_out) if verify_playwright else {"verified": False, "skipped": True}
    record["playwright_verification"] = pw_res
    record["html_path"] = str(html_out)
    record["html_sha256"] = hashlib.sha256(html_text.encode("utf-8")).hexdigest()
    _atomic_write_text(blueprint_json_out, json.dumps(record, indent=2) + "\n", mode=0o644)

    return {
        "ok": bool(pw_res.get("verified") or pw_res.get("skipped")),
        "stage": "blueprint",
        "program_code": program_code,
        "repo": repo_slug,
        "version": new_version,
        "model": model_used,
        "call_id": record["call_id"],
        "screens_count": len(validated_bp.get("screens") or []),
        "coverage_pct": coverage.get("coverage_pct", 100),
        "invariants_count": len(validated_bp.get("ui_invariants") or []),
        "blueprint_json": str(blueprint_json_out),
        "html_out": str(html_out),
        "html_sha256": record["html_sha256"],
        "playwright_verification": pw_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sov-workflow-blueprint")
    parser.add_argument("--program", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--agile-url", default="http://127.0.0.1:18780")
    parser.add_argument("--agile-token-file", required=True)
    parser.add_argument("--agent-url", default="http://127.0.0.1:18790")
    parser.add_argument("--agent-token-file", required=True)
    parser.add_argument("--blueprint-json-out", required=True)
    parser.add_argument("--html-out", required=True)
    parser.add_argument("--prior-blueprint-json", default="")
    parser.add_argument("--target-version", type=int, default=None)
    parser.add_argument("--select-family", default="google")
    parser.add_argument("--select-model", default="gemini-4-neon-high")
    parser.add_argument("--human-feedback", default="")
    parser.add_argument("--timeout-s", type=float, default=600.0)
    parser.add_argument("--skip-playwright-verify", action="store_true")
    args = parser.parse_args(argv)

    agile_tok = Path(args.agile_token_file).read_text(encoding="utf-8").strip()
    agent_tok = Path(args.agent_token_file).read_text(encoding="utf-8").strip()
    res = generate_whole_app_blueprint(
        program_code=args.program,
        repo_slug=args.repo,
        agile_url=args.agile_url,
        agile_token=agile_tok,
        agent_url=args.agent_url,
        agent_token=agent_tok,
        blueprint_json_out=Path(args.blueprint_json_out),
        html_out=Path(args.html_out),
        prior_blueprint_json=Path(args.prior_blueprint_json) if args.prior_blueprint_json else None,
        target_version=args.target_version,
        select_family=args.select_family,
        select_model=args.select_model,
        human_feedback=args.human_feedback,
        timeout_s=args.timeout_s,
        verify_playwright=not args.skip_playwright_verify,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
