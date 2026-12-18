"""Opt-in DBOS durable callable read-only SOV-AGENT specialist role workflow (local PoC)."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID, SetWorkflowTimeout

from .specialist_memory import build_gated_memory_context, render_gated_memory_block

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_SAFE_READ_ONLY_TOOLS = frozenset({"read_file", "grep_search", "list_dir", "git_log"})
_EXECUTION_MODES = frozenset({"tool_free", "enforced_subset"})
HQ_OPS_ROLE_ID = "hq_ops"
HQ_OPS_DISPLAY_NAME = "HQ Operations"
HQ_AULE_ROLE_ID = "hq_aule"
HQ_AULE_SKILL_VERSION = "ops_triage.v1"
HQ_OPS_PACK_FORMAT = "hq_ops.pack.v1"
HQ_AULE_LOCAL_SELECTOR: dict[str, str] = {"client": "local", "family": "local", "model": "qwen4-35b-a3b"}
_TRIAGE_KEYS = frozenset({"job_id", "owner", "heartbeat_age_s", "progress_age_s", "stall_after_s"})
_PACK_REQUIRED_KEYS = frozenset({"role_id", "skill_version", "instructions", "memory_id", "memory_revision", "scheduler_owner", "evidence_refs"})
_DISPATCH_KEYS = ("memory_context_digest", "memory_provenance", "memory_excluded_count", "dependency_receipts")
_RESULT_META_KEYS = (
    *_DISPATCH_KEYS,
    "display_name", "legacy_role_ids", "pack_format", "pack_sha256",
    "memory_id", "memory_revision", "scheduler_owner", "memory_digest",
    "evidence_refs", "triage_input", "deterministic_triage", "include_explanation", "no_autonomous_actions",
)

SpecialistBrokerFn = Callable[[dict[str, Any]], dict[str, Any]]
_broker_caller: SpecialistBrokerFn | None = None
_host_verified_caller: str | None = None
_host_adapter_enforces_tool_subset: bool = False
_submit_lock = threading.Lock()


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
    alias_selectors: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()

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
        blob: dict[str, Any] = {
            "role_id": self.role_id,
            "skill_version": self.skill_version,
            "allowed_aliases": list(self.allowed_aliases),
            "execution_mode": self.execution_mode,
            "allowed_tools": list(self.allowed_tools),
            "max_timeout_s": self.max_timeout_s,
            "skill_instructions": self.skill_instructions,
            "policy_rules": list(self.policy_rules),
        }
        if self.alias_selectors:
            blob["alias_selectors"] = [[k, [list(pair) for pair in pairs]] for k, pairs in self.alias_selectors]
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


def _resolve_select(spec: SpecialistRoleSpec, alias: str) -> dict[str, str]:
    mapping = {k: dict(pairs) for k, pairs in spec.alias_selectors}
    return dict(mapping[alias]) if alias in mapping else {"alias": alias}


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


def _pin_specialist_memory(
    payload: dict[str, Any], memory_meta: dict[str, Any] | None, spec: SpecialistRoleSpec, task: str,
) -> None:
    if not memory_meta:
        return
    if memory_meta.keys() & (payload.keys() | set(_DISPATCH_KEYS) | {"dispatch_hash", "memory_scope"}):
        raise RuntimeError("authority_changed_before_replay")
    payload.update(memory_meta)
    if payload["role_id"] == HQ_OPS_ROLE_ID and payload.get("pack_sha256"):
        # Instructions embed the approved snapshot. Keep all other role policy bound.
        payload["authority_digest"] = replace(spec, skill_instructions="").policy_digest()
        payload["task_digest"] = _hq_task_digest(task, payload)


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
    memory_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and freeze a bounded, read-only specialist broker request with policy, skill, and memory digests."""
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
        "select": _resolve_select(spec, alias),
        "writable_workspace": False,
        "allowed_tools": list(tools),
        "host_evidence_manifest": manifest,
        "evidence_bundle_sha256": bundle_sha,
        "timeout_s": bound_timeout,
        "continue_workflow_id": str(continue_workflow_id).strip() if continue_workflow_id else None,
        "portable_prior": portable_prior,
        "prompt": _build_prompt(spec, bundle, clean_task, portable_prior),
    }
    _pin_specialist_memory(payload, memory_meta, spec, clean_task)
    payload["request_hash"] = _request_hash(payload)
    return payload


