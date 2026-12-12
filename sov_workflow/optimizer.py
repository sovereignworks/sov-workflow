"""Lane-agnostic bounded hill-climbing optimizer (`sov-opt`) with immutable verification."""
from __future__ import annotations

import argparse
import difflib
import json
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .exam_runner import DEFAULT_AGENT_URL, load_agent_token, submit_agent_call
from .exam_scorecard import extract_json_payload

_METRIC_RE = re.compile(r"(?m)^METRIC:\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*$")
_FORBIDDEN_SEGMENTS = frozenset({".git", ".github", ".sovworks"})


def _normalize_rel(path_str: str) -> str:
    raw = path_str.strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        raise ValueError(f"invalid_target_path:{path_str}")
    while raw.startswith("./"):
        raw = raw[2:]
    parts = [p for p in raw.split("/") if p]
    if not parts or ".." in parts or any(p in _FORBIDDEN_SEGMENTS for p in parts):
        raise ValueError(f"invalid_target_path:{path_str}")
    return "/".join(parts)


def _run_cmd(cmd: list[str], cwd: Path, timeout_s: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_s, check=False)
        return proc.returncode, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, f"command_timeout:{timeout_s}s"


def _parse_metric_and_profile(output: str) -> tuple[float | None, str]:
    matches = _METRIC_RE.findall(output)
    metric = float(matches[-1]) if matches else None
    prof_idx = output.find("PROFILE:")
    profile = output[prof_idx + len("PROFILE:") :].strip()[:2400] if prof_idx >= 0 else ""
    return metric, profile


