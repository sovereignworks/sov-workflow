"""Shared bounded LLM retry-with-hint helper and raw_decode JSON extractor.

Design rules (Mark / HQ a403b38f):
- ONE shared helper for all callers instead of ad-hoc retry loops.
- Malformed JSON or schema violations are retried with the validator's exact error message;
  if still invalid after configured tries, status is ``no_answer`` (never coerced into a
  review/council verdict like CHANGES_REQUESTED, VETO, or BREAK).
- Transient errors (HTTP 429/502/503/504, network/timeout, poll_error) do plain retry with pause.
- Fatal errors (provider refusal, quota/budget exhausted, auth/login/401/403) are NEVER retried.
- ``in_doubt`` calls MUST look up by idempotency_key/call_id first; never blindly re-sent.
- Every retry cap is configurable via environment variable with name, unit, range, and reason,
  logs when hit, and returns full attempt metadata to the caller.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

LOG = logging.getLogger("sov_workflow.llm_retry")

_FATAL_MARKERS = (
    "refused by provider",
    "content policy",
    "cybersecurity risk",
    "safety policy",
    "flagged for possible",
    "budget_exceeded",
    "budget limit",
    "quota_exhausted",
    "quota_exceeded",
    "quota exceeded",
    "exceeded your current quota",
    "insufficient_quota",
    "usage limit",
    "spending limit",
    "spend limit",
    "credit balance",
    "out of credits",
    "billing",
    "auth_failed",
    "oauth",
    "token revoked",
    "unauthorized",
    "forbidden",
    "login required",
)
_TRANSIENT_MARKERS = (
    "temporarily unavailable",
    "unavailable",
    "rate_limit",
    "rate limit",
    "too many requests",
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "broken pipe",
    "poll_error",
    "network_error",
    "name resolution",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)
_TRANSIENT_HTTP = frozenset({429, 502, 503, 504})
_FATAL_HTTP = frozenset({401, 403})
_SEP_RE = re.compile(r"[_-]+")
_HTTP_ERROR_CLASSIFY_MAX_BYTES = 4096


def _normalize_error_text(text: str) -> str:
    return _SEP_RE.sub(" ", (text or "").strip().lower())


_NORMALIZED_FATAL_MARKERS = tuple(_normalize_error_text(m) for m in _FATAL_MARKERS)


def _safe_http_error_detail(exc: urllib.error.HTTPError, max_bytes: int = _HTTP_ERROR_CLASSIFY_MAX_BYTES) -> str:
    """Read bounded reason/body strictly for error classification; never expose raw bodies in logs or hints."""
    reason = str(getattr(exc, "reason", "") or "").strip()
    body = ""
    try:
        raw = exc.read(max_bytes)
        if isinstance(raw, (bytes, bytearray)):
            body = raw.decode("utf-8", errors="replace")
        elif isinstance(raw, str):
            body = raw[:max_bytes]
    except Exception:  # noqa: BLE001
        body = ""
    return f"{reason} {body}"[:max_bytes].strip()


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        LOG.warning("llm_retry invalid int env %s=%r; using default %d", name, raw, default)
        return default


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(lo, min(hi, float(raw)))
    except ValueError:
        LOG.warning("llm_retry invalid float env %s=%r; using default %.2f", name, raw, default)
        return default


@dataclass(frozen=True)
class RetryPolicy:
    """Configurable retry limits (all env-overridable with explicit units, ranges, and reasons)."""

    max_format_retries: int = 2  # SOV_LLM_MAX_FORMAT_RETRIES [0..5 attempts]: repair malformed JSON/schema
    max_transient_retries: int = 2  # SOV_LLM_MAX_TRANSIENT_RETRIES [0..5 attempts]: survive 429/503/network blips
    backoff_base_s: float = 2.0  # SOV_LLM_RETRY_BACKOFF_S [0..30 seconds]: bounded pause before transient retry
    reason: str = "bounded recovery for transient infra and malformed LLM output without masking refusals"

    @classmethod
    def from_env(cls, *, reason: str | None = None) -> RetryPolicy:
        return cls(
            max_format_retries=_env_int("SOV_LLM_MAX_FORMAT_RETRIES", 2, 0, 5),
            max_transient_retries=_env_int("SOV_LLM_MAX_TRANSIENT_RETRIES", 2, 0, 5),
            backoff_base_s=_env_float("SOV_LLM_RETRY_BACKOFF_S", 2.0, 0.0, 30.0),
            reason=reason or cls.reason,
        )


@dataclass
class LlmCallResult:
    ok: bool
    status: str  # "ok" | "no_answer" | "fatal_error" | "transient_exhausted" | "in_doubt_unresolved"
    data: dict[str, Any] | None = None
    raw_answer: str = ""
    call_id: str = ""
    error: str = ""
    attempts: list[dict[str, Any]] = field(default_factory=list)


def extract_json_objects(text: str) -> list[dict[str, Any]]:
    """Extract all top-level JSON objects from text using JSONDecoder.raw_decode (never greedy find/rfind)."""
    if not isinstance(text, str) or not text:
        return []
    dec = json.JSONDecoder()
    objs: list[dict[str, Any]] = []
    idx = 0
    n = len(text)
    while idx < n:
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = dec.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            objs.append(obj)
        idx = max(end, pos + 1)
    return objs


def classify_llm_error(
    *,
    state: str = "",
    error_text: str = "",
    http_status: int | None = None,
) -> str:
    """Classify an LLM/broker failure into fatal_no_retry, in_doubt, transient, or unknown_fatal."""
    st = (state or "").strip().lower()
    err = (error_text or "").strip().lower()
    combined = f"{st} {err}"
    norm_combined = _normalize_error_text(combined)
    if st == "in_doubt" or "in_doubt" in err:
        return "in_doubt"
    if (
        http_status in _FATAL_HTTP
        or any(m in combined for m in _FATAL_MARKERS)
        or any(m in norm_combined for m in _NORMALIZED_FATAL_MARKERS)
    ):
        return "fatal_no_retry"
    if http_status in _TRANSIENT_HTTP or st in ("poll_error", "network_error") or any(m in combined for m in _TRANSIENT_MARKERS):
        return "transient"
    return "unknown_fatal"


def _select_valid_object(
    answer: str,
    validator: Callable[[dict[str, Any]], list[str]] | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    objs = extract_json_objects(answer)
    if not objs:
        return None, ["no valid JSON object found in response"]
    if validator is None:
        return objs[-1], []
    last_errors: list[str] = []
    for obj in reversed(objs):
        errs = [str(e).strip() for e in (validator(obj) or []) if str(e).strip()]
        if not errs:
            return obj, []
        last_errors = errs
    return None, last_errors or ["response JSON failed schema validation"]


def _build_hint_prompt(base_prompt: str, errors: list[str]) -> str:
    bullets = "\n".join(f"- {e}" for e in errors)
    return (
        f"{base_prompt}\n\n"
        "IMPORTANT: Your previous response could not be accepted because of these exact validation errors:\n"
        f"{bullets}\n"
        "Respond again with ONLY a single valid JSON object fixing every error above."
    )


def _resolve_in_doubt(
    lookup_fn: Callable[[str, str], dict[str, Any] | None] | None,
    idem_key: str,
    call_id: str,
) -> tuple[str, dict[str, Any] | None]:
    if lookup_fn is None:
        return "unresolved", None
    try:
        found = lookup_fn(idem_key, call_id)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("llm_retry lookup_in_doubt raised %s: %s", type(exc).__name__, exc)
        return "lookup_error", None
    if found is None:
        return "not_found", None
    if not isinstance(found, dict):
        return "lookup_error", None
    st = str(found.get("state") or "").strip().lower()
    if st == "done":
        return "done", found
    if st == "running":
        return "running", found
    return "terminal", found


def call_llm_with_retry(
    base_prompt: str,
    *,
    invoke: Callable[[str, str], dict[str, Any]],
    validator: Callable[[dict[str, Any]], list[str]] | None = None,
    lookup_in_doubt: Callable[[str, str], dict[str, Any] | None] | None = None,
    idempotency_prefix: str | None = None,
    policy: RetryPolicy | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> LlmCallResult:
    """Invoke an LLM with bounded retry-with-hint for bad format and backoff for transient infra faults."""
    pol = policy or RetryPolicy.from_env()
    max_fmt = max(0, int(pol.max_format_retries))
    max_tr = max(0, int(pol.max_transient_retries))
    backoff = max(0.0, float(pol.backoff_base_s))
    prefix = (idempotency_prefix or "").strip() or f"llm-{uuid.uuid4().hex[:16]}"
    attempts: list[dict[str, Any]] = []
    format_tries = 0
    transient_tries = 0
    prompt = base_prompt
    idem_key = f"{prefix}:f0"

    while True:
        classify_detail = ""
        try:
            resp = invoke(prompt, idem_key)
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", None)
            status_code = code if type(code) is int else None
            classify_detail = _safe_http_error_detail(exc)
            resp = {
                "state": "error",
                "http_status": status_code,
                "error": f"http_{status_code}" if status_code is not None else "http_error",
            }
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            resp = {"state": "network_error", "error": f"{type(exc).__name__}: {exc}"}
        except Exception as exc:  # noqa: BLE001
            resp = {"state": "error", "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(resp, dict):
            resp = {"state": "error", "error": "non_dict_response"}

        state = str(resp.get("state") or "").strip().lower()
        call_id = str(resp.get("id") or resp.get("call_id") or "")
        err_text = str(resp.get("error") or "")
        http_status = resp.get("http_status") if type(resp.get("http_status")) is int else None
        answer = str(resp.get("answer") or "")
        err_kind = classify_llm_error(
            state=state,
            error_text=f"{err_text} {classify_detail}" if classify_detail else err_text,
            http_status=http_status,
        )

        if state == "in_doubt" or err_kind == "in_doubt":
            outcome, resolved = _resolve_in_doubt(lookup_in_doubt, idem_key, call_id)
            attempts.append({"kind": "in_doubt_lookup", "idem_key": idem_key, "call_id": call_id, "outcome": outcome})
            if outcome == "done" and resolved is not None:
                resp = resolved
                state = "done"
                call_id = str(resp.get("id") or call_id)
                answer = str(resp.get("answer") or "")
            elif outcome == "not_found" and transient_tries < max_tr:
                transient_tries += 1
                pause = backoff * transient_tries
                LOG.warning("llm_retry in_doubt not_found retry=%d/%d pause=%.2fs reason=%s", transient_tries, max_tr, pause, pol.reason)
                sleep_fn(pause)
                continue
            else:
                LOG.warning("llm_retry in_doubt_unresolved outcome=%s idem_key=%s call_id=%s", outcome, idem_key, call_id)
                return LlmCallResult(ok=False, status="in_doubt_unresolved", call_id=call_id, error=f"in_doubt:{outcome}", attempts=attempts)

        if state != "done":
            attempts.append({"kind": err_kind, "idem_key": idem_key, "call_id": call_id, "state": state, "http_status": http_status, "error": err_text})
            if err_kind == "transient" and transient_tries < max_tr:
                transient_tries += 1
                pause = backoff * transient_tries
                LOG.warning("llm_retry transient retry=%d/%d pause=%.2fs err=%s reason=%s", transient_tries, max_tr, pause, err_text, pol.reason)
                sleep_fn(pause)
                continue
            status = "transient_exhausted" if err_kind == "transient" else "fatal_error"
            LOG.warning("llm_retry stop status=%s kind=%s tries=%d/%d err=%s", status, err_kind, transient_tries, max_tr, err_text)
            return LlmCallResult(ok=False, status=status, call_id=call_id, error=err_text or state or status, attempts=attempts)

        obj, val_errors = _select_valid_object(answer, validator)
        if obj is not None:
            attempts.append({"kind": "ok", "idem_key": idem_key, "call_id": call_id})
            return LlmCallResult(ok=True, status="ok", data=obj, raw_answer=answer, call_id=call_id, attempts=attempts)

        attempts.append({"kind": "format_error", "idem_key": idem_key, "call_id": call_id, "errors": val_errors})
        if format_tries < max_fmt:
            format_tries += 1
            LOG.warning("llm_retry format_hint retry=%d/%d errors=%s reason=%s", format_tries, max_fmt, val_errors, pol.reason)
            prompt = _build_hint_prompt(base_prompt, val_errors)
            idem_key = f"{prefix}:f{format_tries}"
            continue

        LOG.warning("llm_retry exhausted_format_retries=%d/%d status=no_answer errors=%s", format_tries, max_fmt, val_errors)
        return LlmCallResult(
            ok=False,
            status="no_answer",
            data=None,
            raw_answer=answer,
            call_id=call_id,
            error="; ".join(val_errors),
            attempts=attempts,
        )


def _broker_http_json(method: str, url: str, token: str, payload: dict[str, Any] | None = None, timeout_s: float = 75.0) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return status, body if isinstance(body, dict) else {"raw": body}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"error": raw}
        if not isinstance(parsed, dict):
            parsed = {"error": str(parsed)}
        parsed["http_status"] = exc.code
        return exc.code, parsed


def call_broker_json(
    *,
    base_url: str,
    token: str,
    base_prompt: str,
    request_template: dict[str, Any],
    validator: Callable[[dict[str, Any]], list[str]] | None = None,
    idempotency_prefix: str | None = None,
    policy: RetryPolicy | None = None,
    poll_s: float = 2.0,
    max_wait_s: float = 300.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> LlmCallResult:
    """Call sov-agent /v1/calls with idempotency_key polling and shared retry-with-hint."""
    root = base_url.rstrip("/")
    last_prompt = [base_prompt]

    def _poll_call(call_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_s
        while True:
            code, doc = _broker_http_json("GET", f"{root}/v1/calls/{urllib.parse.quote(call_id, safe='')}", token, timeout_s=15.0)
            if code >= 400:
                return {"id": call_id, "state": "poll_error", "http_status": code, "error": str(doc.get("error") or f"http_{code}")}
            if doc.get("state") != "running":
                return doc
            if time.monotonic() >= deadline:
                return {"id": call_id, "state": "in_doubt", "error": f"poll_timeout:{call_id}"}
            sleep_fn(poll_s)

    def _invoke(prompt: str, idem_key: str) -> dict[str, Any]:
        last_prompt[0] = prompt
        payload = {**request_template, "prompt": prompt, "idempotency_key": idem_key}
        code, doc = _broker_http_json("POST", f"{root}/v1/calls", token, payload, timeout_s=75.0)
        if code >= 400:
            return {"state": "error", "http_status": code, "error": str(doc.get("error") or f"http_{code}")}
        if doc.get("state") == "running" and doc.get("id"):
            return _poll_call(str(doc["id"]))
        return doc

    def _lookup(idem_key: str, call_id: str) -> dict[str, Any] | None:
        if call_id:
            code, doc = _broker_http_json("GET", f"{root}/v1/calls/{urllib.parse.quote(call_id, safe='')}", token, timeout_s=15.0)
            if code == 404:
                return None
            if code >= 400:
                return {"id": call_id, "state": "lookup_error", "http_status": code, "error": str(doc.get("error") or f"http_{code}")}
            return doc
        payload = {**request_template, "prompt": last_prompt[0], "idempotency_key": idem_key}
        code, doc = _broker_http_json("POST", f"{root}/v1/calls", token, payload, timeout_s=30.0)
        if code == 404:
            return None
        if code >= 400:
            return {"state": "lookup_error", "http_status": code, "error": str(doc.get("error") or f"http_{code}")}
        return doc

    return call_llm_with_retry(
        base_prompt,
        invoke=_invoke,
        validator=validator,
        lookup_in_doubt=_lookup,
        idempotency_prefix=idempotency_prefix,
        policy=policy,
        sleep_fn=sleep_fn,
    )