def _request_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_stored_request(status: Any) -> dict[str, Any]:
    raw_in = getattr(status, "input", None)
    if isinstance(raw_in, dict):
        args = raw_in.get("args")
        if isinstance(args, (list, tuple)) and args and isinstance(args[0], dict):
            return dict(args[0])
    return {}


def _pending_summary(req: dict[str, Any], *, state: str = "PENDING") -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "completed": False,
        "state": state,
        "role_id": req["role_id"],
        "skill_version": req["skill_version"],
        "caller": req["caller"],
        "request_id": req["request_id"],
        "workflow_id": req["workflow_id"],
        "policy_digest": req["policy_digest"],
        "request_hash": req["request_hash"],
        "selected_alias": req["selected_alias"],
        "evidence_bundle_sha256": req["evidence_bundle_sha256"],
    }
    for key in _RESULT_META_KEYS:
        if key in req:
            out[key] = req[key]
    return out


def get_specialist_result(workflow_id: str, *, caller: str) -> dict[str, Any]:
    """Fetch a persisted or in-flight specialist workflow result strictly scoped to its authenticated caller."""
    wf_id, clean_caller = str(workflow_id or "").strip(), str(caller or "").strip()
    if _host_verified_caller and clean_caller != _host_verified_caller:
        raise PermissionError("specialist_result_principal_mismatch")
    status = DBOS.get_workflow_status(wf_id) if wf_id else None
    if status is None:
        raise LookupError("specialist_workflow_not_found")
    if status.status == "SUCCESS":
        prior = dict(DBOS.retrieve_workflow(wf_id).get_result())
        if prior.get("caller") != clean_caller:
            raise PermissionError("specialist_result_principal_mismatch")
        return {**prior, "completed": True}
    stored = _extract_stored_request(status)
    if stored.get("caller") != clean_caller:
        raise PermissionError("specialist_result_principal_mismatch")
    if status.status in ("PENDING", "ENQUEUED"):
        return _pending_summary(stored, state=str(status.status))
    return {"ok": False, "completed": True, "state": str(status.status), "workflow_id": wf_id, "caller": clean_caller, "error": str(status.error or status.status)}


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
    res: dict[str, Any] = {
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
    for key in _RESULT_META_KEYS:
        if key in request:
            res[key] = request[key]
    return res


def _parse_model_json_obj(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if "{" not in raw:
        return None
    dec, pos, last = json.JSONDecoder(), 0, None
    while (idx := raw.find("{", pos)) != -1:
        try:
            obj, end = dec.raw_decode(raw, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            last = obj
        pos = max(end, idx + 1)
    return last


def _rules_only_triage_result(request: dict[str, Any], auth_verdict: dict[str, Any]) -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": True,
        "state": "done",
        "verdict_ok": True,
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
        "call_id": None,
        "lane_key": None,
        "family": None,
        "execution_mode": "deterministic_rules",
        "workspace_mode": request["workspace_mode"],
        "writable_workspace": False,
        "allowed_tools": list(request["allowed_tools"]),
        "host_evidence_manifest": list(request["host_evidence_manifest"]),
        "evidence_bundle_sha256": request["evidence_bundle_sha256"],
        "trace_path": None,
        "answer": "",
        "error": "",
        "evidence": [],
        "attestation": {},
        "triage_verdict": dict(auth_verdict),
        "state_classification": auth_verdict["state"],
        "next_owner": auth_verdict["next_owner"],
        "explanation_requested": False,
        "explanation_ok": None,
        "explanation_status": "skipped",
        "explanation_error": "",
        "model_prose_agreed": None,
        "model_disagreement": None,
        "no_autonomous_actions": True,
    }
    for key in _RESULT_META_KEYS:
        if key in request:
            res[key] = request[key]
    return res


def _compare_model_prose(answer: str, auth_verdict: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    parsed = _parse_model_json_obj(answer) or {}
    model_state = str(parsed.get("state") or parsed.get("status") or "").strip().lower() or None
    model_owner = str(parsed.get("next_owner") or parsed.get("next_action_owner") or "").strip() or None
    if model_state == auth_verdict["state"] and model_owner == auth_verdict["next_owner"]:
        return True, None
    return False, {
        "authoritative_state": auth_verdict["state"], "model_state": model_state,
        "authoritative_next_owner": auth_verdict["next_owner"], "model_next_owner": model_owner,
    }


def _reconcile_deterministic_triage(request: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Keep verified deterministic verdict while preserving broker failure honestly (never ok=True on failed inference)."""
    auth_verdict = request.get("deterministic_triage")
    if not isinstance(auth_verdict, dict):
        return result
    base: dict[str, Any] = {
        **result,
        "verdict_ok": True,
        "triage_verdict": dict(auth_verdict),
        "state_classification": auth_verdict["state"],
        "next_owner": auth_verdict["next_owner"],
        "explanation_requested": True,
        "no_autonomous_actions": True,
    }
    broker_state = str(result.get("state") or "failed")
    if not (bool(result.get("ok")) and broker_state == "done"):
        err_text = str(result.get("error") or "")
        return {
            **base,
            "ok": False,
            "state": broker_state,
            "error": err_text,
            "explanation_ok": False,
            "explanation_status": broker_state,
            "explanation_error": err_text or broker_state,
            "model_prose_agreed": None,
            "model_disagreement": None,
        }
    agreed, disagreement = _compare_model_prose(str(result.get("answer") or ""), auth_verdict)
    return {
        **base,
        "ok": True,
        "state": "done",
        "explanation_ok": True,
        "explanation_status": "done",
        "explanation_error": "",
        "model_prose_agreed": agreed,
        "model_disagreement": disagreement,
    }


@DBOS.workflow()
def _specialist_role_workflow(request: dict[str, Any]) -> dict[str, Any]:
    keys = ("role_id", "skill_version", "policy_digest", "caller", "request_hash", *_DISPATCH_KEYS)
    DBOS.set_event("specialist_meta", {key: request[key] for key in keys if key in request})
    auth_verdict = request.get("deterministic_triage")
    if isinstance(auth_verdict, dict) and not request.get("include_explanation", False):
        result = _rules_only_triage_result(request, auth_verdict)
    else:
        try:
            raw_result = _call_specialist_broker_step(request)
        except Exception as exc:
            if not isinstance(auth_verdict, dict):
                raise
            raw_result = {**_rules_only_triage_result(request, auth_verdict), "ok": False, "state": "failed", "error": str(exc), "execution_mode": request["execution_mode"]}
        result = _reconcile_deterministic_triage(request, raw_result)
    DBOS.set_event("specialist_state", {"state": result["state"], "call_id": result["call_id"]})
    return result


def _assert_replay_matches(result: dict[str, Any], req: dict[str, Any], *, key: str = "request_hash") -> None:
    if result.get("policy_digest") != req["policy_digest"]:
        raise RuntimeError("policy_changed_before_replay")
    if key not in req or result.get(key) != req[key]:
        raise RuntimeError("idempotency_conflict")


def _triage_task(data: dict[str, Any]) -> str:
    return (
        "Question: is this worker stalled, and who owns the next action?\n"
        f"SYNTHETIC_TASK_INPUT:\n{json.dumps(data, sort_keys=True)}"
    )


def _hq_task_digest(task: str, req: dict[str, Any]) -> str:
    triage = req.get("triage_input")
    # A default supplied by the pack belongs to the snapshot, not the caller's task.
    if req.get("default_stall_after") and isinstance(triage, dict) and task == _triage_task(triage):
        triage = {k: v for k, v in triage.items() if k != "stall_after_s"}
        task = _triage_task(triage)
    canonical = json.dumps([task, triage], sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _matches_original_task(stored: dict[str, Any], req: dict[str, Any]) -> bool:
    if "task_digest" in stored:
        return stored["task_digest"] == req["task_digest"]
    # Older admissions stored only the rendered prompt and resolved triage input.
    # Refuse ambiguous task boundaries or a change to the resolved input.
    parts = stored["prompt"].split("\n\nTASK:\n")
    if len(parts) != 2 or stored.get("triage_input") != req.get("triage_input"):
        return False
    return _hq_task_digest(parts[1], req) == req["task_digest"]


def _assert_admission_matches(stored: dict[str, Any], req: dict[str, Any]) -> None:
    if "dispatch_hash" in req or "dispatch_hash" in stored:
        if stored.get("caller") != req["caller"]:
            raise PermissionError("caller_identity_mismatch")
        return _assert_replay_matches(stored, req, key="dispatch_hash")
    if req["role_id"] != HQ_OPS_ROLE_ID or not (req.get("pack_sha256") and stored.get("pack_sha256")):
        return _assert_replay_matches(stored, req)
    authority = (
        "caller", "role_id", "request_id", "skill_version", "execution_mode",
        "workspace_mode", "writable_workspace", "allowed_tools", "selected_alias",
        "select", "include_explanation", "no_autonomous_actions",
    )
    if "authority_digest" in stored:
        authority += ("authority_digest",)
    if any(stored.get(key) != req.get(key) for key in authority):
        raise RuntimeError("authority_changed_before_replay")
    if not _matches_original_task(stored, req):
        raise RuntimeError("idempotency_conflict")
    if any(stored.get(key) != req.get(key) for key in ("continue_workflow_id", "timeout_s")):
        raise RuntimeError("idempotency_conflict")
    if stored["pack_sha256"] == req["pack_sha256"] and "task_digest" in stored:
        _assert_replay_matches(stored, req)


def _handle_existing_workflow(existing: Any, wf_id: str, req: dict[str, Any], *, wait: bool) -> dict[str, Any]:
    stored = _extract_stored_request(existing)
    _assert_admission_matches(stored, req)
    if existing.status != "SUCCESS" and not wait:
        return {**_pending_summary(stored, state=str(existing.status)), "duplicate": True}
    prior = dict(DBOS.retrieve_workflow(wf_id).get_result())
    _assert_replay_matches(prior, stored)
    if "deterministic_triage" in stored:
        prior["deterministic_triage"] = stored["deterministic_triage"]
    return {**prior, "completed": True, "duplicate": True}


def _start_or_attach_workflow(wf_id: str, req: dict[str, Any], *, wait: bool) -> dict[str, Any]:
    timeout_s = float(req["timeout_s"])
    handle: Any = None
    with _submit_lock:
        existing = DBOS.get_workflow_status(wf_id)
        if existing is None:
            with SetWorkflowID(wf_id), SetWorkflowTimeout(timeout_s):
                handle = DBOS.start_workflow(_specialist_role_workflow, req)
            admitted = DBOS.get_workflow_status(wf_id)
            stored = _extract_stored_request(admitted)
            if stored and stored.get("request_hash") != req["request_hash"]:
                # Another process won admission between lookup and start.
                existing = admitted
            elif not wait:
                return {**_pending_summary(req), "duplicate": False}
    if existing is not None:
        return _handle_existing_workflow(existing, wf_id, req, wait=wait)
    result = dict(handle.get_result())
    _assert_replay_matches(result, req)
    return {**result, "completed": True, "duplicate": False}


def _dependency_receipt(dependency: str | dict[str, str], caller: str) -> dict[str, Any]:
    if isinstance(dependency, str):
        dependency = {"workflow_id": dependency}
    if not isinstance(dependency, dict) or dependency.keys() - {"workflow_id", "expected_digest"}:
        raise ValueError("invalid_specialist_dependency")
    wf_id = dependency.get("workflow_id")
    if not isinstance(wf_id, str) or not wf_id:
        raise ValueError("invalid_specialist_dependency")
    status = DBOS.get_workflow_status(wf_id)
    if status is None or status.status != "SUCCESS" or status.name != _specialist_role_workflow.__name__:
        raise ValueError("specialist_dependency_not_successful")
    stored = _extract_stored_request(status)
    if stored.get("caller") != caller:
        raise PermissionError("specialist_dependency_principal_mismatch")
    prior = get_specialist_result(wf_id, caller=caller)
    if not prior.get("ok") or prior.get("workflow_id") != wf_id:
        raise ValueError("specialist_dependency_not_successful")
    _assert_replay_matches(prior, stored)
    memory_digest = stored.get("memory_context_digest")
    if "expected_digest" in dependency and dependency["expected_digest"] != (memory_digest or stored["policy_digest"]):
        raise ValueError("specialist_dependency_digest_mismatch")
    return {
        "workflow_id": wf_id, "status": status.status, "policy_digest": stored["policy_digest"],
        "memory_context_digest": memory_digest,
    }


def _dispatch_with_memory(
    req: dict[str, Any], records: Iterable[Mapping[str, Any]], scope: Mapping[str, str],
    dependencies: list[str | dict[str, str]], now_utc: datetime | str | None, wait: bool,
) -> dict[str, Any]:
    if not _host_verified_caller or req["caller"] != _host_verified_caller:
        raise PermissionError("verified_specialist_caller_required")
    target = {"caller": req["caller"], "role_id": req["role_id"]}
    if any(key in scope and scope[key] != value for key, value in target.items()):
        raise PermissionError("specialist_memory_scope_mismatch")
    if not isinstance(dependencies, list):
        raise ValueError("invalid_specialist_dependencies")
    req["memory_scope"] = {**scope, **target}
    req["dependency_receipts"] = [_dependency_receipt(dep, req["caller"]) for dep in dependencies]
    # One admission per gated request ID, including across caller and role changes.
    wf_id = f"specialist-memory:{req['request_id']}"
    req.update(workflow_id=wf_id, idempotency_key=f"wf:{wf_id}")
    del req["request_hash"]
    req["dispatch_hash"] = _request_hash(req)
    existing = DBOS.get_workflow_status(wf_id)
    if existing is not None:
        return _handle_existing_workflow(existing, wf_id, req, wait=wait)

    bundle = build_gated_memory_context(records, target_scope=req["memory_scope"], now_utc=now_utc)
    if block := render_gated_memory_block(bundle):
        req["prompt"] += "\n\n" + block
    req.update(
        memory_context_digest=bundle["context_digest"], memory_provenance=bundle["provenance"],
        memory_excluded_count=len(bundle["excluded"]),
    )
    req["request_hash"] = _request_hash(req)
    return _start_or_attach_workflow(wf_id, req, wait=wait)


def _effective_caller(caller: str | None) -> str:
    effective_caller = _host_verified_caller or str(caller or "").strip()
    if _host_verified_caller and caller is not None and str(caller).strip() != _host_verified_caller:
        raise PermissionError("caller_identity_mismatch")
    return effective_caller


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
    wait: bool = True,
    memory_meta: dict[str, Any] | None = None,
    memory_records: Iterable[Mapping[str, Any]] | None = None,
    memory_scope: Mapping[str, str] | None = None,
    dependencies: list[str | dict[str, str]] | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Invoke a read-only specialist. Gated dispatch requires a host-authenticated caller.

    Pass the host program in memory_scope. Dependency pins identify the upstream
    memory context, falling back to policy for workflows without gated memory.
    """
    effective_caller = _effective_caller(caller)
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
        memory_meta=memory_meta,
    )
    if any(value is not None for value in (memory_records, memory_scope, dependencies, now_utc)):
        if memory_meta or catalog[clean_role].role_id != clean_role:
            raise PermissionError("invalid_specialist_memory_authority")
        return _dispatch_with_memory(
            req, () if memory_records is None else memory_records,
            {"program": "sov-workflow"} if memory_scope is None else memory_scope,
            [] if dependencies is None else dependencies, now_utc, wait,
        )
    return _start_or_attach_workflow(req["workflow_id"], req, wait=wait)


def _normalize_pack_evidence(raw_refs: Any, memory_revision: str) -> tuple[list[dict[str, str]], list[str]]:
    if not isinstance(raw_refs, list) or not raw_refs:
        raise ValueError("hq_aule_pack_requires_evidence_refs")
    bundle: list[dict[str, str]] = []
    ref_ids: list[str] = []
    for idx, item in enumerate(raw_refs):
        if isinstance(item, str) and _ID_RE.fullmatch(item.strip()):
            ref_id = item.strip()
            ref_ids.append(ref_id)
            bundle.append({"path": f"memory/{ref_id}.txt", "revision": memory_revision, "content": f"evidence_ref={ref_id}\n"})
            continue
        if not isinstance(item, dict):
            raise ValueError("invalid_hq_aule_evidence_ref")
        validated = _validate_one_evidence(item)
        ref_id = str(item.get("ref_id") or validated["path"]).strip()
        if not ref_id:
            raise ValueError(f"invalid_hq_aule_evidence_ref_id:{idx}")
        ref_ids.append(ref_id)
        bundle.append({"path": validated["path"], "revision": validated.get("revision") or memory_revision, "content": validated["content"]})
    return bundle, ref_ids


def _parse_pack_thresholds(skill: dict[str, Any]) -> tuple[float, float]:
    hb_cur = _valid_finite_nonneg(skill.get("heartbeat_current_s", 60))
    stall_raw = skill.get("stall_after_s_default", 300)
    if hb_cur is None or isinstance(stall_raw, bool) or not isinstance(stall_raw, (int, float)) or not math.isfinite(float(stall_raw)) or float(stall_raw) <= 0.0:
        raise ValueError("invalid_hq_ops_pack_thresholds")
    return hb_cur, float(stall_raw)


def _parse_v1_hq_ops_pack(raw: dict[str, Any]) -> dict[str, Any]:
    skill = raw.get("skill")
    snaps = raw.get("memory_snapshot")
    if not (isinstance(skill, dict) and isinstance(snaps, list) and len(snaps) == 1 and isinstance(snaps[0], dict)):
        raise ValueError("invalid_hq_ops_pack_v1_structure")
    role_id = str(raw.get("role_id") or "").strip()
    display_name = str(raw.get("display_name") or HQ_OPS_DISPLAY_NAME).strip()
    legacy_ids = [str(x).strip() for x in (raw.get("legacy_role_ids") or []) if str(x).strip()]
    skill_ver = str(skill.get("skill_version") or "").strip()
    instructions = str(skill.get("instructions") or "").strip()
    hb_cur, stall_def = _parse_pack_thresholds(skill)
    mem = snaps[0]
    mem_id = str(mem.get("memory_id") or "").strip()
    mem_rev_raw = mem.get("revision")
    mem_rev = str(mem_rev_raw).strip() if mem_rev_raw is not None else ""
    content = mem.get("content")
    sched_owner = str(content.get("scheduler_owner") or "").strip() if isinstance(content, dict) else ""
    if role_id != HQ_OPS_ROLE_ID or skill_ver != HQ_AULE_SKILL_VERSION:
        raise ValueError("hq_ops_pack_role_or_skill_mismatch")
    if not (_ID_RE.fullmatch(mem_id) and _ID_RE.fullmatch(mem_rev) and sched_owner and instructions):
        raise ValueError("invalid_hq_ops_pack_metadata")
    bundle, ref_ids = _normalize_pack_evidence(mem.get("evidence_refs"), mem_rev)
    return {
        "role_id": role_id, "display_name": display_name, "legacy_role_ids": legacy_ids,
        "pack_format": HQ_OPS_PACK_FORMAT, "skill_version": skill_ver, "instructions": instructions,
        "heartbeat_current_s": hb_cur, "stall_after_s_default": stall_def,
        "memory_id": mem_id, "memory_revision": mem_rev, "scheduler_owner": sched_owner,
        "evidence_refs": ref_ids, "host_evidence": bundle,
    }


def _parse_legacy_hq_aule_pack(raw: dict[str, Any]) -> dict[str, Any]:
    missing = sorted(_PACK_REQUIRED_KEYS - set(raw))
    if missing:
        raise ValueError(f"missing_hq_aule_pack_fields:{','.join(missing)}")
    role_id = str(raw["role_id"]).strip()
    if role_id not in (HQ_OPS_ROLE_ID, HQ_AULE_ROLE_ID) or str(raw["skill_version"]).strip() != HQ_AULE_SKILL_VERSION:
        raise ValueError("hq_aule_pack_role_or_skill_mismatch")
    mem_id, mem_rev = str(raw["memory_id"]).strip(), str(raw["memory_revision"]).strip()
    sched_owner, instructions = str(raw["scheduler_owner"]).strip(), str(raw["instructions"]).strip()
    if not (_ID_RE.fullmatch(mem_id) and _ID_RE.fullmatch(mem_rev) and sched_owner and instructions):
        raise ValueError("invalid_hq_aule_pack_metadata")
    bundle, ref_ids = _normalize_pack_evidence(raw["evidence_refs"], mem_rev)
    return {
        "role_id": role_id, "display_name": HQ_OPS_DISPLAY_NAME, "legacy_role_ids": [HQ_AULE_ROLE_ID],
        "pack_format": "legacy_flat", "skill_version": HQ_AULE_SKILL_VERSION, "instructions": instructions,
        "heartbeat_current_s": 60.0, "stall_after_s_default": 300.0,
        "memory_id": mem_id, "memory_revision": mem_rev, "scheduler_owner": sched_owner,
        "evidence_refs": ref_ids, "host_evidence": bundle,
    }


def load_hq_ops_pack(pack_path: Path | str) -> dict[str, Any]:
    """Load and validate an approved versioned HQ Operations (hq_ops.pack.v1 or legacy hq_aule) pack + memory snapshot."""
    raw = json.loads(Path(pack_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("invalid_hq_ops_pack_json")
    pack_sha256 = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    parsed = _parse_v1_hq_ops_pack(raw) if raw.get("format") == HQ_OPS_PACK_FORMAT else _parse_legacy_hq_aule_pack(raw)
    mem_blob = {
        "role_id": parsed["role_id"], "memory_id": parsed["memory_id"], "memory_revision": parsed["memory_revision"],
        "scheduler_owner": parsed["scheduler_owner"], "evidence_refs": parsed["evidence_refs"], "pack_sha256": pack_sha256,
    }
    mem_digest = hashlib.sha256(json.dumps(mem_blob, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    pinned_instructions = (
        f"{parsed['instructions']}\n"
        f"APPROVED_MEMORY_SNAPSHOT: memory_id={parsed['memory_id']} memory_revision={parsed['memory_revision']} "
        f"scheduler_owner={parsed['scheduler_owner']} evidence_refs={','.join(parsed['evidence_refs'])}.\n"
        "ADVISORY ONLY: recommend only; take no action. Reply ONLY with JSON containing: "
        '{"state":"stalled|unknown|progressing","next_owner":"...","skill_version":"ops_triage.v1",'
        '"memory_id":"...","memory_revision":"...","evidence_refs":[...],"no_autonomous_actions":true,"reason":"..."}.'
    )
    spec = SpecialistRoleSpec(
        role_id=parsed["role_id"],
        skill_version=parsed["skill_version"],
        allowed_aliases=("local_only",),
        execution_mode="tool_free",
        allowed_tools=(),
        max_timeout_s=180.0,
        skill_instructions=pinned_instructions,
        policy_rules=(("bash", "deny"), ("write_file", "deny"), ("edit_file", "deny")),
        alias_selectors=(("local_only", tuple(sorted(HQ_AULE_LOCAL_SELECTOR.items()))),),
    )
    return {**parsed, "pack_sha256": pack_sha256, "memory_digest": mem_digest, "spec": spec}


load_hq_aule_pack = load_hq_ops_pack


def _valid_finite_nonneg(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    return fval if (math.isfinite(fval) and fval >= 0.0) else None


def _validate_stall_after(raw: dict[str, Any], *, default: float = 300.0) -> float:
    val = raw.get("stall_after_s", default)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
        raise ValueError("invalid_triage_field:stall_after_s")
    return float(val)


def validate_ops_triage_input(raw: dict[str, Any], *, stall_after_default: float = 300.0) -> dict[str, Any]:
    """Validate bounded synthetic ops_triage.v1 input; invalid heartbeat/progress yields unknown, invalid/null stall_after_s refuses."""
    if not isinstance(raw, dict):
        raise ValueError("invalid_triage_input")
    if extra := sorted(set(raw) - _TRIAGE_KEYS):
        raise ValueError(f"unexpected_triage_fields:{','.join(extra)}")
    job_id, owner = str(raw.get("job_id") or "").strip(), str(raw.get("owner") or "").strip()
    if not _ID_RE.fullmatch(job_id) or not owner or len(owner) > 64:
        raise ValueError("invalid_triage_job_or_owner")
    stall_val = _validate_stall_after(raw, default=stall_after_default)
    return {
        "job_id": job_id,
        "owner": owner,
        "heartbeat_age_s": _valid_finite_nonneg(raw.get("heartbeat_age_s")),
        "progress_age_s": _valid_finite_nonneg(raw.get("progress_age_s")),
        "stall_after_s": stall_val,
    }


def evaluate_ops_triage_rules(
    triage_input: dict[str, Any],
    *,
    scheduler_owner: str,
    heartbeat_current_s: float = 60.0,
) -> dict[str, Any]:
    """Deterministic authoritative ops_triage.v1 verdict (progressing -> job owner; stalled/unknown -> scheduler_owner)."""
    stall = _validate_stall_after(triage_input, default=300.0)
    hb = _valid_finite_nonneg(triage_input.get("heartbeat_age_s"))
    prog = _valid_finite_nonneg(triage_input.get("progress_age_s"))
    if hb is None or hb > heartbeat_current_s or prog is None:
        state, next_owner = "unknown", scheduler_owner
    elif prog > stall:
        state, next_owner = "stalled", scheduler_owner
    else:
        state, next_owner = "progressing", str(triage_input["owner"])
    return {
        "state": state, "status": state,
        "next_owner": next_owner, "next_action_owner": next_owner,
        "no_autonomous_actions": True,
    }


def invoke_hq_ops_triage(
    *,
    caller: str | None = None,
    request_id: str,
    triage_input: dict[str, Any],
    pack_path: Path | str,
    wait: bool = True,
    include_explanation: bool = False,
) -> dict[str, Any]:
    """Invoke opt-in host-pinned HQ Operations (hq_ops / ops_triage.v1); rules-only by default (zero broker calls), opt-in explanation."""
    if not isinstance(include_explanation, bool):
        raise ValueError("invalid_triage_field:include_explanation")
    pack = load_hq_ops_pack(pack_path)
    clean_input = validate_ops_triage_input(triage_input, stall_after_default=float(pack["stall_after_s_default"]))
    verdict = {
        **evaluate_ops_triage_rules(clean_input, scheduler_owner=pack["scheduler_owner"], heartbeat_current_s=float(pack["heartbeat_current_s"])),
        "skill_version": pack["skill_version"],
        "memory_id": pack["memory_id"],
        "memory_revision": pack["memory_revision"],
        "evidence_refs": list(pack["evidence_refs"]),
    }
    task = _triage_task(clean_input)
    memory_meta = {
        "default_stall_after": "stall_after_s" not in triage_input,
        "display_name": pack["display_name"],
        "legacy_role_ids": list(pack["legacy_role_ids"]),
        "pack_format": pack["pack_format"],
        "pack_sha256": pack["pack_sha256"],
        "memory_id": pack["memory_id"],
        "memory_revision": pack["memory_revision"],
        "scheduler_owner": pack["scheduler_owner"],
        "memory_digest": pack["memory_digest"],
        "evidence_refs": list(pack["evidence_refs"]),
        "triage_input": clean_input,
        "deterministic_triage": verdict,
        "include_explanation": include_explanation,
        "no_autonomous_actions": True,
    }
    return invoke_specialist_role(
        caller=caller,
        role_id=pack["role_id"],
        request_id=request_id,
        task=task,
        host_evidence=pack["host_evidence"],
        requested_alias="local_only",
        roles={pack["role_id"]: pack["spec"]},
        wait=wait,
        memory_meta=memory_meta,
    )


invoke_hq_aule_triage = invoke_hq_ops_triage
