"""Disposable PostgreSQL 17 loopback HTTP long-poll proof suite for JOB2."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg

from shared_jobs.event_queue import SharedEventQueue
from shared_jobs.event_queue_http import TokenPolicy, create_event_queue_server
from tests.test_shared_event_queue import _DisposablePG17

_REV_A = "a" * 40
_REV_B = "b" * 40
_SHA_A = hashlib.sha256(b"http-payload-a").hexdigest()
_SHA_B = hashlib.sha256(b"http-payload-b").hexdigest()
_RES_SHA = hashlib.sha256(b"http-result-artifact").hexdigest()

_SYN_SUBMIT_TOK = "syn-submit-prime-token-0001"
_SYN_GPU_CLAIM_TOK = "syn-claim-gpu-token-0002"
_SYN_OTHER_CLAIM_TOK = "syn-claim-cpu-token-0003"


def _http_json(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class EventQueueHTTPPG17ProofTests(unittest.TestCase):
    cluster: _DisposablePG17
    dsn: str | None = None
    _case_seq: int = 0

    @classmethod
    def setUpClass(cls) -> None:
        cls.cluster = _DisposablePG17()
        cls.dsn = cls.cluster.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cluster.stop()

    def _start_stack(
        self,
        *,
        max_wait_s: float = 10.0,
        lifecycle_hook: Any = None,
    ) -> tuple[SharedEventQueue, Any, int]:
        if not self.dsn:
            self.skipTest("PostgreSQL 17 binary and SOV_JOB2_PG17_DSN unavailable")
        type(self)._case_seq += 1
        queue = SharedEventQueue(dsn=self.dsn, schema=f"sov_jobs_http_{os.getpid()}_{type(self)._case_seq}")
        queue.ensure_schema()
        policies = {
            _SYN_SUBMIT_TOK: TokenPolicy(
                principal="prime-submitter",
                scopes=frozenset({"submit", "read"}),
                allowed_programs=frozenset({"filmstudio"}),
            ),
            _SYN_GPU_CLAIM_TOK: TokenPolicy(
                principal="hq-gpu-runner",
                scopes=frozenset({"claim"}),
                allowed_resource_classes=frozenset({"gpu:bombadil-4090"}),
            ),
            _SYN_OTHER_CLAIM_TOK: TokenPolicy(
                principal="cpu-worker",
                scopes=frozenset({"claim"}),
                allowed_resource_classes=frozenset({"cpu:general"}),
            ),
        }
        srv = create_event_queue_server(
            queue, policies, host="127.0.0.1", port=0, max_wait_s=max_wait_s, lifecycle_hook=lifecycle_hook,
        )
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return queue, srv, int(srv.server_address[1])

    def _submit_payload(
        self,
        work_id: str,
        *,
        program: str = "filmstudio",
        revision: str = _REV_A,
        resource_class: str = "gpu:bombadil-4090",
        payload_sha256: str = _SHA_A,
        max_attempts: int = 2,
    ) -> dict[str, Any]:
        return {
            "program": program, "work_id": work_id, "revision": revision,
            "resource_class": resource_class, "payload_ref": f"artifact://prime/{work_id}.json",
            "payload_sha256": payload_sha256, "max_attempts": max_attempts,
        }

    def test_loopback_guard_and_scoped_access_control(self) -> None:
        queue, srv, port = self._start_stack()
        try:
            with self.assertRaisesRegex(ValueError, "non_loopback_bind_forbidden"):
                create_event_queue_server(queue, {}, host="0.0.0.0", port=0)

            st_h, health = _http_json(port, "GET", "/health")
            self.assertEqual((st_h, health["ok"]), (200, True))

            # Missing or bad token -> 401
            st_no, _ = _http_json(port, "POST", "/v1/jobs", body=self._submit_payload("s-unauth"))
            st_bad, _ = _http_json(port, "POST", "/v1/jobs", token="wrong-token", body=self._submit_payload("s-bad"))
            self.assertEqual((st_no, st_bad), (401, 401))

            # Claim-only token cannot submit; submit-only token cannot claim
            st_csub, _ = _http_json(port, "POST", "/v1/jobs", token=_SYN_GPU_CLAIM_TOK, body=self._submit_payload("s-deny"))
            st_sclaim, _ = _http_json(port, "POST", "/v1/jobs/claim", token=_SYN_SUBMIT_TOK, body={"resource_class": "gpu:bombadil-4090", "wait_s": 0})
            self.assertEqual((st_csub, st_sclaim), (403, 403))

            # Disallowed program on submit and disallowed resource_class on claim -> 403
            st_prog, _ = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("s-prog", program="otherprog"))
            st_rc, _ = _http_json(port, "POST", "/v1/jobs/claim", token=_SYN_GPU_CLAIM_TOK, body={"resource_class": "cpu:general", "wait_s": 0})
            self.assertEqual((st_prog, st_rc), (403, 403))

            # Submit allowed job; wrong-class claimer cannot read or touch it
            st_ok, sub = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("s-ok"))
            self.assertEqual((st_ok, sub["created"]), (201, True))
            jid = sub["job"]["job_id"]
            st_other_get, _ = _http_json(port, "GET", f"/v1/jobs/{jid}", token=_SYN_OTHER_CLAIM_TOK)
            self.assertEqual(st_other_get, 403)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bounded_idle_poll_and_duplicate_submission(self) -> None:
        _queue, srv, port = self._start_stack(max_wait_s=2.0)
        try:
            # Exceeding max_wait_s rejected fail-closed with 400
            st_hi, err_hi = _http_json(port, "POST", "/v1/jobs/claim", token=_SYN_GPU_CLAIM_TOK, body={"resource_class": "gpu:bombadil-4090", "wait_s": 5.0})
            self.assertEqual((st_hi, err_hi["error"]), (400, "wait_s_exceeds_max"))

            # Bounded idle claim poll returns cleanly with claimed=False
            t0 = time.monotonic()
            st_idle, idle = _http_json(port, "POST", "/v1/jobs/claim", token=_SYN_GPU_CLAIM_TOK, body={"resource_class": "gpu:bombadil-4090", "wait_s": 0.2})
            self.assertEqual((st_idle, idle["claimed"], idle["lease"]), (200, False, None))
            self.assertLess(time.monotonic() - t0, 1.5)

            # Duplicate submission is idempotent (201 then 200); conflicting input -> 409
            st1, b1 = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("dup-1"))
            st2, b2 = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("dup-1"))
            st_cf, cf = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("dup-1", revision=_REV_B, payload_sha256=_SHA_B))
            self.assertEqual((st1, b1["created"], st2, b2["created"]), (201, True, 200, False))
            self.assertEqual(b1["job"]["job_id"], b2["job"]["job_id"])
            self.assertEqual((st_cf, cf["error"]), (409, "conflicting_job_input"))

            # Client wait timeout on /result is NOT a job failure
            jid = b1["job"]["job_id"]
            st_res_to, res_to = _http_json(port, "GET", f"/v1/jobs/{jid}/result?wait_s=0.15", token=_SYN_SUBMIT_TOK)
            st_res_hi, _ = _http_json(port, "GET", f"/v1/jobs/{jid}/result?wait_s=5.0", token=_SYN_SUBMIT_TOK)
            st_job, job_doc = _http_json(port, "GET", f"/v1/jobs/{jid}", token=_SYN_SUBMIT_TOK)
            self.assertEqual((st_res_to, res_to["completed"], st_res_hi), (200, False, 400))
            self.assertEqual((st_job, job_doc["job"]["status"]), (200, "queued"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_long_poll_reconnect_after_pg_backend_termination(self) -> None:
        events: list[str] = []
        pids: list[int] = []
        blocked = threading.Event()
        mode = {"stage": "claim"}

        def hook(event: str, data: dict[str, Any]) -> None:
            events.append(f"{mode['stage']}:{event}")
            if event == "listen_committed" and len(pids) < (1 if mode["stage"] == "claim" else 2):
                pids.append(int(data["pid"]))
            elif event == "recheck_durable" and not blocked.is_set():
                blocked.set()

        _queue, srv, port = self._start_stack(max_wait_s=10.0, lifecycle_hook=hook)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(
                    _http_json, port, "POST", "/v1/jobs/claim",
                    token=_SYN_GPU_CLAIM_TOK, body={"resource_class": "gpu:bombadil-4090", "lease_s": 30.0, "wait_s": 6.0},
                )
                self.assertTrue(blocked.wait(timeout=4.0))
                assert self.dsn is not None
                with psycopg.connect(self.dsn, autocommit=True) as admin:
                    admin.execute("SELECT pg_terminate_backend(%s)", (pids[0],))
                st_sub, sub = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("reconn-1"))
                self.assertEqual(st_sub, 201)
                st_cl, cl = fut.result(timeout=6.0)

            self.assertEqual((st_cl, cl["claimed"]), (200, True))
            jid = sub["job"]["job_id"]
            self.assertEqual(cl["lease"]["job_id"], jid)
            rec_i = events.index("claim:reconnect")
            self.assertEqual(events[rec_i + 1 : rec_i + 3], ["claim:listen_committed", "claim:recheck_durable"])

            # Same reconnect proof for GET /v1/jobs/{id}/result long-poll
            mode["stage"] = "result"
            blocked.clear()
            with ThreadPoolExecutor(max_workers=1) as pool:
                rfut = pool.submit(_http_json, port, "GET", f"/v1/jobs/{jid}/result?wait_s=6.0", token=_SYN_SUBMIT_TOK)
                self.assertTrue(blocked.wait(timeout=4.0))
                with psycopg.connect(self.dsn, autocommit=True) as admin:
                    admin.execute("SELECT pg_terminate_backend(%s)", (pids[1],))
                st_done, _ = _http_json(
                    port, "POST", f"/v1/jobs/{jid}/complete", token=_SYN_GPU_CLAIM_TOK,
                    body={"claim_token": cl["lease"]["claim_token"], "outcome": "succeeded", "result_ref": "artifact://reconn", "result_sha256": _RES_SHA},
                )
                self.assertEqual(st_done, 200)
                st_r, rbody = rfut.result(timeout=6.0)

            self.assertEqual((st_r, rbody["completed"], rbody["result"]["outcome"]), (200, True, "succeeded"))
            r_i = events.index("result:reconnect")
            self.assertEqual(events[r_i + 1 : r_i + 3], ["result:listen_committed", "result:recheck_durable"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_stale_completion_after_lease_recovery_preserves_one_effective_result(self) -> None:
        _queue, srv, port = self._start_stack(max_wait_s=10.0)
        try:
            st_sub, sub = _http_json(port, "POST", "/v1/jobs", token=_SYN_SUBMIT_TOK, body=self._submit_payload("recover-1", max_attempts=2))
            self.assertEqual(st_sub, 201)
            jid = sub["job"]["job_id"]

            # Worker 1 claims with short lease and stalls.
            st1, c1 = _http_json(
                port, "POST", "/v1/jobs/claim", token=_SYN_GPU_CLAIM_TOK,
                body={"resource_class": "gpu:bombadil-4090", "worker_id": "gpu-w1", "lease_s": 0.3, "wait_s": 2.0},
            )
            self.assertEqual((st1, c1["claimed"], c1["lease"]["attempt"]), (200, True, 1))
            tok1 = c1["lease"]["claim_token"]

            # Worker 2 waits over HTTP with zero extra traffic and recovers attempt 2 upon lease expiry.
            t0 = time.monotonic()
            st2, c2 = _http_json(
                port, "POST", "/v1/jobs/claim", token=_SYN_GPU_CLAIM_TOK,
                body={"resource_class": "gpu:bombadil-4090", "worker_id": "gpu-w2", "lease_s": 30.0, "wait_s": 5.0},
            )
            self.assertLess(time.monotonic() - t0, 2.5)
            self.assertEqual((st2, c2["claimed"], c2["lease"]["attempt"]), (200, True, 2))
            tok2 = c2["lease"]["claim_token"]
            self.assertNotEqual(tok1, tok2)

            # Worker 1's stale heartbeat and stale completion are rejected 409 lease_fenced.
            st_shb, shb = _http_json(port, "POST", f"/v1/jobs/{jid}/heartbeat", token=_SYN_GPU_CLAIM_TOK, body={"claim_token": tok1, "lease_s": 30.0})
            st_sc, sc = _http_json(
                port, "POST", f"/v1/jobs/{jid}/complete", token=_SYN_GPU_CLAIM_TOK,
                body={"claim_token": tok1, "outcome": "failed", "error_detail": "stale-worker-1"},
            )
            self.assertEqual((st_shb, shb["error"], st_sc, sc["error"]), (409, "lease_fenced", 409, "lease_fenced"))

            # Worker 2 heartbeats and writes the ONE effective durable terminal result.
            st_hb2, _ = _http_json(port, "POST", f"/v1/jobs/{jid}/heartbeat", token=_SYN_GPU_CLAIM_TOK, body={"claim_token": tok2, "lease_s": 45.0})
            st_ok, done = _http_json(
                port, "POST", f"/v1/jobs/{jid}/complete", token=_SYN_GPU_CLAIM_TOK,
                body={"claim_token": tok2, "outcome": "succeeded", "result_ref": "artifact://w2/final.mp4", "result_sha256": _RES_SHA},
            )
            self.assertEqual((st_hb2, st_ok, done["result"]["outcome"]), (200, 200, "succeeded"))

            # Duplicate completion by either worker is fenced 409; result remains immutable.
            st_dup1, _ = _http_json(port, "POST", f"/v1/jobs/{jid}/complete", token=_SYN_GPU_CLAIM_TOK, body={"claim_token": tok1, "outcome": "cancelled"})
            st_dup2, _ = _http_json(port, "POST", f"/v1/jobs/{jid}/complete", token=_SYN_GPU_CLAIM_TOK, body={"claim_token": tok2, "outcome": "failed"})
            self.assertEqual((st_dup1, st_dup2), (409, 409))

            st_res, final_res = _http_json(port, "GET", f"/v1/jobs/{jid}/result?wait_s=1.0", token=_SYN_SUBMIT_TOK)
            self.assertEqual((st_res, final_res["completed"]), (200, True))
            self.assertEqual(final_res["result"]["outcome"], "succeeded")
            self.assertEqual(final_res["result"]["result_ref"], "artifact://w2/final.mp4")
            self.assertEqual(final_res["result"]["result_sha256"], _RES_SHA)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
