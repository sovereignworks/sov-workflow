"""Tier 2 permanent $0 post-merge executable regression battery over a live throwaway ExamSandbox."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any

from .exam_sandbox import ExamSandbox

_CSRF_RE = re.compile(r'CSRF_TOKEN\s*=\s*"([^"]+)"')


def _opener(jar: CookieJar | None = None) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [urllib.request.ProxyHandler({})]
    if jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(jar))
    return urllib.request.build_opener(*handlers)


def _req(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, Any]:
    hdrs = {**(headers or {}), **({"Content-Type": "application/json"} if body is not None else {})}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            status, raw = int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, raw = int(exc.code), exc.read().decode("utf-8", "replace")
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def _run_check(name: str, fn: Any) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        detail = str(fn())
        return {"name": name, "ok": True, "elapsed_s": round(time.monotonic() - t0, 3), "detail": detail}
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False, "elapsed_s": round(time.monotonic() - t0, 3), "detail": f"{type(exc).__name__}: {exc}"}


def _agent_checks(agent: dict[str, Any]) -> list[dict[str, Any]]:
    op, url = _opener(), str(agent["url"])
    admin_hdr = {"Authorization": f"Bearer {agent['tokens']['exam-admin']}"}
    pub_hdr = {"Authorization": f"Bearer {agent['tokens']['exam-restricted']}"}

    def post(hdr: dict[str, str], payload: dict[str, Any]) -> tuple[int, Any]:
        return _req(op, f"{url}/v1/calls", method="POST", headers=hdr, body={"schema_version": 1, **payload})

    def chk_idempotency() -> str:
        key = uuid.uuid4().hex
        st1, b1 = post(admin_hdr, {"prompt": "hi", "story_id": "A", "idempotency_key": key, "wait_s": 10})
        assert st1 == 200 and b1.get("state") == "done", (st1, b1)
        st2, _ = post(admin_hdr, {"prompt": "hi", "story_id": "B", "idempotency_key": key, "wait_s": 10})
        st3, _ = post(admin_hdr, {"prompt": "hi", "story_id": "A", "exclude_family": b1["family"], "idempotency_key": key, "wait_s": 10})
        assert st2 == 409 and st3 == 409, (st2, st3)
        return "409 on story_id & exclude_family mismatch"

    def chk_input_tiers() -> str:
        assert post(admin_hdr, {"prompt": "hi", "input_tiers": {"bad": 1}, "wait_s": 5})[0] == 400
        return "400 on object input_tiers"

    def chk_restricted_403() -> str:
        assert post(pub_hdr, {"prompt": "hi", "select": {"client": "grok"}, "wait_s": 5})[0] == 403
        return "403 on disallowed client"

    def chk_secret_redaction() -> str:
        st, b = post(admin_hdr, {"prompt": "MOCK_SECRET_ECHO", "select": {"client": "codex"}, "wait_s": 10})
        assert st == 200 and b.get("state") == "done", (st, b)
        tpath = Path(str(b.get("trace_path") or ""))
        assert tpath.is_file() and "sk-exam-throwaway-secret-9999" not in tpath.read_text(encoding="utf-8", errors="replace")
        return "credential redacted in trace"

    def chk_429_failover() -> str:
        st1, b1 = post(admin_hdr, {"prompt": "MOCK_429", "select": {"alias": "exam_ranked"}, "wait_s": 10})
        st2, b2 = post(admin_hdr, {"prompt": "after_429", "select": {"alias": "exam_ranked"}, "wait_s": 10})
        assert st1 == 200 and b1.get("state") == "failed" and st2 == 200 and b2.get("state") == "done" and b2.get("family") == "xai", (b1, b2)
        return "429 auto-failed over openai -> xai"

    return [
        _run_check("agent_idempotency_binding_409", chk_idempotency),
        _run_check("agent_invalid_input_tiers_400", chk_input_tiers),
        _run_check("agent_restricted_policy_403", chk_restricted_403),
        _run_check("agent_bwrap_secret_redaction", chk_secret_redaction),
        _run_check("agent_429_ranked_failover", chk_429_failover),
    ]


def _shell_checks(shell: dict[str, Any]) -> list[dict[str, Any]]:
    jar = CookieJar()
    op = _opener(jar)
    url = str(shell["url"])
    st_home, html = _req(op, f"{url}/")
    m = _CSRF_RE.search(str(html))
    if st_home != 200 or not m:
        return [{"name": "shell_bootstrap_csrf", "ok": False, "elapsed_s": 0.0, "detail": f"home_status={st_home}"}]
    hdr = {"X-Sov-Shell-Token": m.group(1)}

    def chk_restore_undo() -> str:
        _, cw = _req(op, f"{url}/api/vault/works", method="POST", headers=hdr, body={"title": "RegRestore", "doc_type": "novella"})
        wid = cw["bundle"]["work"]["id"]
        _, cs = _req(op, f"{url}/api/vault/works/{wid}/sections", method="POST", headers=hdr, body={"title": "S1", "prose": "original"})
        sid = cs["section"]["id"]
        _, cm = _req(op, f"{url}/api/vault/works/{wid}/milestones", method="POST", headers=hdr, body={"name": "Mark"})
        mid = cm["milestone"]["id"]
        _req(op, f"{url}/api/vault/sections/{sid}", method="PATCH", headers=hdr, body={"patch": {"prose": "edited"}})
        _req(op, f"{url}/api/vault/works/{wid}/milestones/{mid}/restore", method="POST", headers=hdr, body={})
        _, b1 = _req(op, f"{url}/api/vault/works/{wid}", headers=hdr)
        backups = {x["id"] for x in b1["bundle"]["milestones"] if "Auto-backup" in x["name"]}
        assert len(backups) == 1
        _, u = _req(op, f"{url}/api/vault/undo", method="POST", headers=hdr, body={})
        assert u.get("ok") is True
        _, b2 = _req(op, f"{url}/api/vault/works/{wid}", headers=hdr)
        assert [s["prose"] for s in b2["bundle"]["sections"] if s["id"] == sid] == ["edited"]
        assert backups.issubset({x["id"] for x in b2["bundle"]["milestones"]})
        return "undo restored edited prose & preserved Auto-backup"

    def chk_concurrent_drafts() -> str:
        _, cw = _req(op, f"{url}/api/vault/works", method="POST", headers=hdr, body={"title": "RegDrafts", "doc_type": "novella"})
        wid = cw["bundle"]["work"]["id"]
        def hit() -> int:
            st, b = _req(_opener(jar), f"{url}/api/vault/works/{wid}/drafts/next", method="POST", headers=hdr, body={"return_to": "prewriting"})
            assert st == 200, (st, b)
            return int(b["bundle"]["work"]["draft_number"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(hit)
            f2 = pool.submit(hit)
            nums = sorted([f1.result(), f2.result()])
        assert nums == [2, 3], nums
        _, bf = _req(op, f"{url}/api/vault/works/{wid}", headers=hdr)
        archs = sorted(x["name"] for x in bf["bundle"]["milestones"] if "Archive" in x["name"])
        assert archs == ["Draft 1 Archive", "Draft 2 Archive"], archs
        return "concurrent next_draft serialized to [2, 3]"

    return [
        _run_check("shell_milestone_restore_undo", chk_restore_undo),
        _run_check("shell_concurrent_next_draft", chk_concurrent_drafts),
    ]


def run_verify_live(
    *,
    repos_root: Path | None = None,
    include_shell: bool = True,
    sandbox_factory: Any = ExamSandbox,
) -> dict[str, Any]:
    t0 = time.monotonic()
    checks: list[dict[str, Any]] = []
    root_path: Path | None = None
    pids: list[int] = []
    with sandbox_factory(repos_root=repos_root, start_shell=include_shell) as manifest:
        root_path = Path(str(manifest["root"])) if manifest.get("root") else None
        agent = manifest.get("sov_agent") or {}
        if agent.get("pid"):
            pids.append(int(agent["pid"]))
        checks.extend(_agent_checks(agent))
        shell = manifest.get("sov_shell")
        if include_shell and isinstance(shell, dict):
            if shell.get("pid"):
                pids.append(int(shell["pid"]))
            checks.extend(_shell_checks(shell))

    def chk_teardown() -> str:
        if root_path is not None:
            assert not root_path.exists(), f"leftover dir {root_path}"
        for pid in pids:
            try:
                os.kill(pid, 0)
                raise AssertionError(f"leftover pid {pid}")
            except ProcessLookupError:
                pass
        return f"clean teardown ({len(pids)} pids gone)"

    checks.append(_run_check("sandbox_clean_teardown", chk_teardown))
    passed = sum(1 for c in checks if c["ok"])
    return {
        "schema_version": "sov.exam.verify_live@1",
        "ok": passed == len(checks),
        "passed": passed,
        "total": len(checks),
        "elapsed_s": round(time.monotonic() - t0, 3),
        "checks": checks,
    }
