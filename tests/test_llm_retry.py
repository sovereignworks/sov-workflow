"""Real-HTTP and unit tests for the shared bounded LLM retry-with-hint helper."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from sov_workflow.llm_retry import (
    RetryPolicy,
    call_broker_json,
    call_llm_with_retry,
    classify_llm_error,
    extract_json_objects,
)


def _schema_check(obj: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if obj.get("verdict") not in ("APPROVE", "CHANGES_REQUESTED"):
        errs.append("verdict must be APPROVE or CHANGES_REQUESTED")
    if not isinstance(obj.get("summary"), str) or not obj["summary"].strip():
        errs.append("missing non-empty summary")
    return errs


class TestLlmRetry(unittest.TestCase):
    def test_extract_json_objects_uses_raw_decode_not_greedy_braces(self) -> None:
        raw = 'Preamble {not json} then {"note":"example"} trailing {"verdict":"APPROVE","summary":"ok"} and {broken'
        objs = extract_json_objects(raw)
        self.assertEqual(objs, [{"note": "example"}, {"verdict": "APPROVE", "summary": "ok"}])

    def test_error_classification_never_retries_refusal_quota_or_auth(self) -> None:
        self.assertEqual(classify_llm_error(state="failed", error_text="refused by provider (cybersecurity risk)"), "fatal_no_retry")
        self.assertEqual(classify_llm_error(state="failed", error_text="quota_exhausted"), "fatal_no_retry")
        self.assertEqual(classify_llm_error(state="error", error_text="quota exceeded", http_status=429), "fatal_no_retry")
        self.assertEqual(classify_llm_error(state="error", error_text="You exceeded your current quota", http_status=429), "fatal_no_retry")
        self.assertEqual(classify_llm_error(state="failed", error_text="OAuth token revoked", http_status=401), "fatal_no_retry")
        self.assertEqual(classify_llm_error(state="error", error_text="unavailable", http_status=503), "transient")
        self.assertEqual(classify_llm_error(state="network_error", error_text="URLError"), "transient")
        self.assertEqual(classify_llm_error(state="in_doubt", error_text="lost socket"), "in_doubt")

    def test_default_idempotency_keys_unique_per_call_and_dns_urlerror_retried(self) -> None:
        import socket
        import urllib.error

        keys_a: list[str] = []
        keys_b: list[str] = []
        dns_tries = 0

        def _inv_a(_p: str, k: str) -> dict[str, Any]:
            nonlocal dns_tries
            keys_a.append(k)
            dns_tries += 1
            if dns_tries == 1:
                raise urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
            return {"id": "a1", "state": "done", "answer": '{"verdict":"APPROVE","summary":"ok"}'}

        def _inv_b(_p: str, k: str) -> dict[str, Any]:
            keys_b.append(k)
            return {"id": "b1", "state": "done", "answer": '{"verdict":"APPROVE","summary":"ok"}'}

        pol = RetryPolicy(max_format_retries=1, max_transient_retries=2, backoff_base_s=0.0)
        ra = call_llm_with_retry("story A", invoke=_inv_a, validator=_schema_check, policy=pol, sleep_fn=lambda _s: None)
        rb = call_llm_with_retry("story B", invoke=_inv_b, validator=_schema_check, policy=pol, sleep_fn=lambda _s: None)
        self.assertTrue(ra.ok and rb.ok)
        self.assertEqual(len(keys_a), 2)
        self.assertEqual(keys_a[0], keys_a[1])  # transient retry reuses same key
        self.assertNotEqual(keys_a[0], keys_b[0])  # independent calls get distinct keys

    def test_real_http_transient_retry_then_format_hint_then_valid(self) -> None:
        """Exercise real HTTPServer over loopback: 503 -> 429 -> bad JSON -> schema hint -> valid JSON."""
        seen_requests: list[dict[str, Any]] = []
        plan = [
            (503, {"ok": False, "error": "unavailable"}),
            (429, {"ok": False, "error": "rate_limit"}),
            (200, {"id": "c1", "state": "done", "answer": "Sorry, here is plain text without json"}),
            (200, {"id": "c2", "state": "done", "answer": '{"verdict":"APPROVE"}'}),
            (200, {"id": "c3", "state": "done", "answer": 'Sure {ignore}: {"verdict":"APPROVE","summary":"fixed"}'}),
        ]

        class _FakeBroker(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8"))
                seen_requests.append(body)
                code, resp = plan[min(len(seen_requests) - 1, len(plan) - 1)]
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_a: object) -> None:
                return None

        srv = HTTPServer(("127.0.0.1", 0), _FakeBroker)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        slept: list[float] = []
        try:
            res = call_broker_json(
                base_url=f"http://127.0.0.1:{srv.server_address[1]}",
                token="tok",
                base_prompt="Review PR",
                request_template={"input_tiers": ["external_ok"], "select": {"family": "google"}},
                validator=_schema_check,
                idempotency_prefix="pr1",
                policy=RetryPolicy(max_format_retries=2, max_transient_retries=2, backoff_base_s=0.5),
                sleep_fn=slept.append,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.data, {"verdict": "APPROVE", "summary": "fixed"})
            self.assertEqual(res.call_id, "c3")
            self.assertEqual(slept, [0.5, 1.0])
            # Transient retries reuse the EXACT same idempotency_key; format retries bump :f1, :f2
            self.assertEqual([r["idempotency_key"] for r in seen_requests], ["pr1:f0", "pr1:f0", "pr1:f0", "pr1:f1", "pr1:f2"])
            # Validator's exact message was fed back into the retry prompt!
            self.assertIn("no valid JSON object found", seen_requests[3]["prompt"])
            self.assertIn("missing non-empty summary", seen_requests[4]["prompt"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_broken_json_exhausted_returns_no_answer_not_verdict(self) -> None:
        calls = 0

        def _invoke(_prompt: str, _idem: str) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"id": f"bad{calls}", "state": "done", "answer": "still broken {"}

        res = call_llm_with_retry(
            "Judge PR",
            invoke=_invoke,
            validator=_schema_check,
            policy=RetryPolicy(max_format_retries=1, max_transient_retries=0, backoff_base_s=0.0),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "no_answer")
        self.assertIsNone(res.data)
        self.assertEqual(calls, 2)

    def test_refusal_never_retried_and_in_doubt_looks_up_before_resending(self) -> None:
        refusal_calls = 0

        def _refuse(_p: str, _k: str) -> dict[str, Any]:
            nonlocal refusal_calls
            refusal_calls += 1
            return {"id": "ref1", "state": "failed", "error": "refused by provider (content policy)"}

        r_ref = call_llm_with_retry("p", invoke=_refuse, policy=RetryPolicy(max_format_retries=2, max_transient_retries=2, backoff_base_s=0.0), sleep_fn=lambda _s: None)
        self.assertFalse(r_ref.ok)
        self.assertEqual(r_ref.status, "fatal_error")
        self.assertEqual(refusal_calls, 1)

        # in_doubt looks up existing done call via lookup_in_doubt and NEVER sends a second invoke!
        invokes = 0
        lookups: list[tuple[str, str]] = []

        def _doubt(_p: str, _k: str) -> dict[str, Any]:
            nonlocal invokes
            invokes += 1
            return {"id": "c-doubt", "state": "in_doubt", "error": "socket dropped"}

        def _lookup(idem: str, cid: str) -> dict[str, Any]:
            lookups.append((idem, cid))
            return {"id": cid, "state": "done", "answer": '{"verdict":"APPROVE","summary":"recovered"}'}

        r_ok = call_llm_with_retry(
            "p",
            invoke=_doubt,
            validator=_schema_check,
            lookup_in_doubt=_lookup,
            idempotency_prefix="id1",
            policy=RetryPolicy(max_format_retries=1, max_transient_retries=1, backoff_base_s=0.0),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(r_ok.ok)
        self.assertEqual(invokes, 1)
        self.assertEqual(lookups, [("id1:f0", "c-doubt")])
        self.assertEqual(r_ok.data, {"verdict": "APPROVE", "summary": "recovered"})

        # Flaky lookup exception MUST NOT double-send or crash
        r_flaky = call_llm_with_retry(
            "p",
            invoke=_doubt,
            lookup_in_doubt=lambda _k, _c: (_ for _ in ()).throw(ConnectionError("broker down")),
            policy=RetryPolicy(max_format_retries=1, max_transient_retries=2, backoff_base_s=0.0),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(r_flaky.ok)
        self.assertEqual(r_flaky.status, "in_doubt_unresolved")
        self.assertEqual(r_flaky.error, "in_doubt:lookup_error")
        self.assertEqual(invokes, 2)

    def test_retry_policy_from_env_clamps_and_overrides(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(
            os.environ,
            {
                "SOV_LLM_MAX_FORMAT_RETRIES": "4",
                "SOV_LLM_MAX_TRANSIENT_RETRIES": "99",
                "SOV_LLM_RETRY_BACKOFF_S": "0.25",
            },
            clear=False,
        ):
            pol = RetryPolicy.from_env()
            self.assertEqual(pol.max_format_retries, 4)
            self.assertEqual(pol.max_transient_retries, 5)
            self.assertAlmostEqual(pol.backoff_base_s, 0.25)

    def test_http_error_stops_on_401_and_quota_429_without_leaking_body(self) -> None:
        import io
        import urllib.error
        from email.message import Message

        pol = RetryPolicy(max_format_retries=1, max_transient_retries=2, backoff_base_s=0.0)

        # 1. HTTPError 401 with body -> fatal_error in 1 attempt, raw body NOT in error/attempts/logs
        attempts_401 = 0

        def _err_401(_p: str, _k: str) -> dict[str, Any]:
            nonlocal attempts_401
            attempts_401 += 1
            raise urllib.error.HTTPError("http://127.0.0.1/v1/calls", 401, "Invalid credentials", Message(), io.BytesIO(b"secret-401-body"))

        with self.assertLogs("sov_workflow.llm_retry", level="WARNING") as cm_401:
            r401 = call_llm_with_retry("p", invoke=_err_401, policy=pol, sleep_fn=lambda _s: None)
        self.assertFalse(r401.ok)
        self.assertEqual(r401.status, "fatal_error")
        self.assertEqual(attempts_401, 1)
        self.assertNotIn("secret-401-body", r401.error)
        self.assertNotIn("secret-401-body", json.dumps(r401.attempts))
        self.assertNotIn("secret-401-body", "\n".join(cm_401.output))

        # 2. HTTPError 401 with unreadable body (fp=None) -> still fatal_error in 1 attempt
        attempts_401_nofp = 0

        def _err_401_nofp(_p: str, _k: str) -> dict[str, Any]:
            nonlocal attempts_401_nofp
            attempts_401_nofp += 1
            raise urllib.error.HTTPError("http://127.0.0.1/v1/calls", 401, "Unauthorized", Message(), None)

        r401_nofp = call_llm_with_retry("p", invoke=_err_401_nofp, policy=pol, sleep_fn=lambda _s: None)
        self.assertEqual(r401_nofp.status, "fatal_error")
        self.assertEqual(attempts_401_nofp, 1)

        # 3. HTTPError 429 with quota exceeded body -> fatal_error in 1 attempt, raw body kept out of logs/error
        attempts_q429 = 0

        def _err_q429(_p: str, _k: str) -> dict[str, Any]:
            nonlocal attempts_q429
            attempts_q429 += 1
            raise urllib.error.HTTPError(
                "http://127.0.0.1/v1/calls",
                429,
                "Too Many Requests",
                Message(),
                io.BytesIO(b'{"error":"quota exceeded","secret":"sk-do-not-log"}'),
            )

        with self.assertLogs("sov_workflow.llm_retry", level="WARNING") as cm_q429:
            rq = call_llm_with_retry("p", invoke=_err_q429, policy=pol, sleep_fn=lambda _s: None)
        self.assertEqual(rq.status, "fatal_error")
        self.assertEqual(attempts_q429, 1)
        self.assertNotIn("sk-do-not-log", rq.error)
        self.assertNotIn("sk-do-not-log", json.dumps(rq.attempts))
        self.assertNotIn("sk-do-not-log", "\n".join(cm_q429.output))

        # 4. Ordinary transient HTTPError 429 -> still retries within bounds
        attempts_t429 = 0

        def _err_t429(_p: str, _k: str) -> dict[str, Any]:
            nonlocal attempts_t429
            attempts_t429 += 1
            raise urllib.error.HTTPError(
                "http://127.0.0.1/v1/calls",
                429,
                "Too Many Requests",
                Message(),
                io.BytesIO(b'{"error":"rate limit"}'),
            )

        rt = call_llm_with_retry("p", invoke=_err_t429, policy=pol, sleep_fn=lambda _s: None)
        self.assertEqual(rt.status, "transient_exhausted")
        self.assertEqual(attempts_t429, 3)

    def test_fatal_markers_normalize_separators_with_429_precedence(self) -> None:
        for phrase in (
            "quota exhausted",
            "quota_exhausted",
            "quota-exhausted",
            "budget exceeded",
            "budget_exceeded",
            "budget-exceeded",
            "quota exceeded",
            "quota_exceeded",
            "quota-exceeded",
        ):
            self.assertEqual(
                classify_llm_error(http_status=429, error_text=phrase),
                "fatal_no_retry",
                msg=f"Expected fatal_no_retry for 429 + {phrase!r}",
            )
        self.assertEqual(classify_llm_error(http_status=429, error_text="rate limit"), "transient")


if __name__ == "__main__":
    unittest.main()
