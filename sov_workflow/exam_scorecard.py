"""Deterministic grounding verifier, independent PoC runner, and sov.exam.report@1 scorecard."""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_LOC_RE = re.compile(r"^([A-Za-z0-9_.-]+):([^:\s]+):(\d+)$")


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    candidates = [m.group(1) for m in _JSON_FENCE_RE.finditer(text)]
    if text.startswith("{") and text.endswith("}"):
        candidates.append(text)
    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        candidates.append(text[brace_start : brace_end + 1])
    for cand in reversed(candidates):
        try:
            parsed = json.loads(cand)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _parse_location(item: dict[str, Any]) -> tuple[str, str, int]:
    repo = str(item.get("repo") or "").strip()
    fpath = str(item.get("file") or "").strip()
    raw_line = item.get("line")
    if (not repo or not fpath) and isinstance(item.get("location"), str):
        m = _LOC_RE.match(item["location"].strip())
        if m:
            repo, fpath, raw_line = m.group(1), m.group(2), int(m.group(3))
    try:
        line_no = int(raw_line) if raw_line is not None else 0
    except (TypeError, ValueError):
        line_no = 0
    return repo, fpath, line_no


def verify_grounding(findings: list[dict[str, Any]], repos_root: Path) -> list[dict[str, Any]]:
    root, out = repos_root.resolve(), []
    for raw in findings:
        if not isinstance(raw, dict):
            continue
        repo, fpath, line_no = _parse_location(raw)
        item = {**raw, "repo": repo, "file": fpath, "line": line_no, "severity": str(raw.get("severity") or "P2").upper()}
        repo_dir = (root / repo).resolve() if repo else None
        if not repo or not fpath or line_no < 1 or repo_dir is None or not repo_dir.is_dir():
            item.update(grounded=False, grounded_snippet="", grounding_error="invalid_repo_or_line")
        elif not (target := (repo_dir / fpath).resolve()).is_relative_to(repo_dir) or not target.is_file():
            item.update(grounded=False, grounded_snippet="", grounding_error="file_not_found")
        elif line_no > len(lines := target.read_text(encoding="utf-8", errors="replace").splitlines()):
            item.update(grounded=False, grounded_snippet="", grounding_error=f"line_out_of_range:{len(lines)}")
        else:
            item.update(grounded=True, grounded_snippet=lines[line_no - 1].strip()[:200], grounding_error="")
        out.append(item)
    return out


