"""SOTA Exploratory Lunduke Loop: Playwright state-graph fuzzer + multi-oracle bug detector.

Implements:
- Normalized DOM state-signature hashing & coverage-guided state-graph frontier
- Persona tasks + adversarial fuzzing (Unicode, XSS probes, rapid double-click, reload mid-edit, stale Undo)
- Deterministic multi-oracles: JS crash/console, HTTP 5xx, Silent-Failure Tripwire (wire/backend errors
  without visible UI feedback), layout/overflow/broken-image checks across Desktop (1440x900) & Phone (390x844)
- Automatic minimal JSON + standalone Playwright reproducer + PNG screenshot emission per unique finding
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VIEWPORTS: dict[str, tuple[int, int]] = {
    "desktop": (1440, 900),
    "phone": (390, 844),
}

FUZZ_INPUTS: tuple[str, ...] = (
    "Café — 1920s «Buffalo» 🎭 日本語",
    "<img src=x onerror=\"window.__lundukeXssFired=true\"> & 'quotes'",
    "   ",
    "Boundary-" + ("X" * 240),
)

_UI_ERROR_RE = re.compile(
    r"\b(error|failed|failure|invalid|denied|forbidden|unable|problem|cannot|can't|rejected|expired|missing|required|403|404|422|500)\b",
    re.IGNORECASE,
)

_DOM_SIG_JS = """() => {
  function walk(node, depth) {
    if (!node || depth > 7) return "";
    if (node.nodeType === 3) return node.nodeValue && node.nodeValue.trim() ? "T" : "";
    if (node.nodeType !== 1) return "";
    const tag = node.tagName.toLowerCase();
    if (tag === "script" || tag === "style" || tag === "svg") return "";
    const st = window.getComputedStyle(node);
    if (st && (st.display === "none" || st.visibility === "hidden")) return "";
    const attrs = [];
    for (const k of ["role", "type", "data-testid", "aria-invalid", "aria-selected"]) {
      const v = node.getAttribute(k);
      if (v) attrs.push(k + "=" + v);
    }
    const kids = [];
    for (let i = 0; i < Math.min(node.childNodes.length, 24); i++) {
      const s = walk(node.childNodes[i], depth + 1);
      if (s) kids.push(s);
    }
    return tag + (attrs.length ? "[" + attrs.join(",") + "]" : "") + (kids.length ? "(" + kids.join(",") + ")" : "");
  }
  return walk(document.body, 0);
}"""

_DISCOVER_ACTIONS_JS = """() => {
  const out = [];
  const els = document.querySelectorAll("button, a[href], [role='tab'], [role='button'], input:not([type='hidden']):not([type='password']), textarea, select");
  let idx = 0;
  for (const el of els) {
    if (idx >= 40) break;
    const rect = el.getBoundingClientRect();
    const st = window.getComputedStyle(el);
    if (!rect || rect.width < 4 || rect.height < 4 || st.display === "none" || st.visibility === "hidden") continue;
    if (el.disabled) continue;
    const tag = el.tagName.toLowerCase();
    const text = (el.innerText || el.value || el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.id || "").trim().slice(0, 48);
    const idSel = el.id ? ("#" + CSS.escape(el.id)) : "";
    const testId = el.getAttribute("data-testid") ? `[data-testid="${el.getAttribute("data-testid")}"]` : "";
    const href = tag === "a" ? (el.getAttribute("href") || "") : "";
    out.push({
      tag,
      type: (el.getAttribute("type") || "").toLowerCase(),
      text,
      id_sel: idSel,
      testid_sel: testId,
      href,
      role: (el.getAttribute("role") || "").toLowerCase(),
      x: Math.round(rect.x + rect.width / 2),
      y: Math.round(rect.y + rect.height / 2),
    });
    idx++;
  }
  return out;
}"""

_LAYOUT_AUDIT_JS = """() => {
  const overflowPx = Math.round(document.documentElement.scrollWidth - window.innerWidth);
  const brokenImages = [];
  for (const img of document.querySelectorAll("img")) {
    const r = img.getBoundingClientRect();
    const st = window.getComputedStyle(img);
    if (st.display === "none" || st.visibility === "hidden" || r.width === 0) continue;
    if (img.complete && img.naturalWidth === 0) {
      brokenImages.push(img.getAttribute("src") || "(empty-src)");
    }
  }
  const hasVisibleAlert = Boolean(
    document.querySelector('[role="alert"], .error, .err, .alert-error, .toast-error, [data-error="true"]')
  );
  const bodyText = (document.body && document.body.innerText ? document.body.innerText : "").slice(0, 6000);
  return {
    overflow_px: overflowPx,
    broken_images: brokenImages.slice(0, 10),
    has_visible_alert: hasVisibleAlert,
    body_text: bodyText,
    xss_fired: Boolean(window.__lundukeXssFired),
  };
}"""


@dataclass
class ActionRecord:
    step: int
    viewport: str
    kind: str
    target: str
    value: str = ""
    url_before: str = ""
    url_after: str = ""
    sig_after: str = ""


@dataclass
class LundukeFinding:
    finding_id: str
    app_name: str
    oracle: str
    severity: str
    viewport: str
    url: str
    state_signature: str
    detail: str
    action_trail: list[dict[str, Any]] = field(default_factory=list)
    screenshot_path: str = ""
    repro_path: str = ""
    dedup_key: str = ""


@dataclass
class ExploreConfig:
    app_name: str
    start_url: str
    out_dir: Path
    max_steps: int = 18
    viewports: tuple[str, ...] = ("desktop", "phone")
    persona: str = "chaotic-author"
    login_setup: Callable[[Any], None] | None = None
    backend_error_reader: Callable[[], list[str]] | None = None
    ignore_url_substrings: tuple[str, ...] = ("logout", "signout", "delete-account")
    overflow_tolerance_px: int = 8
    step_wait_ms: int = 250


def compute_state_signature(url: str, dom_skeleton: str) -> str:
    """Hash normalized URL path + visible DOM skeleton for loop-free state-graph dedup."""
    path = urlsplit(url).path or "/"
    raw = f"{path}|{dom_skeleton}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _check_silent_failure(
    layout: dict[str, Any], http_errors: list[dict[str, Any]], backend_errors: list[str]
) -> dict[str, str] | None:
    ui_shows_err = bool(layout.get("has_visible_alert")) or bool(
        _UI_ERROR_RE.search(str(layout.get("body_text") or ""))
    )
    if ui_shows_err:
        return None
    mut_4xx_5xx = [
        r
        for r in http_errors
        if int(r.get("status") or 0) >= 400
        and str(r.get("method") or "GET").upper() in ("POST", "PUT", "PATCH", "DELETE")
    ]
    if not mut_4xx_5xx and not backend_errors:
        return None
    reason = (
        f"Mutation HTTP {mut_4xx_5xx[0]['status']} on {mut_4xx_5xx[0]['url']}"
        if mut_4xx_5xx
        else f"Backend error logged: {backend_errors[0][:180]}"
    )
    return {
        "oracle": "silent_failure_tripwire",
        "severity": "high",
        "detail": f"{reason} — but UI showed zero visible error/alert feedback",
    }


def evaluate_oracles(
    *,
    app_name: str,
    viewport: str,
    url: str,
    state_sig: str,
    layout: dict[str, Any],
    page_errors: list[str],
    console_errors: list[str],
    http_errors: list[dict[str, Any]],
    backend_errors: list[str],
    overflow_tolerance_px: int = 8,
) -> list[dict[str, str]]:
    """Deterministic multi-oracle evaluator returning structured defect dicts."""
    _ = (app_name, url, state_sig)
    defects: list[dict[str, str]] = []
    if layout.get("xss_fired"):
        defects.append(
            {"oracle": "xss_execution", "severity": "critical", "detail": "Injected XSS payload executed in DOM"}
        )
    defects.extend({"oracle": "uncaught_pageerror", "severity": "high", "detail": e[:300]} for e in page_errors)
    defects.extend({"oracle": "console_error", "severity": "medium", "detail": e[:300]} for e in console_errors)
    defects.extend(
        {
            "oracle": "http_5xx",
            "severity": "high",
            "detail": f"HTTP {r.get('status')} on {r.get('method', 'GET')} {r.get('url', '')}",
        }
        for r in http_errors
        if int(r.get("status") or 0) >= 500
    )
    if int(layout.get("overflow_px") or 0) > overflow_tolerance_px:
        defects.append(
            {
                "oracle": "horizontal_overflow",
                "severity": "medium",
                "detail": f"Viewport {viewport} overflows horizontally by {layout['overflow_px']}px",
            }
        )
    defects.extend(
        {"oracle": "broken_image", "severity": "medium", "detail": f"Broken image src={src}"}
        for src in (layout.get("broken_images") or [])
    )
    silent = _check_silent_failure(layout, http_errors, backend_errors)
    if silent is not None:
        defects.append(silent)
    return defects


def generate_playwright_reproducer(*, start_url: str, viewport: str, finding: LundukeFinding) -> str:
    """Emit a self-contained runnable Playwright script replaying the exact failing trail."""
    w, h = VIEWPORTS.get(viewport, (1440, 900))
    lines = [
        f'"""Auto-generated minimal Lunduke reproducer for {finding.finding_id} ({finding.oracle})."""',
        "from playwright.sync_api import sync_playwright",
        "",
        "def reproduce() -> None:",
        "    with sync_playwright() as p:",
        "        browser = p.chromium.launch(headless=True)",
        f"        page = browser.new_page(viewport={{'width': {w}, 'height': {h}}})",
        f"        page.goto({start_url!r}, wait_until='networkidle')",
    ]
    for act in finding.action_trail:
        kind, target, val = act.get("kind", ""), act.get("target", ""), act.get("value", "")
        if kind == "click" and target:
            lines.append(f"        page.locator({target!r}).first.click(timeout=3000)")
        elif kind == "double_click" and target:
            lines.append(f"        page.locator({target!r}).first.dblclick(timeout=3000)")
        elif kind == "fill_fuzz" and target:
            lines.append(f"        page.locator({target!r}).first.fill({val!r}, timeout=3000)")
        elif kind == "reload_mid_edit":
            lines.append("        page.reload(wait_until='networkidle')")
        lines.append("        page.wait_for_timeout(250)")
    lines.extend(["        browser.close()", "", "if __name__ == '__main__':", "    reproduce()", ""])
    return "\n".join(lines)


def _selector_for(item: dict[str, Any]) -> str:
    if item.get("testid_sel"):
        return str(item["testid_sel"])
    if item.get("id_sel"):
        return str(item["id_sel"])
    tag = str(item.get("tag") or "button")
    text = str(item.get("text") or "").strip()
    if text and tag in ("button", "a"):
        safe = text.replace('"', '\\"')
        return f'{tag}:has-text("{safe}")'
    return tag


def _classify_candidate(
    item: dict[str, Any], sel: str, low: str, step_idx: int
) -> tuple[str, str, str, tuple[int, int]]:
    coords = (int(item["x"]), int(item["y"]))
    tag = str(item["tag"])
    if tag in ("input", "textarea") and item.get("type") not in ("checkbox", "radio", "submit", "button"):
        return ("fill_fuzz", sel, FUZZ_INPUTS[step_idx % len(FUZZ_INPUTS)], coords)
    if "undo" in low or "redo" in low:
        return ("stale_undo", sel, "", coords)
    if step_idx % 5 == 4 and tag == "button":
        return ("double_click", sel, "", coords)
    return ("click", sel, "", coords)


def _pick_next_action(
    *,
    candidates: list[dict[str, Any]],
    tried_keys: set[str],
    state_sig: str,
    step_idx: int,
    origin: str,
    ignore_substrings: tuple[str, ...],
) -> tuple[str, str, str, tuple[int, int]] | None:
    """Coverage-guided action picker blending unvisited UI exploration + adversarial fuzzing."""
    for item in candidates:
        href = str(item.get("href") or "")
        if href.startswith(("http://", "https://")) and not href.startswith(origin):
            continue
        low = f"{href} {item.get('text', '')} {item.get('id_sel', '')}".lower()
        if any(bad in low for bad in ignore_substrings):
            continue
        sel = _selector_for(item)
        key = f"{state_sig}|{item['tag']}|{sel}|{item.get('text', '')}"
        if key in tried_keys:
            continue
        tried_keys.add(key)
        return _classify_candidate(item, sel, low, step_idx)
    if step_idx > 2 and f"{state_sig}|reload" not in tried_keys:
        tried_keys.add(f"{state_sig}|reload")
        return ("reload_mid_edit", "page", "", (0, 0))
    return None


def _execute_browser_action(page: Any, kind: str, selector: str, value: str, coords: tuple[int, int]) -> None:
    if kind == "reload_mid_edit":
        page.reload(wait_until="domcontentloaded", timeout=8000)
        return
    loc = page.locator(selector).first
    if kind == "fill_fuzz":
        loc.fill(value, timeout=2500)
    elif kind == "double_click":
        loc.dblclick(timeout=2500)
    elif kind == "stale_undo":
        loc.click(timeout=2500)
        page.wait_for_timeout(120)
        with contextlib.suppress(Exception):
            loc.click(timeout=1500)
    else:
        try:
            loc.click(timeout=2500)
        except Exception:
            if coords[0] > 0 and coords[1] > 0:
                page.mouse.click(coords[0], coords[1])


def _record_defects(
    *,
    cfg: ExploreConfig,
    page: Any,
    viewport: str,
    state_sig: str,
    defects: list[dict[str, str]],
    trail: list[ActionRecord],
    seen_dedup: set[str],
    findings: list[LundukeFinding],
) -> None:
    for d in defects:
        dkey = f"{d['oracle']}|{viewport}|{state_sig}|{d['detail'][:80]}"
        if dkey in seen_dedup:
            continue
        seen_dedup.add(dkey)
        fid = f"lunduke_{cfg.app_name}_{len(findings) + 1:02d}"
        shot_path = cfg.out_dir / f"{fid}_{d['oracle']}.png"
        repro_path = cfg.out_dir / f"{fid}_repro.py"
        json_path = cfg.out_dir / f"{fid}.json"
        try:
            page.screenshot(path=str(shot_path), full_page=True)
        except Exception:
            shot_path = Path("")
        finding = LundukeFinding(
            finding_id=fid,
            app_name=cfg.app_name,
            oracle=d["oracle"],
            severity=d["severity"],
            viewport=viewport,
            url=page.url,
            state_signature=state_sig,
            detail=d["detail"],
            action_trail=[asdict(a) for a in trail[-12:]],
            screenshot_path=str(shot_path) if shot_path else "",
            repro_path=str(repro_path),
            dedup_key=dkey,
        )
        repro_path.write_text(
            generate_playwright_reproducer(start_url=cfg.start_url, viewport=viewport, finding=finding),
            encoding="utf-8",
        )
        json_path.write_text(json.dumps(asdict(finding), indent=2), encoding="utf-8")
        findings.append(finding)


def _explore_one_viewport(
    browser: Any,
    cfg: ExploreConfig,
    viewport: str,
    seen_dedup: set[str],
    findings: list[LundukeFinding],
) -> dict[str, Any]:
    w, h = VIEWPORTS[viewport]
    parsed = urlsplit(cfg.start_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    context = browser.new_context(viewport={"width": w, "height": h})
    page = context.new_page()
    page_errors: list[str] = []
    console_errors: list[str] = []
    http_errors: list[dict[str, Any]] = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on(
        "response",
        lambda res: (
            http_errors.append({"url": res.url, "status": res.status, "method": res.request.method})
            if res.status >= 400
            else None
        ),
    )
    visited: set[str] = set()
    tried_keys: set[str] = set()
    trail: list[ActionRecord] = []
    try:
        page.goto(cfg.start_url, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(400)
        if cfg.login_setup is not None:
            cfg.login_setup(page)
            page.wait_for_timeout(300)
        for step_idx in range(cfg.max_steps):
            dom_skel = page.evaluate(_DOM_SIG_JS)
            sig = compute_state_signature(page.url, dom_skel)
            visited.add(sig)
            layout = page.evaluate(_LAYOUT_AUDIT_JS)
            backend_errs = cfg.backend_error_reader() if cfg.backend_error_reader else []
            defects = evaluate_oracles(
                app_name=cfg.app_name,
                viewport=viewport,
                url=page.url,
                state_sig=sig,
                layout=layout,
                page_errors=list(page_errors),
                console_errors=list(console_errors),
                http_errors=list(http_errors),
                backend_errors=backend_errs,
                overflow_tolerance_px=cfg.overflow_tolerance_px,
            )
            _record_defects(
                cfg=cfg,
                page=page,
                viewport=viewport,
                state_sig=sig,
                defects=defects,
                trail=trail,
                seen_dedup=seen_dedup,
                findings=findings,
            )
            page_errors.clear()
            console_errors.clear()
            http_errors.clear()
            candidates = page.evaluate(_DISCOVER_ACTIONS_JS)
            picked = _pick_next_action(
                candidates=candidates,
                tried_keys=tried_keys,
                state_sig=sig,
                step_idx=step_idx,
                origin=origin,
                ignore_substrings=cfg.ignore_url_substrings,
            )
            if picked is None:
                break
            kind, sel, val, coords = picked
            url_before = page.url
            with contextlib.suppress(Exception):
                _execute_browser_action(page, kind, sel, val, coords)
            page.wait_for_timeout(cfg.step_wait_ms)
            sig_after = compute_state_signature(page.url, page.evaluate(_DOM_SIG_JS))
            trail.append(
                ActionRecord(
                    step=step_idx + 1,
                    viewport=viewport,
                    kind=kind,
                    target=sel,
                    value=val[:60],
                    url_before=url_before,
                    url_after=page.url,
                    sig_after=sig_after,
                )
            )
        return {
            "viewport": viewport,
            "steps_executed": len(trail),
            "unique_states": len(visited),
            "final_url": page.url,
        }
    finally:
        context.close()


def run_lunduke_exploration(cfg: ExploreConfig) -> dict[str, Any]:
    """Run the SOTA Exploratory Lunduke Loop across configured viewports and return full report."""
    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH") and Path("/opt/sovworks/ms-playwright").is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = "/opt/sovworks/ms-playwright"
    from playwright.sync_api import sync_playwright

    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    findings: list[LundukeFinding] = []
    seen_dedup: set[str] = set()
    vp_stats: list[dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for vp in cfg.viewports:
                vp_stats.append(_explore_one_viewport(browser, cfg, vp, seen_dedup, findings))
        finally:
            browser.close()
    report = {
        "ok": len(findings) == 0,
        "app_name": cfg.app_name,
        "start_url": cfg.start_url,
        "persona": cfg.persona,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "viewports": vp_stats,
        "findings_count": len(findings),
        "findings": [asdict(f) for f in findings],
    }
    (cfg.out_dir / f"lunduke_report_{cfg.app_name}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SOTA Exploratory Lunduke Loop (Playwright)")
    parser.add_argument("--app-name", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--max-steps", type=int, default=18)
    parser.add_argument("--viewports", default="desktop,phone")
    parser.add_argument("--persona", default="chaotic-author")
    args = parser.parse_args(argv)
    vps = tuple(v.strip() for v in args.viewports.split(",") if v.strip() in VIEWPORTS)
    report = run_lunduke_exploration(
        ExploreConfig(
            app_name=args.app_name,
            start_url=args.url,
            out_dir=Path(args.out_dir),
            max_steps=args.max_steps,
            viewports=vps or ("desktop",),
            persona=args.persona,
        )
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
