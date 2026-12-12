"""Bounded Proof-Gated RSI Council (`sov-rsi` v0): air-gapped research + throwaway sandbox + adversarial council."""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .exam_runner import DEFAULT_AGENT_URL, load_agent_token, submit_agent_call
from .exam_sandbox import ExamSandbox, resolve_repos_root
from .exam_scorecard import extract_json_payload
from .rsi_dossier import (
    build_breaker_prompt,
    build_discovery_prompt,
    build_extension_review_prompt,
    build_patch_prompt,
    build_rsi_dossier,
    build_veto_prompt,
    render_morning_dossier,
)

DEFAULT_CHAIR: dict[str, Any] = {"client": "codex", "model": "gpt-6.3-astra"}
DEFAULT_VETO: dict[str, Any] = {"client": "claude", "model": "claude-opus-5-5"}
DEFAULT_BREAKER: dict[str, Any] = {"family": "xai"}
_MAX_PATCH_CHARS = 24_000
_FORBIDDEN_PATCH_RE = re.compile(
    r"(?m)^(?:(?:new file |new |old )?mode 120000|rename (?:from|to) |copy (?:from|to) |GIT binary patch)"
)
_FORBIDDEN_DIRS = frozenset({".git", ".github", ".sovworks"})


def _check_patch_paths_git(patch_file: Path, cwd: Path, env: dict[str, str]) -> str | None:
    proc = subprocess.run(["git", "apply", "--numstat", "-z", str(patch_file)], cwd=cwd, env=env, capture_output=True, text=True, timeout=15.0, check=False)
    if proc.returncode != 0:
        return f"git_numstat_failed:{(proc.stderr or proc.stdout)[-200:]}"
    paths = [tok.split("\t", 2)[2] for tok in proc.stdout.split("\x00") if "\t" in tok and len(tok.split("\t", 2)) == 3]
    if not paths:
        return "empty_patch_numstat"
    bad = next((r for r in paths if r.startswith("/") or ".." in r.replace("\\", "/").split("/") or any(p in _FORBIDDEN_DIRS for p in r.replace("\\", "/").split("/"))), None)
    return f"forbidden_patch_path:{bad}" if bad else None


def _run_subprocess(cmd: list[str], cwd: Path, env: dict[str, str], timeout_s: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout_s, check=False)
        return proc.returncode, ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, f"timeout_after_{int(timeout_s)}s"