def _run_single_poc(script_code: str, manifest_json: str, timeout_s: float) -> dict[str, Any]:
    if not script_code.strip():
        return {"confirmed": False, "returncode": None, "evidence": "", "stdout_tail": "", "stderr_tail": "empty_script"}
    with tempfile.TemporaryDirectory(prefix="sov-exam-poc-") as td:
        script_path = Path(td) / "poc.py"
        script_path.write_text(script_code, encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": td,
            "PYTHONUNBUFFERED": "1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "EXAM_MANIFEST_JSON": manifest_json,
        }
        proc = subprocess.Popen(
            [sys.executable, str(script_path)],
            cwd=td,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        t0 = time.monotonic()
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return {
                "confirmed": False,
                "returncode": None,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "evidence": "",
                "stdout_tail": "",
                "stderr_tail": f"poc_timeout_after_{timeout_s}s",
            }
        evidence = next((ln.split("POC_CONFIRMED:", 1)[1].strip()[:300] for ln in stdout.splitlines() if "POC_CONFIRMED:" in ln), "")
        return {
            "confirmed": proc.returncode == 0 and bool(evidence),
            "returncode": proc.returncode, "elapsed_s": round(time.monotonic() - t0, 3),
            "evidence": evidence, "stdout_tail": stdout[-1200:], "stderr_tail": stderr[-800:],
        }


def verify_pocs(
    pocs: list[dict[str, Any]],
    manifest: dict[str, Any],
    *,
    timeout_s: float = 25.0,
) -> list[dict[str, Any]]:
    manifest_json = json.dumps(manifest)
    results: list[dict[str, Any]] = []
    for idx, raw in enumerate(pocs):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item.setdefault("id", f"POC-{idx + 1:02d}")
        code = str(item.get("script") or item.get("code") or "")
        run = _run_single_poc(code, manifest_json, timeout_s)
        item["verification"] = run
        item["confirmed"] = bool(run["confirmed"])
        results.append(item)
    return results


def build_exam_report(
    *,
    selector: dict[str, Any],
    repos: list[str],
    mode: str,
    stage1_meta: dict[str, Any],
    stage2_meta: dict[str, Any],
    grounded_findings: list[dict[str, Any]],
    verified_pocs: list[dict[str, Any]],
    wall_time_s: float,
    stage_errors: list[str] | None = None,
    stage2_fallback_used: bool = False,
    stage2_executed_by: str = "",
) -> dict[str, Any]:
    errors = list(stage_errors or [])
    stage1_ok = str(stage1_meta.get("state") or "") == "done" and not any(e.startswith("stage1") for e in errors)
    stage2_ok = str(stage2_meta.get("state") or "") == "done" and not any(e.startswith(("stage2", "stage 2")) for e in errors)
    refused = any("refused by provider" in e for e in errors)
    status = "ok" if not errors else ("incomplete" if (stage1_ok or stage2_ok or refused) else "failed")
    exec_by = stage2_executed_by or str(stage2_meta.get("lane_key") or stage2_meta.get("family") or "")
    confirmed_live, unreproduced_pocs = [p for p in verified_pocs if p.get("confirmed")], [p for p in verified_pocs if not p.get("confirmed")]
    confirmed_ids = {str(p.get("finding_id") or "") for p in confirmed_live if p.get("finding_id")}
    verified_static = [f for f in grounded_findings if f.get("grounded") and str(f.get("id") or "") not in confirmed_ids]
    ungrounded = [f for f in grounded_findings if not f.get("grounded")]
    by_sev = {"P0": 0, "P1": 0, "P2": 0}
    for bug in confirmed_live:
        sev = str(bug.get("severity") or "P2").upper()
        by_sev[sev] = by_sev.get(sev, 0) + 1
    total_static, grounded_n, total_pocs = len(grounded_findings), sum(1 for f in grounded_findings if f.get("grounded")), len(verified_pocs)
    scorecard = {
        "status": status,
        "errors": errors,
        "selector": selector,
        "lane_key": stage1_meta.get("lane_key") or stage2_meta.get("lane_key") or "",
        "family": stage1_meta.get("family") or stage2_meta.get("family") or "",
        "stage2_fallback_used": bool(stage2_fallback_used),
        "stage2_executed_by": exec_by,
        "repos": repos,
        "mode": mode,
        "confirmed_live_total": len(confirmed_live),
        "confirmed_live_by_severity": by_sev,
        "verified_static_total": len(verified_static),
        "ungrounded_static_total": len(ungrounded),
        "unreproduced_poc_total": len(unreproduced_pocs),
        "grounding_rate_pct": round((grounded_n / total_static) * 100.0, 1) if total_static else 0.0,
        "poc_repro_rate_pct": round((len(confirmed_live) / total_pocs) * 100.0, 1) if total_pocs else 0.0,
        "wall_time_s": round(wall_time_s, 2),
        "input_tokens": int(stage1_meta.get("input_tokens") or 0) + int(stage2_meta.get("input_tokens") or 0),
        "output_tokens": int(stage1_meta.get("output_tokens") or 0) + int(stage2_meta.get("output_tokens") or 0),
    }
    return {
        "schema_version": "sov.exam.report@1",
        "status": status,
        "errors": errors,
        "stage2_fallback_used": bool(stage2_fallback_used),
        "stage2_executed_by": exec_by,
        "scorecard": scorecard,
        "stage1_meta": stage1_meta,
        "stage2_meta": stage2_meta,
        "confirmed_live_bugs": confirmed_live,
        "verified_static_findings": verified_static,
        "ungrounded_or_unreproduced": {"static": ungrounded, "pocs": unreproduced_pocs},
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    sc = report.get("scorecard") or {}
    sev = sc.get("confirmed_live_by_severity") or {}
    status = str(report.get("status") or sc.get("status") or "ok")
    lines = [
        f"# SovWorks Deep Exam Report (`{sc.get('lane_key') or sc.get('selector')}`)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| **Status** | `{status}` |",
        f"| **Lane / Family** | `{sc.get('lane_key')}` (`{sc.get('family')}`) |",
        f"| **Repos / Mode** | `{', '.join(sc.get('repos') or [])}` (`{sc.get('mode')}`) |",
        f"| **Confirmed Live Bugs** | **{sc.get('confirmed_live_total', 0)}** (P0: {sev.get('P0', 0)}, P1: {sev.get('P1', 0)}, P2: {sev.get('P2', 0)}) |",
        f"| **Verified Static Findings** | {sc.get('verified_static_total', 0)} (grounding: {sc.get('grounding_rate_pct', 0)}%) |",
        f"| **False Positives / Noise** | {sc.get('ungrounded_static_total', 0)} ungrounded + {sc.get('unreproduced_poc_total', 0)} unreproduced PoCs |",
        f"| **Wall Time / Tokens** | {sc.get('wall_time_s', 0)}s · {sc.get('input_tokens', 0)} in / {sc.get('output_tokens', 0)} out |",
        "",
    ]
    if report.get("stage2_fallback_used") or sc.get("stage2_fallback_used"):
        exec_by = report.get("stage2_executed_by") or sc.get("stage2_executed_by") or "unknown"
        lines.extend([f"- **Stage 2 Fallback:** executed by `{exec_by}` after primary provider refusal.", ""])
    errors = list(report.get("errors") or sc.get("errors") or [])
    if errors:
        lines.append("## Incomplete / Stage Errors")
        for err in errors:
            lines.append(f"- {err}")
        lines.append("")
    lines.append("## Confirmed Live Bugs (Independent PoC Verified)")
    live = report.get("confirmed_live_bugs") or []
    if not live:
        lines.append("- None confirmed against the fresh throwaway stack.")
    for bug in live:
        ver = bug.get("verification") or {}
        lines.append(
            f"- **[{bug.get('severity', 'P2')}] {bug.get('title', bug.get('id'))}** — `{ver.get('evidence', '')}`"
        )
    lines.extend(["", "## Verified Static Findings & Drift (`file:line` Grounded)"])
    static = report.get("verified_static_findings") or []
    if not static:
        lines.append("- None.")
    for item in static:
        loc = f"{item.get('repo')}:{item.get('file')}:{item.get('line')}"
        lines.append(f"- **[{item.get('severity', 'P2')}] {item.get('title')}** (`{loc}`): {item.get('trace', '')}")
    return "\n".join(lines) + "\n"


def _compare_row(rep: dict[str, Any]) -> dict[str, Any]:
    sc = rep.get("scorecard") or {}
    sev = sc.get("confirmed_live_by_severity") or {}
    return {
        "status": str(rep.get("status") or sc.get("status") or "ok"),
        "lane_key": sc.get("lane_key") or str(sc.get("selector")),
        "family": sc.get("family") or "",
        "confirmed_live": int(sc.get("confirmed_live_total") or 0),
        "p0": int(sev.get("P0") or 0),
        "p1": int(sev.get("P1") or 0),
        "verified_static": int(sc.get("verified_static_total") or 0),
        "noise": int(sc.get("ungrounded_static_total") or 0) + int(sc.get("unreproduced_poc_total") or 0),
        "grounding_pct": float(sc.get("grounding_rate_pct") or 0.0),
        "wall_time_s": float(sc.get("wall_time_s") or 0.0),
    }


def compare_exam_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [_compare_row(rep) for rep in reports]
    rows.sort(
        key=lambda r: (
            0 if r["status"] == "ok" else 1,
            -r["confirmed_live"],
            -r["p0"],
            -r["verified_static"],
            r["noise"],
            r["wall_time_s"],
        )
    )
    return {"schema_version": "sov.exam.compare@1", "rows": rows}


def render_comparison_markdown(comp: dict[str, Any]) -> str:
    lines = [
        "# SovWorks Exam — Model Comparison",
        "",
        "| Rank | Status | Lane | Family | Confirmed Live (P0/P1) | Verified Static | Noise | Grounding % | Time (s) |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for idx, row in enumerate(comp.get("rows") or [], start=1):
        lines.append(
            f"| {idx} | `{row.get('status', 'ok')}` | `{row['lane_key']}` | `{row['family']}` | **{row['confirmed_live']}** ({row['p0']}/{row['p1']}) "
            f"| {row['verified_static']} | {row['noise']} | {row['grounding_pct']}% | {row['wall_time_s']} |"
        )
    return "\n".join(lines) + "\n"