def evaluate_candidate(
    workdir: Path,
    *,
    test_cmd: list[str],
    bench_cmd: list[str],
    trials: int = 3,
    warmup: int = 1,
    cmd_timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Run immutable correctness tests, then warmup + N benchmark trials returning median metric."""
    t_rc, t_out = _run_cmd(test_cmd, workdir, cmd_timeout_s)
    if t_rc != 0:
        return {"ok": False, "stage": "test", "error": t_out[-1200:], "metric": None, "profile": ""}
    for _ in range(max(0, warmup)):
        w_rc, w_out = _run_cmd(bench_cmd, workdir, cmd_timeout_s)
        if w_rc != 0:
            return {"ok": False, "stage": "warmup", "error": w_out[-1200:], "metric": None, "profile": ""}
    samples: list[float] = []
    profile = ""
    for _ in range(max(1, trials)):
        b_rc, b_out = _run_cmd(bench_cmd, workdir, cmd_timeout_s)
        if b_rc != 0:
            return {"ok": False, "stage": "bench", "error": b_out[-1200:], "metric": None, "profile": ""}
        val, prof = _parse_metric_and_profile(b_out)
        if val is None:
            return {"ok": False, "stage": "bench_parse", "error": f"missing_METRIC_line:{b_out[-400:]}", "metric": None, "profile": ""}
        samples.append(val)
        if prof:
            profile = prof
    return {"ok": True, "stage": "done", "metric": float(statistics.median(samples)), "samples": samples, "profile": profile}


def _is_improvement(candidate: float, best: float, *, direction: str, min_gain_pct: float) -> bool:
    if best == 0.0:
        return candidate < best if direction == "lower" else candidate > best
    factor = max(0.0, min_gain_pct) / 100.0
    if direction == "lower":
        return candidate <= best * (1.0 - factor)
    return candidate >= best * (1.0 + factor)


def _gain_factor(baseline: float, current: float, *, direction: str) -> float:
    if direction == "lower":
        return round(baseline / current, 3) if current > 0 else 0.0
    return round(current / baseline, 3) if baseline > 0 else 0.0


def build_opt_prompt(
    *,
    goal: str,
    direction: str,
    round_num: int,
    max_rounds: int,
    baseline_metric: float,
    best_metric: float,
    profile_text: str,
    files: dict[str, str],
    history: list[dict[str, Any]],
) -> str:
    hist_lines = [
        f"- Round {h['round']} [{h['decision']}]: {h.get('hypothesis', '')} -> metric={h.get('metric')} ({h.get('detail', '')[:160]})"
        for h in history[-8:]
    ]
    file_blocks = "\n\n".join(f"### FILE: {rel}\n```python\n{src}\n```" for rel, src in files.items())
    return (
        f"You are an elite performance & systems optimizer in Round {round_num}/{max_rounds} of an automated hill-climbing loop.\n"
        f"GOAL: {goal}\n"
        f"METRIC DIRECTION: {'LOWER is better' if direction == 'lower' else 'HIGHER is better'} "
        f"(baseline={baseline_metric:.4f}, current_best={best_metric:.4f}, current_gain={_gain_factor(baseline_metric, best_metric, direction=direction):.2f}x).\n"
        "STRICT ANTI-CHEAT RULES:\n"
        "1. You may ONLY edit the listed target file(s). Never modify tests, benchmarks, or skip real computation.\n"
        "2. Preserve exact public behavior, determinism, and output equivalence — an immutable verifier tests every edit.\n"
        "3. Think boldly: algorithmic/data-structure improvements, vectorization/C-backed Pillow/stdlib ops, LUTs, caching, "
        "multiprocessing/threading, eliminating inner Python pixel/geometry loops — not cosmetic micro-edits.\n"
        "4. Do NOT repeat failed hypotheses from prior rounds.\n"
        f"\nCURRENT PROFILER HOTSPOTS:\n{profile_text or '(none)'}\n"
        f"\nPRIOR ROUNDS:\n{chr(10).join(hist_lines) if hist_lines else '(none yet)'}\n"
        f"\nCURRENT BEST SOURCE FILES:\n{file_blocks}\n\n"
        "Return ONLY a single JSON object inside ```json ... ``` with full updated file contents for each edited file:\n"
        '{"hypothesis":"one concise sentence describing the algorithmic optimization",'
        '"edits":[{"path":"relative/path.py","content":"<full updated file text>"}]}\n'
    )


def _apply_edits(workdir: Path, edits: Any, allowed: set[str]) -> tuple[list[str], str]:
    if not isinstance(edits, list) or not edits:
        return [], "no_edits_returned"
    staged: list[tuple[str, str]] = []
    for item in edits:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str):
            return [], "malformed_edit_entry"
        try:
            rel = _normalize_rel(item["path"])
        except ValueError as exc:
            return [], str(exc)
        if rel not in allowed:
            return [], f"disallowed_target_path:{rel}"
        staged.append((rel, item["content"]))
    changed: list[str] = []
    for rel, content in staged:
        dst = (workdir / rel).resolve()
        if not dst.is_relative_to(workdir.resolve()) or dst.is_symlink():
            return [], f"unsafe_write_target:{rel}"
        dst.write_text(content, encoding="utf-8")
        changed.append(rel)
    return changed, ""


def _restore_files(workdir: Path, snapshot: dict[str, str]) -> None:
    for rel, content in snapshot.items():
        (workdir / rel).write_text(content, encoding="utf-8")


def _unified_diff(baseline: dict[str, str], best: dict[str, str]) -> str:
    chunks: list[str] = []
    for rel in sorted(baseline):
        if baseline[rel] != best[rel]:
            diff = difflib.unified_diff(
                baseline[rel].splitlines(keepends=True),
                best[rel].splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
            chunks.append("".join(diff))
    return "\n".join(chunks)


def _execute_opt_round(
    workdir: Path,
    *,
    rnd: int,
    max_rounds: int,
    goal: str,
    direction: str,
    min_gain_pct: float,
    baseline_metric: float,
    best_metric: float,
    best_profile: str,
    best_files: dict[str, str],
    allowed: set[str],
    history: list[dict[str, Any]],
    select: dict[str, Any],
    agent_url: str,
    token: str,
    deadline_s: float,
    test_cmd: list[str],
    bench_cmd: list[str],
    trials: int,
    warmup: int,
    cmd_timeout_s: float,
    call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]],
) -> tuple[dict[str, Any], float, str, dict[str, str]]:
    r_t0 = time.monotonic()
    prompt = build_opt_prompt(
        goal=goal, direction=direction, round_num=rnd, max_rounds=max_rounds,
        baseline_metric=baseline_metric, best_metric=best_metric, profile_text=best_profile,
        files=best_files, history=history,
    )
    try:
        res = call_fn(
            agent_url, token,
            {"prompt": prompt, "select": select, "workspace_mode": "none", "deadline_s": int(deadline_s), "wait_s": 0},
        )
    except Exception as exc:
        entry = {"round": rnd, "decision": "reverted_agent_error", "hypothesis": "", "metric": None, "detail": f"exception:{exc}"[:240], "elapsed_s": round(time.monotonic() - r_t0, 2)}
        return entry, best_metric, best_profile, best_files
    if res.get("state") != "done":
        entry = {"round": rnd, "decision": "reverted_agent_error", "hypothesis": "", "metric": None, "detail": f"{res.get('state')}:{res.get('error', '')}", "elapsed_s": round(time.monotonic() - r_t0, 2)}
        return entry, best_metric, best_profile, best_files
    parsed = extract_json_payload(str(res.get("answer") or ""))
    if not isinstance(parsed, dict) or not parsed:
        entry = {"round": rnd, "decision": "reverted_bad_json", "hypothesis": "", "metric": None, "detail": "empty_or_invalid_json", "elapsed_s": round(time.monotonic() - r_t0, 2)}
        return entry, best_metric, best_profile, best_files
    hyp = str(parsed.get("hypothesis") or "").strip()[:240]
    changed, e_err = _apply_edits(workdir, parsed.get("edits"), allowed)
    if e_err:
        _restore_files(workdir, best_files)
        entry = {"round": rnd, "decision": "reverted_disallowed_path", "hypothesis": hyp, "metric": None, "detail": e_err, "elapsed_s": round(time.monotonic() - r_t0, 2)}
        return entry, best_metric, best_profile, best_files
    ev = evaluate_candidate(workdir, test_cmd=test_cmd, bench_cmd=bench_cmd, trials=trials, warmup=warmup, cmd_timeout_s=cmd_timeout_s)
    if not ev["ok"]:
        _restore_files(workdir, best_files)
        entry = {"round": rnd, "decision": f"reverted_{ev['stage']}_failed", "hypothesis": hyp, "metric": None, "detail": str(ev.get("error", ""))[:240], "elapsed_s": round(time.monotonic() - r_t0, 2)}
        return entry, best_metric, best_profile, best_files
    cand_m = float(ev["metric"])
    if _is_improvement(cand_m, best_metric, direction=direction, min_gain_pct=min_gain_pct):
        new_files = {rel: (workdir / rel).read_text(encoding="utf-8") for rel in best_files}
        entry = {
            "round": rnd, "decision": "kept", "hypothesis": hyp, "changed_files": changed,
            "metric": round(cand_m, 4), "gain_vs_baseline": _gain_factor(baseline_metric, cand_m, direction=direction),
            "detail": f"improved {best_metric:.4f} -> {cand_m:.4f}", "elapsed_s": round(time.monotonic() - r_t0, 2),
        }
        return entry, cand_m, str(ev.get("profile") or best_profile), new_files
    _restore_files(workdir, best_files)
    entry = {
        "round": rnd, "decision": "reverted_no_gain", "hypothesis": hyp, "metric": round(cand_m, 4),
        "gain_vs_baseline": _gain_factor(baseline_metric, cand_m, direction=direction),
        "detail": f"no_gain ({cand_m:.4f} vs best {best_metric:.4f})", "elapsed_s": round(time.monotonic() - r_t0, 2),
    }
    return entry, best_metric, best_profile, best_files


def run_optimizer(
    *,
    repo_dir: str | Path,
    target_files: list[str],
    test_cmd: list[str],
    bench_cmd: list[str],
    goal: str,
    select: dict[str, Any],
    direction: str = "lower",
    min_gain_pct: float = 3.0,
    target_factor: float | None = None,
    trials: int = 3,
    warmup: int = 1,
    max_rounds: int = 6,
    agent_url: str = DEFAULT_AGENT_URL,
    token: str | None = None,
    token_file: str | None = None,
    deadline_s: float = 240.0,
    cmd_timeout_s: float = 120.0,
    call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run bounded hill-climbing optimization in an isolated copy of repo_dir."""
    t0 = time.monotonic()
    src_repo = Path(repo_dir).expanduser().resolve()
    allowed = {_normalize_rel(p) for p in target_files}
    if not allowed:
        raise ValueError("target_files_required")
    tok = token or load_agent_token(token_file)
    submit = call_fn or (lambda u, t, p: submit_agent_call(u, t, p, poll_timeout_s=deadline_s + 60.0))

    with tempfile.TemporaryDirectory(prefix="sov-opt-") as tmp:
        workdir = Path(tmp) / "work"
        shutil.copytree(src_repo, workdir, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "venv"))
        baseline_files = {rel: (workdir / rel).read_text(encoding="utf-8") for rel in sorted(allowed)}
        base_eval = evaluate_candidate(workdir, test_cmd=test_cmd, bench_cmd=bench_cmd, trials=trials, warmup=warmup, cmd_timeout_s=cmd_timeout_s)
        if not base_eval["ok"]:
            return {"schema_version": "sov.opt.report@1", "status": "baseline_failed", "goal": goal, "error": base_eval.get("error", ""), "rounds": []}

        baseline_metric = float(base_eval["metric"])
        best_metric, best_profile, best_files = baseline_metric, str(base_eval.get("profile") or ""), dict(baseline_files)
        history: list[dict[str, Any]] = []
        for rnd in range(1, max(1, max_rounds) + 1):
            entry, best_metric, best_profile, best_files = _execute_opt_round(
                workdir, rnd=rnd, max_rounds=max_rounds, goal=goal, direction=direction, min_gain_pct=min_gain_pct,
                baseline_metric=baseline_metric, best_metric=best_metric, best_profile=best_profile, best_files=best_files,
                allowed=allowed, history=history, select=select, agent_url=agent_url, token=tok, deadline_s=deadline_s,
                test_cmd=test_cmd, bench_cmd=bench_cmd, trials=trials, warmup=warmup, cmd_timeout_s=cmd_timeout_s, call_fn=submit,
            )
            history.append(entry)

    total_gain = _gain_factor(baseline_metric, best_metric, direction=direction)
    return {
        "schema_version": "sov.opt.report@1",
        "status": "ok",
        "goal": goal,
        "direction": direction,
        "selector": select,
        "target_files": sorted(allowed),
        "baseline_metric": round(baseline_metric, 4),
        "best_metric": round(best_metric, 4),
        "total_gain_factor": total_gain,
        "goal_achieved": bool(target_factor is not None and total_gain >= target_factor),
        "kept_rounds": sum(1 for h in history if h["decision"] == "kept"),
        "total_rounds": len(history),
        "wall_time_s": round(time.monotonic() - t0, 2),
        "rounds": history,
        "patch": _unified_diff(baseline_files, best_files),
        "best_files": best_files,
    }


