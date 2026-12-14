"""Opt-in DBOS durable callable read-only SOV-AGENT specialist role workflow (local PoC)."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dbos import DBOS, SetWorkflowID

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?$")
_SAFE_READ_ONLY_TOOLS = frozenset({"read_file", "grep_search", "list_dir", "git_log"})

SpecialistBrokerFn = Callable[[dict[str, Any]], dict[str, Any]]
_broker_caller: SpecialistBrokerFn | None = None


@dataclass(frozen=True)
class SpecialistRoleSpec:
    role_id: str
    select: tuple[tuple[str, str], ...]
    allowed_tools: tuple[str, ...]
    max_timeout_s: float
    skill_instructions: str

    def __post_init__(self) -> None:
        if not self.allowed_tools or any(t not in _SAFE_READ_ONLY_TOOLS for t in self.allowed_tools):
            raise ValueError(f"unsafe_specialist_role_tools:{self.role_id}")
        if self.max_timeout_s <= 0 or self.max_timeout_s > 900.0:
            raise ValueError(f"invalid_specialist_timeout:{self.role_id}")


READ_ONLY_SPECIALIST_ROLES: dict[str, SpecialistRoleSpec] = {
    "code_auditor": SpecialistRoleSpec(
        role_id="code_auditor",
        select=(("alias", "review_standard"),),
        allowed_tools=("read_file", "grep_search", "list_dir"),
        max_timeout_s=300.0,
        skill_instructions="Inspect read-only workspace files and return grounded JSON evidence with file:line citations.",
    ),
    "architecture_reviewer": SpecialistRoleSpec(
        role_id="architecture_reviewer",
        select=(("alias", "blueprint_architect"),),
        allowed_tools=("read_file", "grep_search", "list_dir", "git_log"),
        max_timeout_s=300.0,
        skill_instructions="Evaluate module boundaries read-only and return grounded file/symbol evidence.",
    ),
}


def configure_specialist_caller(broker_fn: SpecialistBrokerFn | None) -> None:
    """Register process-local SOV-AGENT broker handler (keeps bearer tokens out of DBOS state)."""
    global _broker_caller
    _broker_caller = broker_fn


def _validate_repos(repos: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in repos:
        val = str(raw or "").strip()
        if not val or _REPO_RE.fullmatch(val) is None or any(part in (".", "..") for part in val.split("/")):
            raise ValueError(f"invalid_workspace_repo:{raw!r}")
        cleaned.append(val)
    return tuple(dict.fromkeys(cleaned))


def _validate_tools(spec: SpecialistRoleSpec, requested_tools: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if requested_tools is None:
        return spec.allowed_tools
    tools = tuple(str(t or "").strip() for t in requested_tools)
    if not tools:
        raise PermissionError("disallowed_specialist_tool:empty")
    for tool in tools:
        if tool not in spec.allowed_tools or tool not in _SAFE_READ_ONLY_TOOLS:
            raise PermissionError(f"disallowed_specialist_tool:{tool}")
    return tuple(dict.fromkeys(tools))


def build_specialist_request(
    *,
    caller: str,
    role_id: str,
    request_id: str,
    task: str,
    workspace_repos: tuple[str, ...] | list[str] = (),
    requested_tools: tuple[str, ...] | list[str] | None = None,
    timeout_s: float | None = None,
    resume_session_id: str | None = None,
    roles: dict[str, SpecialistRoleSpec] | None = None,
) -> dict[str, Any]:
    """Validate and freeze a bounded, read-only specialist broker request with deterministic hashes."""
    catalog = READ_ONLY_SPECIALIST_ROLES if roles is None else roles
    clean_role = str(role_id or "").strip()
    if clean_role not in catalog:
        raise PermissionError(f"disallowed_specialist_role:{clean_role}")
    spec = catalog[clean_role]
    clean_caller, clean_req = str(caller or "").strip(), str(request_id or "").strip()
    if not _ID_RE.fullmatch(clean_caller) or not _ID_RE.fullmatch(clean_req):
        raise ValueError("invalid_caller_or_request_id")
    clean_task = str(task or "").strip()
    if not clean_task:
        raise ValueError("empty_specialist_task")
    tools = _validate_tools(spec, requested_tools)
    repos = _validate_repos(workspace_repos)
    bound_timeout = spec.max_timeout_s if timeout_s is None else float(timeout_s)
    if bound_timeout <= 0 or bound_timeout > spec.max_timeout_s:
        raise ValueError("specialist_timeout_exceeds_role_limit")
    workflow_id = f"specialist:{clean_caller}:{clean_role}:{clean_req}"
    payload: dict[str, Any] = {
        "caller": clean_caller,
        "role_id": clean_role,
        "request_id": clean_req,
        "workflow_id": workflow_id,
        "idempotency_key": f"wf:{workflow_id}",
        "select": dict(spec.select),
        "writable_workspace": False,
        "allowed_tools": list(tools),
        "workspace_repos": list(repos),
        "timeout_s": bound_timeout,
        "resume_session_id": str(resume_session_id).strip() if resume_session_id else None,
        "prompt": (
            f"ROLE: {clean_role} (READ-ONLY)\n"
            f"ALLOWED_TOOLS: {', '.join(tools)}\n"
            f"INSTRUCTIONS: {spec.skill_instructions}\n\n"
            f"TASK:\n{clean_task}"
        ),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    payload["request_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload


@DBOS.step()
def _call_specialist_broker_step(request: dict[str, Any]) -> dict[str, Any]:
    if _broker_caller is None:
        raise RuntimeError("specialist_broker_handler_not_configured")
    raw = _broker_caller(request)
    if not isinstance(raw, dict):
        raise RuntimeError("invalid_specialist_broker_response")
    state = str(raw.get("state") or "unknown")
    evidence = [e for e in (raw.get("evidence") or []) if isinstance(e, dict)]
    return {
        "ok": state == "done",
        "state": state,
        "role_id": request["role_id"],
        "caller": request["caller"],
        "request_id": request["request_id"],
        "workflow_id": request["workflow_id"],
        "request_hash": request["request_hash"],
        "idempotency_key": request["idempotency_key"],
        "call_id": raw.get("call_id") or raw.get("id"),
        "lane_key": raw.get("lane_key"),
        "family": raw.get("family"),
        "session_id": raw.get("session_id"),
        "writable_workspace": False,
        "allowed_tools": list(request["allowed_tools"]),
        "answer": str(raw.get("answer") or ""),
        "error": str(raw.get("error") or ""),
        "evidence": evidence,
        "attestation": dict(raw.get("attestation") or {}),
    }


@DBOS.workflow()
def _specialist_role_workflow(request: dict[str, Any]) -> dict[str, Any]:
    DBOS.set_event("specialist_meta", {"role_id": request["role_id"], "request_hash": request["request_hash"]})
    result = _call_specialist_broker_step(request)
    DBOS.set_event("specialist_state", {"state": result["state"], "call_id": result["call_id"]})
    return result


def invoke_specialist_role(
    *,
    caller: str,
    role_id: str,
    request_id: str,
    task: str,
    workspace_repos: tuple[str, ...] | list[str] = (),
    requested_tools: tuple[str, ...] | list[str] | None = None,
    timeout_s: float | None = None,
    resume_session_id: str | None = None,
    roles: dict[str, SpecialistRoleSpec] | None = None,
) -> dict[str, Any]:
    """Durably invoke a read-only specialist role with fail-closed policy and idempotent replay."""
    req = build_specialist_request(
        caller=caller,
        role_id=role_id,
        request_id=request_id,
        task=task,
        workspace_repos=workspace_repos,
        requested_tools=requested_tools,
        timeout_s=timeout_s,
        resume_session_id=resume_session_id,
        roles=roles,
    )
    wf_id = req["workflow_id"]
    existing = DBOS.get_workflow_status(wf_id)
    if existing is not None and existing.status == "SUCCESS":
        prior = dict(DBOS.retrieve_workflow(wf_id).get_result())
        if prior.get("request_hash") != req["request_hash"]:
            raise RuntimeError("idempotency_conflict")
        return {**prior, "duplicate": True}
    with SetWorkflowID(wf_id):
        result = _specialist_role_workflow(req)
    if result.get("request_hash") != req["request_hash"]:
        raise RuntimeError("idempotency_conflict")
    return {**result, "duplicate": existing is not None}