def _prep_isolated_clones(root_tmp: Path, repo_dir: Path, verify_script: str, patch_text: str) -> tuple[Path, Path, Path, Path, dict[str, str], dict[str, str]]:
    red_dir, grn_dir, red_tmp, grn_tmp = root_tmp / "red_base", root_tmp / "green_patched", root_tmp / "red_tmp", root_tmp / "green_tmp"
    for d in (red_tmp, grn_tmp):
        d.mkdir()
    for dst in (red_dir, grn_dir):
        shutil.copytree(repo_dir, dst, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "venv"))
    script_p, patch_p = root_tmp / "verify_poc.py", root_tmp / "candidate.patch"
    script_p.write_text(verify_script, encoding="utf-8")
    patch_p.write_text(patch_text, encoding="utf-8")
    red_env, grn_env = (
        {**os.environ, "RSI_REPO_DIR": str(red_dir), "TMPDIR": str(red_tmp), "PYTHONDONTWRITEBYTECODE": "1"},
        {**os.environ, "RSI_REPO_DIR": str(grn_dir), "TMPDIR": str(grn_tmp), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return red_dir, grn_dir, script_p, patch_p, red_env, grn_env


def verify_lane_a_candidate(
    *,
    repo_dir: Path,
    patch_text: str,
    verify_script: str,
    gate_cmds: list[list[str]] | None = None,
    python_bin: str = sys.executable,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Deterministically prove Red->Green (isolated clones) + required immutable repo gates."""
    if not patch_text.strip() or len(patch_text) > _MAX_PATCH_CHARS or _FORBIDDEN_PATCH_RE.search(patch_text):
        return {"ok": False, "stage": "patch_guard", "detail": "empty_oversized_or_forbidden_patch"}
    if not verify_script.strip() or not gate_cmds:
        return {"ok": False, "stage": "missing_verify_script" if not verify_script.strip() else "missing_repo_gates", "detail": "verify_script_and_gate_cmds_required"}
    with tempfile.TemporaryDirectory(prefix="sov-rsi-") as tmp:
        red_dir, grn_dir, script_p, patch_p, red_env, grn_env = _prep_isolated_clones(Path(tmp), repo_dir, verify_script, patch_text)
        if p_err := _check_patch_paths_git(patch_p, grn_dir, grn_env):
            return {"ok": False, "stage": "patch_guard", "detail": p_err}
        red_rc, red_out = _run_subprocess([python_bin, str(script_p)], red_dir, red_env, timeout_s)
        if red_rc == 0:
            return {"ok": False, "stage": "red_not_reproduced", "red_rc": 0, "detail": red_out[-400:]}
        ap_rc, ap_out = _run_subprocess(["git", "apply", "--whitespace=nowarn", str(patch_p)], grn_dir, grn_env, 30.0)
        if ap_rc != 0:
            return {"ok": False, "stage": "git_apply_failed", "red_rc": red_rc, "detail": ap_out[-400:]}
        green_rc, green_out = _run_subprocess([python_bin, str(script_p)], grn_dir, grn_env, timeout_s)
        if green_rc != 0:
            return {"ok": False, "stage": "green_failed", "red_rc": red_rc, "green_rc": green_rc, "detail": green_out[-400:]}
        for cmd in gate_cmds:
            g_rc, g_out = _run_subprocess(cmd, grn_dir, grn_env, timeout_s)
            if g_rc != 0:
                return {"ok": False, "stage": "repo_gate_failed", "red_rc": red_rc, "green_rc": 0, "gates_ok": False, "detail": f"{cmd[0]}:{g_out[-400:]}"}
        add_l, del_l = (
            sum(1 for ln in patch_text.splitlines() if ln.startswith("+") and not ln.startswith("+++")),
            sum(1 for ln in patch_text.splitlines() if ln.startswith("-") and not ln.startswith("---")),
        )
        return {"ok": True, "stage": "verified", "red_rc": red_rc, "green_rc": 0, "gates_ok": True, "diff_stat": f"+{add_l}/-{del_l}", "detail": green_out[-300:]}


def _agent_json(
    submit: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    agent_url: str,
    token: str,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    return (res := submit(agent_url, token, payload)), extract_json_payload(str(res.get("answer") or ""))


def _call_advisors_parallel(
    *,
    submit: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    agent_url: str,
    token: str,
    ws_fields: dict[str, Any],
    veto_prompt: str,
    breaker_prompt: str,
    veto_select: dict[str, Any],
    breaker_select: dict[str, Any],
    deadline_s: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    base = {**ws_fields, "writable_workspace": False, "wait_s": 55.0, "deadline_s": int(deadline_s)}
    v_pl, b_pl = {**base, "prompt": veto_prompt, "select": veto_select}, {**base, "prompt": breaker_prompt, "select": breaker_select}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fv, fb = pool.submit(_agent_json, submit, agent_url, token, v_pl), pool.submit(_agent_json, submit, agent_url, token, b_pl)
        return fv.result()[1], fb.result()[1]


def _veto_entry(kind: str, title: str, stage: str, reason: str) -> dict[str, Any]:
    return {"kind": kind, "title": title, "stage": stage, "reason": reason[:300]}


def _process_lane_a(
    *,
    target: dict[str, Any],
    repos: list[str],
    root: Path,
    mission: str,
    live_manifest: dict[str, Any] | None,
    submit: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    agent_url: str,
    token: str,
    chair_select: dict[str, Any],
    veto_select: dict[str, Any],
    breaker_select: dict[str, Any],
    gate_cmds_by_repo: dict[str, list[list[str]]],
    python_bin: str,
    deadline_s: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    repo, title = str(target.get("repo") or "").strip(), str(target.get("title") or "unknown")
    if repo not in repos or not (root / repo).is_dir():
        return None, _veto_entry("lane_a", title, "invalid_repo", f"repo_not_allowed:{repo}")
    b_res, b_parsed = _agent_json(submit, agent_url, token, {"prompt": build_patch_prompt(target=target, mission=mission, live_manifest=live_manifest), "select": chair_select, "workspace_repo": repo, "workspace_ref": "main", "writable_workspace": True, "wait_s": 55.0, "deadline_s": int(deadline_s)})
    if b_res.get("state") != "done":
        return None, _veto_entry("lane_a", title, "builder_failed", str(b_res.get("error") or b_res.get("state")))
    patch_text, verify_script = str(b_res.get("workspace_patch", "")), str(b_parsed.get("verify_script", ""))
    ver = verify_lane_a_candidate(repo_dir=root / repo, patch_text=patch_text, verify_script=verify_script, gate_cmds=gate_cmds_by_repo.get(repo, []), python_bin=python_bin)
    if not ver["ok"]:
        return None, _veto_entry("lane_a", title, str(ver["stage"]), str(ver.get("detail", "")))
    opus, brk = _call_advisors_parallel(submit=submit, agent_url=agent_url, token=token, ws_fields={"workspace_repo": repo, "workspace_ref": "main", "workspace_patch": patch_text}, veto_prompt=build_veto_prompt(target=target, diff_text=patch_text, verification=ver, mission=mission), breaker_prompt=build_breaker_prompt(target=target, diff_text=patch_text, verification=ver), veto_select=veto_select, breaker_select=breaker_select, deadline_s=deadline_s)
    o_v, b_v = str(opus.get("verdict", "VETO")).upper(), str(brk.get("verdict", "BREAK")).upper()
    if (o_v, b_v) != ("APPROVE", "PASS"):
        return None, _veto_entry("lane_a", title, "council_veto", f"opus={o_v} ({opus.get('rationale', '')}) | breaker={b_v} ({brk.get('rationale', '')})")
    return {**target, "patch_text": patch_text, "verify_script": verify_script, "verification": ver, "opus_rationale": str(opus.get("rationale", "")), "breaker_rationale": str(brk.get("rationale", ""))}, None


def _score_extensions(
    extensions: list[dict[str, Any]],
    o_map: dict[str, dict[str, Any]],
    b_map: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    endorsed, vetoed = [], []
    for ext in extensions:
        eid, title = str(ext.get("id") or ""), str(ext.get("title") or "")
        o_r, b_r = o_map.get(eid, {}), b_map.get(eid, {})
        ov, bv = str(o_r.get("verdict") or "veto").lower(), str(b_r.get("verdict") or "veto").lower()
        if (ov, bv) != ("endorse", "endorse"):
            st = "extension_veto" if "veto" in (ov, bv) else "needs_revision"
            vetoed.append(_veto_entry("lane_b", title or eid, st, f"opus={ov} ({o_r.get('rationale', '')}) | breaker={bv} ({b_r.get('rationale', '')})"))
            continue
        score = round((float(o_r.get("score") or 5) + float(b_r.get("score") or 5)) / 2.0, 1)
        endorsed.append({**ext, "opus_verdict": ov, "opus_rationale": str(o_r.get("rationale") or ""), "breaker_verdict": bv, "breaker_rationale": str(b_r.get("rationale") or ""), "combined_score": score})
    return endorsed, vetoed


def _process_lane_b(
    *,
    extensions: list[dict[str, Any]],
    repos: list[str],
    mission: str,
    research_brief: str,
    submit: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    agent_url: str,
    token: str,
    veto_select: dict[str, Any],
    breaker_select: dict[str, Any],
    deadline_s: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not extensions:
        return [], []
    o_parsed, b_parsed = _call_advisors_parallel(submit=submit, agent_url=agent_url, token=token, ws_fields={"workspace_repos": [{"repo": r, "ref": "main"} for r in repos]}, veto_prompt=build_extension_review_prompt(role="simplicity", extensions=extensions, mission=mission, research_brief=research_brief), breaker_prompt=build_extension_review_prompt(role="breaker", extensions=extensions, mission=mission, research_brief=research_brief), veto_select=veto_select, breaker_select=breaker_select, deadline_s=deadline_s)
    o_map, b_map = (
        {str(r.get("id")): r for r in (o_parsed.get("reviews") or []) if isinstance(r, dict)},
        {str(r.get("id")): r for r in (b_parsed.get("reviews") or []) if isinstance(r, dict)},
    )
    return _score_extensions(extensions, o_map, b_map)


def _run_cycle(
    *,
    cycle: int,
    max_cycles: int,
    repos: list[str],
    root: Path,
    mission: str,
    research_brief: str,
    history: list[dict[str, Any]],
    live_manifest: dict[str, Any] | None,
    submit: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    agent_url: str,
    token: str,
    chair_select: dict[str, Any],
    veto_select: dict[str, Any],
    breaker_select: dict[str, Any],
    max_lane_a: int,
    max_lane_b: int,
    gate_cmds_by_repo: dict[str, list[list[str]]],
    python_bin: str,
    deadline_s: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    d_res, d_parsed = _agent_json(submit, agent_url, token, {"prompt": build_discovery_prompt(repos=repos, mission=mission, cycle=cycle, max_cycles=max_cycles, research_brief=research_brief, history=history, live_manifest=live_manifest), "select": chair_select, "workspace_repos": [{"repo": r, "ref": "main"} for r in repos], "writable_workspace": False, "wait_s": 55.0, "deadline_s": int(deadline_s)})
    targets = [x for x in (d_parsed.get("lane_a_targets") or []) if isinstance(x, dict)][:max_lane_a]
    exts = [x for x in (d_parsed.get("lane_b_extensions") or []) if isinstance(x, dict)][:max_lane_b]
    acc_a, vet_all = [], []
    for t in targets:
        ok_a, vet_a = _process_lane_a(target=t, repos=repos, root=root, mission=mission, live_manifest=live_manifest, submit=submit, agent_url=agent_url, token=token, chair_select=chair_select, veto_select=veto_select, breaker_select=breaker_select, gate_cmds_by_repo=gate_cmds_by_repo, python_bin=python_bin, deadline_s=deadline_s)
        if ok_a:
            acc_a.append(ok_a)
        elif vet_a:
            vet_all.append(vet_a)
    acc_b, vet_b = _process_lane_b(extensions=exts, repos=repos, mission=mission, research_brief=research_brief, submit=submit, agent_url=agent_url, token=token, veto_select=veto_select, breaker_select=breaker_select, deadline_s=deadline_s)
    vet_all.extend(vet_b)
    history.extend(
        [{"cycle": cycle, "kind": "lane_a", "status": "accepted", "title": str(x.get("title") or "")} for x in acc_a]
        + [{"cycle": cycle, "kind": "lane_b", "status": "endorsed", "title": str(x.get("title") or "")} for x in acc_b]
        + [{"cycle": cycle, "kind": str(x["kind"]), "status": str(x["stage"]), "title": str(x["title"])} for x in vet_all]
    )
    return acc_a, acc_b, vet_all, {"cycle": cycle, "chair_state": d_res.get("state"), "targets_proposed": len(targets), "extensions_proposed": len(exts), "lane_a_accepted": len(acc_a), "lane_b_endorsed": len(acc_b), "vetoed": len(vet_all)}


def _write_dossier_outputs(out_dir: Path, lane_a_all: list[dict[str, Any]], dossier: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for idx, item in enumerate(lane_a_all, 1):
        pf = out_dir / f"lane_a_{idx:02d}_{item.get('repo', 'repo')}.patch"
        pf.write_text(str(item.get("patch_text") or ""), encoding="utf-8")
        item["patch_file"] = str(pf)
    (out_dir / "dossier.json").write_text(json.dumps(dossier, indent=2), encoding="utf-8")
    (out_dir / "dossier.md").write_text(render_morning_dossier(dossier), encoding="utf-8")


def _run_cycle_with_sandbox(use_live_sandbox: bool, sandbox_factory: Any, root: Path, **kw: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    with contextlib.ExitStack() as stack:
        manifest = stack.enter_context(sandbox_factory(repos_root=root, start_shell=True)) if use_live_sandbox else None
        return _run_cycle(root=root, live_manifest=manifest, **kw)


def _resolve_council_cfg(
    chair_select: dict[str, Any] | None,
    veto_select: dict[str, Any] | None,
    breaker_select: dict[str, Any] | None,
    research_brief: str,
    research_fn: Callable[[str, list[str]], str] | None,
    mission: str,
    repos: list[str],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    brief = research_brief or (research_fn(mission, list(repos)) if research_fn else "")
    return chair_select or dict(DEFAULT_CHAIR), veto_select or dict(DEFAULT_VETO), breaker_select or dict(DEFAULT_BREAKER), brief


def run_rsi_council(
    *,
    repos: list[str],
    mission: str,
    max_cycles: int = 3,
    empty_cycle_limit: int = 2,
    max_lane_a_per_cycle: int = 2,
    max_lane_b_per_cycle: int = 3,
    chair_select: dict[str, Any] | None = None,
    veto_select: dict[str, Any] | None = None,
    breaker_select: dict[str, Any] | None = None,
    research_brief: str = "",
    research_fn: Callable[[str, list[str]], str] | None = None,
    use_live_sandbox: bool = False,
    gate_cmds_by_repo: dict[str, list[list[str]]] | None = None,
    out_dir: Path | None = None,
    agent_url: str = DEFAULT_AGENT_URL,
    token: str | None = None,
    token_file: str | None = None,
    repos_root: Path | None = None,
    python_bin: str = sys.executable,
    deadline_s: float = 360.0,
    call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    sandbox_factory: Any = ExamSandbox,
) -> dict[str, Any]:
    """Run bounded Proof-Gated RSI Council (zero auto-merge, zero prod writes, guaranteed teardown)."""
    t0, root, capped = time.monotonic(), resolve_repos_root(repos_root), min(max(1, max_cycles), 5)
    c_sel, v_sel, b_sel, brief = _resolve_council_cfg(chair_select, veto_select, breaker_select, research_brief, research_fn, mission, repos)
    tok = token if token is not None else load_agent_token(token_file)
    submit = call_fn or (lambda u, t, p: submit_agent_call(u, t, p, poll_timeout_s=deadline_s + 60.0))
    lane_a_all, lane_b_all, vetoed_all, cycles_out, history = [], [], [], [], []
    empty_streak, stop_reason = 0, "max_cycles_reached"

    for cycle in range(1, capped + 1):
        acc_a, acc_b, vet_c, meta = _run_cycle_with_sandbox(use_live_sandbox, sandbox_factory, root, cycle=cycle, max_cycles=capped, repos=repos, mission=mission, research_brief=brief, history=history, submit=submit, agent_url=agent_url, token=tok, chair_select=c_sel, veto_select=v_sel, breaker_select=b_sel, max_lane_a=max_lane_a_per_cycle, max_lane_b=max_lane_b_per_cycle, gate_cmds_by_repo=gate_cmds_by_repo or {}, python_bin=python_bin, deadline_s=deadline_s)
        lane_a_all.extend(acc_a)
        lane_b_all.extend(acc_b)
        vetoed_all.extend(vet_c)
        cycles_out.append(meta)
        empty_streak = (empty_streak + 1) if not (acc_a or acc_b) else 0
        if empty_streak >= max(1, empty_cycle_limit):
            stop_reason = "empty_cycle_cutoff"
            break

    dossier = build_rsi_dossier(mission=mission, repos=repos, chair_select=c_sel, veto_select=v_sel, breaker_select=b_sel, stop_reason=stop_reason, cycles=cycles_out, lane_a_verified=lane_a_all, lane_b_extensions=lane_b_all, vetoed_ledger=vetoed_all, research_brief=brief, wall_time_s=time.monotonic() - t0)
    if out_dir is not None:
        _write_dossier_outputs(out_dir, lane_a_all, dossier)
    return dossier


_CLI_FLAGS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("--repos", {"required": True}),
    ("--mission", {"required": True}),
    ("--max-cycles", {"type": int, "default": 3}),
    ("--empty-cycle-limit", {"type": int, "default": 2}),
    ("--chair-select", {"default": json.dumps(DEFAULT_CHAIR)}),
    ("--veto-select", {"default": json.dumps(DEFAULT_VETO)}),
    ("--breaker-select", {"default": json.dumps(DEFAULT_BREAKER)}),
    ("--research-brief-file", {"default": ""}),
    ("--live-sandbox", {"action": "store_true"}),
    ("--gate-cmd", {"action": "append", "default": []}),
    ("--out-dir", {"default": ""}),
    ("--repos-root", {"default": ""}),
    ("--agent-url", {"default": DEFAULT_AGENT_URL}),
    ("--agent-token-file", {"default": "/etc/sovworks/agent_token_neon"}),
    ("--python-bin", {"default": sys.executable}),
    ("--deadline-s", {"type": float, "default": 360.0}),
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sov-rsi", description="Bounded Proof-Gated RSI Council CLI")
    r = p.add_subparsers(dest="cmd", required=True).add_parser("run", help="Run bounded RSI council")
    for flag, opts in _CLI_FLAGS:
        r.add_argument(flag, **opts)
    args = p.parse_args(argv)
    repo_list = [x.strip() for x in args.repos.split(",") if x.strip()]
    raw_gates: dict[str, list[list[str]]] = {}
    for entry in args.gate_cmd:
        if "=" in entry:
            rk, cmd_s = entry.split("=", 1)
            raw_gates.setdefault(rk.strip(), []).append(shlex.split(cmd_s))
    gates = {rk: raw_gates.get(rk) or [[args.python_bin, "-m", "pytest", "-q"]] for rk in repo_list}
    brief = Path(args.research_brief_file).read_text(encoding="utf-8") if args.research_brief_file else ""
    dossier = run_rsi_council(repos=repo_list, mission=args.mission, max_cycles=args.max_cycles, empty_cycle_limit=args.empty_cycle_limit, chair_select=json.loads(args.chair_select), veto_select=json.loads(args.veto_select), breaker_select=json.loads(args.breaker_select), research_brief=brief, use_live_sandbox=args.live_sandbox, gate_cmds_by_repo=gates, out_dir=Path(args.out_dir) if args.out_dir else None, agent_url=args.agent_url, token_file=args.agent_token_file, repos_root=Path(args.repos_root) if args.repos_root else None, python_bin=args.python_bin, deadline_s=args.deadline_s)
    print(render_morning_dossier(dossier))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