def render_opt_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# SovWorks Optimizer Scorecard (`{report.get('goal', '')}`)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| **Status** | `{report.get('status')}` |",
        f"| **Baseline → Best** | `{report.get('baseline_metric')}` → **`{report.get('best_metric')}`** (**{report.get('total_gain_factor')}×**) |",
        f"| **Rounds Kept** | {report.get('kept_rounds')} / {report.get('total_rounds')} |",
        f"| **Wall Time** | {report.get('wall_time_s')}s |",
        "",
        "## Round-by-Round Ledger",
        "| Round | Decision | Metric | Gain | Hypothesis |",
        "|---:|---|---:|---:|---|",
    ]
    for r in report.get("rounds", []):
        lines.append(f"| {r['round']} | `{r['decision']}` | {r.get('metric')} | {r.get('gain_vs_baseline', '-')}× | {r.get('hypothesis') or r.get('detail', '')} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sov-opt", description="SovWorks bounded hill-climbing optimizer")
    p.add_argument("--repo", required=True)
    p.add_argument("--target-files", required=True, help="Comma-separated relative paths allowed to edit")
    p.add_argument("--test-cmd", required=True)
    p.add_argument("--bench-cmd", required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--direction", choices=("lower", "higher"), default="lower")
    p.add_argument("--min-gain-pct", type=float, default=3.0)
    p.add_argument("--target-factor", type=float, default=None)
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--max-rounds", type=int, default=6)
    p.add_argument("--select", default=None)
    p.add_argument("--alias", default=None)
    p.add_argument("--agent-url", default=DEFAULT_AGENT_URL)
    p.add_argument("--agent-token-file", default=None)
    p.add_argument("--deadline-s", type=float, default=240.0)
    p.add_argument("--cmd-timeout-s", type=float, default=120.0)
    p.add_argument("--out-json", default=None)
    p.add_argument("--out-md", default=None)
    p.add_argument("--out-patch", default=None)
    args = p.parse_args(argv)
    select = json.loads(args.select) if args.select else ({"alias": args.alias} if args.alias else {"alias": "author_fast"})
    rep = run_optimizer(
        repo_dir=args.repo, target_files=[x.strip() for x in args.target_files.split(",") if x.strip()],
        test_cmd=shlex.split(args.test_cmd), bench_cmd=shlex.split(args.bench_cmd),
        goal=args.goal, select=select, direction=args.direction, min_gain_pct=args.min_gain_pct,
        target_factor=args.target_factor, trials=args.trials, warmup=args.warmup, max_rounds=args.max_rounds,
        agent_url=args.agent_url, token_file=args.agent_token_file, deadline_s=args.deadline_s, cmd_timeout_s=args.cmd_timeout_s,
    )
    md = render_opt_markdown(rep)
    if args.out_json:
        Path(args.out_json).write_text(json.dumps({k: v for k, v in rep.items() if k != "best_files"}, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        Path(args.out_md).write_text(md, encoding="utf-8")
    if args.out_patch and rep.get("patch"):
        Path(args.out_patch).write_text(str(rep["patch"]), encoding="utf-8")
    print(md)
    return 0 if rep.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
