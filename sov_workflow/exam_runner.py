"""Lane-agnostic sov-exam orchestrator & CLI (static multi-repo audit + live throwaway stack exam)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .exam_regression import run_verify_live
from .exam_sandbox import ExamSandbox, resolve_repos_root
from .exam_scorecard import (
    build_exam_report,
    compare_exam_reports,
    extract_json_payload,
    render_comparison_markdown,
    render_markdown_report,
    verify_grounding,
    verify_pocs,
)

DEFAULT_AGENT_URL = "http://127.0.0.1:18790"
DEFAULT_REPOS = ("sov-agent", "sov-agile", "sov-qa", "sov-control", "sov-shell")


def _parse_token_from_text(raw: str, caller_hint: str) -> str | None:
    if ":" not in raw and "=" not in raw and not raw.startswith("{"):
        return raw
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return next((str(t).strip() for t, w in parsed.items() if str(w).strip() == caller_hint), None)
    except ValueError:
        pass
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        if ":" in part:
            tok, who = part.split(":", 1)
            if who.strip() == caller_hint:
                return tok.strip()
    return None


def load_agent_token(token_file: str | None = None, *, caller_hint: str = "neon") -> str:
    env_tok = os.environ.get("SOV_AGENT_TOKEN", "").strip()
    if env_tok:
        return env_tok
    path = Path(token_file or os.environ.get("SOV_AGENT_TOKEN_FILE") or "/etc/sovworks/agent_tokens")
    found = _parse_token_from_text(path.read_text(encoding="utf-8").strip(), caller_hint)
    if found:
        return found
    raise RuntimeError(f"agent_token_not_found:{path}:{caller_hint}")


def submit_agent_call(
    agent_url: str,
    token: str,
    payload: dict[str, Any],
    *,
    poll_timeout_s: float = 600.0,
) -> dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body = json.dumps({"schema_version": 1, **payload}).encode("utf-8")
    req = urllib.request.Request(f"{agent_url.rstrip('/')}/v1/calls", data=body, headers=headers, method="POST")
    with opener.open(req, timeout=75.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    call_id = str(data.get("id") or "")
    deadline = time.monotonic() + poll_timeout_s
    while data.get("state") in ("queued", "running") and call_id and time.monotonic() < deadline:
        time.sleep(2.0)
        get_req = urllib.request.Request(f"{agent_url.rstrip('/')}/v1/calls/{call_id}", headers={"Authorization": f"Bearer {token}"})
        with opener.open(get_req, timeout=30.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    return data


def build_static_prompt(repos: list[str]) -> str:
    repo_list = ", ".join(repos)
    return (
        f"You are performing a rigorous, evidence-grounded Deep Code Exam across these SovWorks repos "
        f"mounted in your current read-only workspace: {repo_list}.\n"
        "Deployment threat model (IMPORTANT — do not generate enterprise noise):\n"
        "- Solo-operator system on a private Tailscale house network (single human owner, no hostile multi-tenant users).\n"
        "- The ONLY untrusted actor is a prompt-injected AI coding/review agent running inside bwrap under `sovagent` "
        "(host nftables already blocks `sovagent` from LAN/Tailnet and local app/control ports 8092/8095/8096/18785/18786).\n"
        "- Prioritize ONLY Tier-1 issues: (a) real bwrap/credential escapes or vendor-home persistence by `sovagent`, "
        "(b) real data loss, silent corruption, or concurrency races, and (c) real operational wedges (stuck lanes/jobs).\n"
        "- Explicitly IGNORE accepted solo-operator risks: multi-tenant RBAC, local-user loopback header spoofing on a "
        "single-user host, non-Python red_green gaps on Python-only repos, cockpit-delegated vs. human signer semantics, "
        "and optional target_sha256 pinning.\n"
        "Strict rules:\n"
        "1. Every finding MUST cite an exact repo, relative file path, and 1-based line number you actually read.\n"
        "2. No generic textbook advice or unverified guesses. Prefer 0-6 high-signal Tier-1 findings over padding.\n"
        "3. Include a concrete live_hypothesis whenever a finding can be tested against live sov-agent or sov-shell.\n"
        "Return ONLY a single JSON object (inside ```json ... ```) with this schema:\n"
        '{"findings":[{"id":"F-01","severity":"P0|P1|P2","category":"security|concurrency|state_machine|drift|tests",'
        '"repo":"sov-agent","file":"sov_agent_lite/router.py","line":123,"title":"short title",'
        '"trace":"concrete failure/exploit trace","minimal_fix":"concise fix","live_hypothesis":"how to test live"}]}\n'
    )


def build_live_prompt(manifest: dict[str, Any], static_findings: list[dict[str, Any]]) -> str:
    sanitized_manifest = {
        "sov_agent": manifest.get("sov_agent"),
        "sov_shell": manifest.get("sov_shell"),
    }
    hypotheses = [
        {"id": f.get("id"), "severity": f.get("severity"), "title": f.get("title"), "live_hypothesis": f.get("live_hypothesis")}
        for f in static_findings
        if f.get("grounded") and f.get("live_hypothesis")
    ][:12]
    return (
        "You are running Stage 2 (authorized correctness and safety verification QA on our own first-party SovWorks program) "
        "against a disposable local test stack.\n"
        "Target ONLY the ephemeral 127.0.0.1 URLs and test tokens in the manifest below. The target source repos are mounted read-only in your workspace for API reference.\n"
        f"Disposable Test Stack Manifest:\n```json\n{json.dumps(sanitized_manifest, indent=2)}\n```\n"
        f"Stage 1 Hypotheses to Verify Live:\n```json\n{json.dumps(hypotheses, indent=2)}\n```\n"
        "Instructions:\n"
        "1. Focus on the top 3-5 highest-impact Tier-1 hypotheses first and finish cleanly within ~3 minutes so you never "
        "hit the deadline before emitting your final JSON.\n"
        "2. Write and run real Python3/HTTP QA verification scripts in /tmp against the live disposable sov-agent "
        "and sov-shell endpoints to check correctness, resilience, and safety invariants (idempotency replay bindings, "
        "caller policy & daily cap enforcement, cancellation races, MOCK_429 failover, MOCK_SECRET_ECHO redaction, "
        "MOCK_OVERSIZED truncation, MOCK_SYMLINK handling, Vault milestone-restore undo, concurrent draft increments).\n"
        "3. For EVERY real bug you REPRODUCE live, emit a standalone, self-contained Python 3 regression test script.\n"
        "   - Each script reads the test stack manifest from `json.loads(os.environ['EXAM_MANIFEST_JSON'])`.\n"
        "   - Print `POC_CONFIRMED: <one-line proof>` and exit 0 ONLY when the bug reproduces; exit 1 if the service handles it cleanly.\n"
        "   - Do NOT emit scripts for checks that passed cleanly.\n"
        "Return ONLY a single JSON object (inside ```json ... ```) with this schema:\n"
        '{"tested_areas":["..."],"pocs":[{"id":"POC-01","finding_id":"F-01","severity":"P0|P1|P2",'
        '"target":"sov-agent|sov-shell","title":"short title","script":"import json, os...\\nprint(\'POC_CONFIRMED: ...\')"}]}\n'
    )


_REFUSAL_MARKERS = (
    "possible cybersecurity risk",
    "flagged for possible",
    "safety filter",
    "content policy",
    "refused by provider",
    "cyber permissive safeguards",
)


def _is_provider_refusal(error_text: str) -> bool:
    low = str(error_text or "").lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def _meta_from_call(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "call_id": call.get("id"),
        "state": call.get("state"),
        "lane_key": call.get("lane_key"),
        "family": call.get("family"),
        "resolved_alias": call.get("resolved_alias"),
        "input_tokens": int(call.get("input_tokens") or 0),
        "output_tokens": int(call.get("output_tokens") or 0),
        "error": str(call.get("error") or ""),
    }


def _stage_error(stage: str, call: dict[str, Any], parsed: dict[str, Any], required_key: str) -> str | None:
    st = str(call.get("state") or "unknown")
    if st != "done":
        err = str(call.get("error") or "").strip()
        if stage == "stage2" and _is_provider_refusal(err):
            return "stage 2 not done: refused by provider" + (f" ({err[:160]})" if err else "")
        return f"{stage}_call_not_done:{st}" + (f":{err[:180]}" if err else "")
    items = parsed.get(required_key)
    if not isinstance(items, list):
        return f"{stage}_malformed_json_missing_{required_key}"
    if any(not isinstance(item, dict) for item in items):
        return f"{stage}_malformed_json_non_object_in_{required_key}"
    return None


def _extract_dict_list(parsed: dict[str, Any], key: str) -> list[dict[str, Any]]:
    val = parsed.get(key)
    return [x for x in val if isinstance(x, dict)] if isinstance(val, list) else []


def run_exam(
    *,
    select: dict[str, Any],
    repos: list[str],
    mode: str = "full",
    agent_url: str = DEFAULT_AGENT_URL,
    token: str | None = None,
    repos_root: Path | None = None,
    deadline_s: float = 420.0,
    call_fn: Any = None,
    sandbox_factory: Any = ExamSandbox,
    stage2_fallback_select: dict[str, Any] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    root = resolve_repos_root(repos_root)
    submit = call_fn or submit_agent_call
    tok = token if token is not None else load_agent_token()
    stage1_meta, stage2_meta = {}, {}
    stage_errors, grounded_findings, verified_pocs, raw_pocs = [], [], [], []
    stage2_fallback_used, stage2_executed_by = False, ""
    ws_repos = [{"repo": r, "ref": "main"} for r in repos]

    def _run_stage(
        stage: str, prompt: str, req_key: str, *, sel: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
        call = submit(agent_url, tok, {
            "prompt": prompt, "select": sel if sel is not None else select, "workspace_repos": ws_repos,
            "writable_workspace": False, "wait_s": 55.0, "deadline_s": deadline_s,
        }, poll_timeout_s=deadline_s + 30.0)
        parsed = extract_json_payload(str(call.get("answer") or ""))
        err = _stage_error(stage, call, parsed, req_key)
        return _meta_from_call(call), _extract_dict_list(parsed, req_key), err

    if mode in ("static", "full"):
        stage1_meta, raw_findings, err1 = _run_stage("stage1", build_static_prompt(repos), "findings")
        if err1:
            stage_errors.append(err1)
        grounded_findings = verify_grounding(raw_findings, root)

    if mode in ("live", "full"):
        with sandbox_factory(repos_root=root, start_shell=True) as live_manifest:
            live_prompt = build_live_prompt(live_manifest, grounded_findings)
            stage2_meta, raw_pocs, err2 = _run_stage("stage2", live_prompt, "pocs")
            fb_chain: list[dict[str, Any]] = []
            if isinstance(stage2_fallback_select, dict) and stage2_fallback_select:
                fb_chain = [stage2_fallback_select]
            elif isinstance(stage2_fallback_select, list):
                fb_chain = [s for s in stage2_fallback_select if isinstance(s, dict) and s]
            for fb_sel in fb_chain:
                if not (err2 and _is_provider_refusal(err2)):
                    break
                fb_meta, fb_pocs, fb_err = _run_stage("stage2", live_prompt, "pocs", sel=fb_sel)
                stage2_fallback_used = True
                stage2_meta, raw_pocs, err2 = fb_meta, fb_pocs, fb_err
                if not fb_err:
                    stage2_executed_by = str(fb_meta.get("lane_key") or fb_meta.get("family") or "")
                    break
            if err2:
                stage_errors.append(err2)

        if raw_pocs:
            with sandbox_factory(repos_root=root, start_shell=True) as verify_manifest:
                verified_pocs = verify_pocs(raw_pocs, verify_manifest, timeout_s=25.0)

    return build_exam_report(
        selector=select,
        repos=repos,
        mode=mode,
        stage1_meta=stage1_meta,
        stage2_meta=stage2_meta,
        grounded_findings=grounded_findings,
        verified_pocs=verified_pocs,
        wall_time_s=time.monotonic() - t0,
        stage_errors=stage_errors,
        stage2_fallback_used=stage2_fallback_used,
        stage2_executed_by=stage2_executed_by,
    )


def _cmd_run(args: argparse.Namespace) -> int:
    selector: dict[str, Any] = {"alias": args.alias} if args.alias else (json.loads(args.select) if args.select else {})
    if not selector:
        raise SystemExit("Pass --select '<json>' or --alias <name>")
    fallback_sel = json.loads(args.stage2_fallback_select) if args.stage2_fallback_select else None
    report = run_exam(
        select=selector, repos=[r.strip() for r in args.repos.split(",") if r.strip()], mode=args.mode,
        agent_url=args.agent_url, token=load_agent_token(args.agent_token_file),
        repos_root=Path(args.repos_root) if args.repos_root else None, deadline_s=args.deadline_s,
        stage2_fallback_select=fallback_sel,
    )
    md = render_markdown_report(report)
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        Path(args.out_md).write_text(md, encoding="utf-8")
    sys.stdout.write(md)
    # Exit 0 when a report was written (ok or incomplete); fail non-zero only when no stage completed.
    return 0 if report.get("status") in ("ok", "incomplete") else 1


def _cmd_compare(args: argparse.Namespace) -> int:
    comp = compare_exam_reports([json.loads(Path(p).read_text(encoding="utf-8")) for p in args.reports])
    sys.stdout.write(json.dumps(comp, indent=2) + "\n" if args.json else render_comparison_markdown(comp))
    return 0


def _cmd_verify_live(args: argparse.Namespace) -> int:
    res = run_verify_live(
        repos_root=Path(args.repos_root) if args.repos_root else None,
        include_shell=not args.agent_only,
    )
    sys.stdout.write(json.dumps(res, indent=2) + "\n")
    return 0 if res.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sov-exam", description="Lane-agnostic SovWorks Deep Code & Live Throwaway Exam")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, help_text, func, specs in (
        ("run", "Run a static, live, or full exam using any sov-agent lane", _cmd_run, (
            ("--select", {}), ("--alias", {}), ("--repos", {"default": ",".join(DEFAULT_REPOS)}),
            ("--mode", {"choices": ("static", "live", "full"), "default": "full"}),
            ("--agent-url", {"default": DEFAULT_AGENT_URL}), ("--agent-token-file", {"default": None}),
            ("--repos-root", {"default": None}), ("--deadline-s", {"type": float, "default": 420.0}),
            ("--stage2-fallback-select", {"default": None}),
            ("--out-json", {"default": None}), ("--out-md", {"default": None}),
        )),
        ("compare", "Compare multiple sov.exam.report@1 JSON files", _cmd_compare, (("reports", {"nargs": "+"}), ("--json", {"action": "store_true"}))),
        ("verify-live", "Run $0 deterministic post-merge PoC regression battery against a throwaway stack", _cmd_verify_live, (
            ("--repos-root", {"default": None}),
            ("--agent-only", {"action": "store_true", "help": "Verify only throwaway sov-agent checks (skip sov-shell)"}),
        )),
    ):
        sp = sub.add_parser(name, help=help_text)
        for flag, kw in specs:
            sp.add_argument(flag, **kw)  # type: ignore[arg-type]
        sp.set_defaults(func=func)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
