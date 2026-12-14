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
_SAFE_READ_ONLY_TOOLS = frozenset({"read_file", "grep_search", "list_dir", "git_log"})
_EXECUTION_MODES = frozenset({"tool_free", "enforced_subset"})

SpecialistBrokerFn = Callable[[dict[str, Any]], dict[str, Any]]
_broker_caller: SpecialistBrokerFn | None = None
_host_verified_caller: str | None = None
_host_adapter_enforces_tool_subset: bool = False


@dataclass(frozen=True)
class SpecialistRoleSpec:
    role_id: str
    skill_version: str
    allowed_aliases: tuple[str, ...]
    execution_mode: str
    allowed_tools: tuple[str, ...]
    max_timeout_s: float
    skill_instructions: str
    policy_rules: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.skill_version or not self.allowed_aliases:
            raise ValueError(f"invalid_specialist_role_meta:{self.role_id}")
        if self.execution_mode not in _EXECUTION_MODES:
            raise ValueError(f"invalid_execution_mode:{self.execution_mode}")
        if self.execution_mode == "tool_free" and self.allowed_tools:
            raise ValueError(f"tool_free_role_forbids_model_tools:{self.role_id}")
        if self.execution_mode == "enforced_subset" and (
            not self.allowed_tools or any(t not in _SAFE_READ_ONLY_TOOLS for t in self.allowed_tools)
        ):
            raise ValueError(f"unsafe_specialist_role_tools:{self.role_id}")
        if self.max_timeout_s <= 0 or self.max_timeout_s > 900.0:
            raise ValueError(f"invalid_specialist_timeout:{self.role_id}")
        for tool, action in self.policy_rules:
            if not tool or action not in ("allow", "deny"):
                raise ValueError(f"invalid_policy_rule:{tool}:{action}")

    def policy_digest(self) -> str:
        blob = {
            "role_id": self.role_id,
            "skill_version": self.skill_version,
            "allowed_aliases": list(self.allowed_aliases),
            "execution_mode": self.execution_mode,
            "allowed_tools": list(self.allowed_tools),
            "max_timeout_s": self.max_timeout_s,
            "skill_instructions": self.skill_instructions,
            "policy_rules": list(self.policy_rules),
        }
        return hashlib.sha256(json.dumps(blob, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


READ_ONLY_SPECIALIST_ROLES: dict[str, SpecialistRoleSpec] = {
    "code_auditor": SpecialistRoleSpec(
        role_id="code_auditor",
        skill_version="code_auditor@1",
        allowed_aliases=("review_standard", "review_verify"),
        execution_mode="tool_free",
        allowed_tools=(),
        max_timeout_s=300.0,
        skill_instructions="Inspect ONLY the host-validated read-only evidence bundle and return grounded JSON evidence.",
        policy_rules=(("bash", "deny"), ("write_file", "deny"), ("edit_file", "deny")),
    ),
    "architecture_reviewer": SpecialistRoleSpec(
        role_id="architecture_reviewer",
        skill_version="architecture_reviewer@1",
        allowed_aliases=("blueprint_architect", "review_standard"),
        execution_mode="enforced_subset",
        allowed_tools=("read_file", "grep_search", "list_dir"),
        max_timeout_s=300.0,
        skill_instructions="Evaluate module boundaries read-only using allowed tools and cite exact file/symbol evidence.",
        policy_rules=(("read_file", "allow"), ("grep_search", "allow"), ("list_dir", "allow"), ("bash", "deny"), ("write_file", "deny")),
    ),
}


def configure_specialist_caller(
    broker_fn: SpecialistBrokerFn | None,
    *,
    authenticated_caller: str | None = None,
    adapter_enforces_tool_subset: bool = False,
) -> None:
    """Register process-local broker handler and host-verified caller/adapter facts (tokens stay out of DBOS)."""
    global _broker_caller, _host_verified_caller, _host_adapter_enforces_tool_subset
    _broker_caller = broker_fn
    _host_verified_caller = str(authenticated_caller).strip() if authenticated_caller else None
    _host_adapter_enforces_tool_subset = bool(adapter_enforces_tool_subset)


def _validate_one_evidence(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("invalid_host_evidence_item")
    rel, rev, content = str(raw.get("path") or "").strip().replace("\\", "/"), str(raw.get("revision") or "").strip(), str(raw.get("content") or "")
    bad_rel = not rel or rel.startswith("/") or ".." in rel.split("/") or any(c in rel for c in (";", "|", "`", "$", "\n", "\x00"))
    if bad_rel:
        raise ValueError(f"invalid_host_evidence_path:{rel!r}")
    if rev and _ID_RE.fullmatch(rev) is None:
        raise ValueError(f"invalid_host_evidence_revision:{rev!r}")
    if len(content) > 16384:
        raise ValueError(f"host_evidence_item_too_large:{rel}")
    entry = {"path": rel, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(), "content": content}
    return {**entry, "revision": rev} if rev else entry


def _validate_tools(
    spec: SpecialistRoleSpec, requested_tools: tuple[str, ...] | list[str] | None, *, adapter_enforces_tool_subset: bool,
) -> tuple[str, ...]:
    rules = dict(spec.policy_rules)
    if spec.execution_mode == "tool_free":
        if requested_tools:
            raise PermissionError(f"disallowed_specialist_tool:{requested_tools[0]}")
        return ()
    if not adapter_enforces_tool_subset:
        raise PermissionError("adapter_cannot_enforce_tool_subset")
    tools = spec.allowed_tools if requested_tools is None else tuple(str(t or "").strip() for t in requested_tools)
    if not tools:
        raise PermissionError("disallowed_specialist_tool:empty")
    for tool in tools:
        if rules.get(tool) == "deny" or tool not in spec.allowed_tools or tool not in _SAFE_READ_ONLY_TOOLS:
            raise PermissionError(f"disallowed_specialist_tool:{tool}")
    return tuple(dict.fromkeys(tools))


def _resolve_alias(spec: SpecialistRoleSpec, requested_alias: str | None) -> str:
    chosen = spec.allowed_aliases[0] if not requested_alias else str(requested_alias).strip()
    if chosen not in spec.allowed_aliases:
        raise PermissionError(f"disallowed_specialist_alias:{chosen}")
    return chosen


def _build_prompt(spec: SpecialistRoleSpec, bundle: list[dict[str, str]], task: str, portable_prior: dict[str, Any] | None) -> str:
    ev_text = "\n".join(
        f"--- {e['path']} (rev={e.get('revision', 'pinned')}, sha256={e['sha256'][:12]}) ---\n{e['content']}"
        for e in bundle
    )
    prior_block = "" if not portable_prior else f"\n\nPORTABLE_PRIOR_CONTEXT:\n{json.dumps(portable_prior, sort_keys=True)}"
    return (
        f"ROLE: {spec.role_id} ({spec.skill_version}, READ-ONLY, MODE={spec.execution_mode})\n"
        f"INSTRUCTIONS: {spec.skill_instructions}\n\n"
        f"HOST_VALIDATED_EVIDENCE:\n{ev_text or '(none)'}{prior_block}\n\n"
        f"TASK:\n{task}"
    )


def build_specialist_request(
    *,
    caller: str,
    role_id: str,
    request_id: str,
    task: str,
    host_evidence: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
    requested_tools: tuple[str, ...] | list[str] | None = None,
    requested_alias: str | None = None,
    adapter_enforces_tool_subset: bool = False,
    timeout_s: float | None = None,
    continue_workflow_id: str | None = None,
    portable_prior: dict[str, Any] | None = None,
    roles: dict[str, SpecialistRoleSpec] | None = None,
) -> dict[str, Any]:
    """Validate and freeze a bounded, read-only specialist broker request with policy & skill digests."""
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
    tools = _validate_tools(spec, requested_tools, adapter_enforces_tool_subset=adapter_enforces_tool_subset)
    alias = _resolve_alias(spec, requested_alias)
    bundle = [_validate_one_evidence(raw) for raw in host_evidence]
    bound_timeout = spec.max_timeout_s if timeout_s is None else float(timeout_s)
    if bound_timeout <= 0 or bound_timeout > spec.max_timeout_s:
        raise ValueError("specialist_timeout_exceeds_role_limit")
    workflow_id = f"specialist:{clean_caller}:{clean_role}:{clean_req}"
    manifest = [{k: e[k] for k in ("path", "sha256", "revision") if k in e} for e in bundle]
    bundle_sha = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    payload: dict[str, Any] = {
        "caller": clean_caller,
        "role_id": clean_role,
        "skill_version": spec.skill_version,
        "request_id": clean_req,
        "workflow_id": workflow_id,
        "idempotency_key": f"wf:{workflow_id}",
        "policy_digest": spec.policy_digest(),
        "execution_mode": spec.execution_mode,
        "workspace_mode": "none" if spec.execution_mode == "tool_free" else "read_only",
        "selected_alias": alias,
        "select": {"alias": alias},
        "writable_workspace": False,
        "allowed_tools": list(tools),
        "host_evidence_manifest": manifest,
        "evidence_bundle_sha256": bundle_sha,
        "timeout_s": bound_timeout,
        "continue_workflow_id": str(continue_workflow_id).strip() if continue_workflow_id else None,
        "portable_prior": portable_prior,
        "prompt": _build_prompt(spec, bundle, clean_task, portable_prior),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    payload["request_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload


def get_specialist_result(workflow_id: str, *, caller: str) -> dict[str, Any]:
    """Fetch a persisted specialist workflow result strictly scoped to its authenticated caller."""
    wf_id = str(workflow_id or "").strip()
    status = DBOS.get_workflow_status(wf_id) if wf_id else None
    if status is None or status.status != "SUCCESS":
        raise LookupError("specialist_workflow_not_found")
    prior = dict(DBOS.retrieve_workflow(wf_id).get_result())
    if prior.get("caller") != str(caller or "").strip():
        raise PermissionError("specialist_result_principal_mismatch")
    return prior


def _resolve_portable_continuation(
    caller: str, role_id: str, policy_digest: str, continue_workflow_id: str | None,
) -> dict[str, Any] | None:
    if not continue_workflow_id:
        return None
    prior_status = DBOS.get_workflow_status(continue_workflow_id)
    if prior_status is None or prior_status.status != "SUCCESS":
        raise ValueError("continuation_workflow_not_found")
    prior = dict(DBOS.retrieve_workflow(continue_workflow_id).get_result())
    if prior.get("caller") != caller or prior.get("role_id") != role_id:
        raise PermissionError("continuation_principal_mismatch")
    if prior.get("policy_digest") != policy_digest:
        raise RuntimeError("policy_changed_before_continuation")
    if not prior.get("ok"):
        raise ValueError("continuation_prior_not_completed")
    return {
        "prior_workflow_id": prior["workflow_id"],
        "prior_alias": prior.get("selected_alias"),
        "prior_skill_version": prior.get("skill_version"),
        "prior_evidence_bundle_sha256": prior.get("evidence_bundle_sha256"),
        "prior_answer": str(prior.get("answer") or "")[:4000],
        "prior_evidence": list(prior.get("evidence") or []),
    }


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
        "skill_version": request["skill_version"],
        "caller": request["caller"],
        "request_id": request["request_id"],
        "workflow_id": request["workflow_id"],
        "policy_digest": request["policy_digest"],
        "request_hash": request["request_hash"],
        "idempotency_key": request["idempotency_key"],
        "selected_alias": request["selected_alias"],
        "continue_workflow_id": request["continue_workflow_id"],
        "call_id": raw.get("call_id") or raw.get("id"),
        "lane_key": raw.get("lane_key"),
        "family": raw.get("family"),
        "execution_mode": request["execution_mode"],
        "workspace_mode": request["workspace_mode"],
        "writable_workspace": False,
        "allowed_tools": list(request["allowed_tools"]),
        "host_evidence_manifest": list(request["host_evidence_manifest"]),
        "evidence_bundle_sha256": request["evidence_bundle_sha256"],
        "trace_path": raw.get("trace_path"),
        "answer": str(raw.get("answer") or ""),
        "error": str(raw.get("error") or ""),
        "evidence": evidence,
        "attestation": dict(raw.get("attestation") or {}),
    }


@DBOS.workflow()
def _specialist_role_workflow(request: dict[str, Any]) -> dict[str, Any]:
    DBOS.set_event("specialist_meta", {"role_id": request["role_id"], "skill_version": request["skill_version"], "policy_digest": request["policy_digest"]})
    result = _call_specialist_broker_step(request)
    DBOS.set_event("specialist_state", {"state": result["state"], "call_id": result["call_id"]})
    return result


def _assert_replay_matches(result: dict[str, Any], req: dict[str, Any]) -> None:
    if result.get("policy_digest") != req["policy_digest"]:
        raise RuntimeError("policy_changed_before_replay")
    if result.get("request_hash") != req["request_hash"]:
        raise RuntimeError("idempotency_conflict")


def invoke_specialist_role(
    *,
    caller: str | None = None,
    role_id: str,
    request_id: str,
    task: str,
    host_evidence: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
    requested_tools: tuple[str, ...] | list[str] | None = None,
    requested_alias: str | None = None,
    timeout_s: float | None = None,
    continue_workflow_id: str | None = None,
    roles: dict[str, SpecialistRoleSpec] | None = None,
) -> dict[str, Any]:
    """Durably invoke a read-only specialist role with portable model-agnostic follow-up."""
    effective_caller = _host_verified_caller or str(caller or "").strip()
    if _host_verified_caller and caller is not None and str(caller).strip() != _host_verified_caller:
        raise PermissionError("caller_identity_mismatch")
    catalog = READ_ONLY_SPECIALIST_ROLES if roles is None else roles
    clean_role = str(role_id or "").strip()
    if clean_role not in catalog:
        raise PermissionError(f"disallowed_specialist_role:{clean_role}")
    portable_prior = _resolve_portable_continuation(
        effective_caller, clean_role, catalog[clean_role].policy_digest(),
        str(continue_workflow_id).strip() if continue_workflow_id else None,
    )
    req = build_specialist_request(
        caller=effective_caller, role_id=clean_role, request_id=request_id, task=task,
        host_evidence=host_evidence, requested_tools=requested_tools, requested_alias=requested_alias,
        adapter_enforces_tool_subset=_host_adapter_enforces_tool_subset, timeout_s=timeout_s,
        continue_workflow_id=continue_workflow_id, portable_prior=portable_prior, roles=roles,
    )
    wf_id = req["workflow_id"]
    existing = DBOS.get_workflow_status(wf_id)
    if existing is not None and existing.status == "SUCCESS":
        prior = dict(DBOS.retrieve_workflow(wf_id).get_result())
        _assert_replay_matches(prior, req)
        return {**prior, "duplicate": True}
    with SetWorkflowID(wf_id):
        result = _specialist_role_workflow(req)
    _assert_replay_matches(result, req)
    return {**result, "duplicate": existing is not None}
