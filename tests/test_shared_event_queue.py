"""Unit and disposable PostgreSQL 17 synthetic proof suite for JOB2 SharedEventQueue."""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psycopg

from shared_jobs.event_queue import SharedEventQueue
from shared_jobs.event_queue_schema import (
    DEFAULT_DB_NAME,
    DEFAULT_SCHEMA,
    EXECUTION_GUARANTEE,
    JOBS_NOTIFY_CHANNEL,
    RESULTS_NOTIFY_CHANNEL,
    ConflictingJobInputError,
    JobNotFoundError,
    LeaseFenceError,
    build_event_job_key,
    build_spec_digest,
    channel_names,
    validate_event_spec,
)

_PG_BIN_CANDIDATES = (Path("/usr/lib/postgresql/17/bin"),)
_REV_A = "a" * 40
_REV_B = "b" * 40
_SHA_A = hashlib.sha256(b"payload-a").hexdigest()
_SHA_B = hashlib.sha256(b"payload-b").hexdigest()
_RES_SHA = hashlib.sha256(b"result-artifact").hexdigest()


def _find_pg_bin() -> Path | None:
    for cand in _PG_BIN_CANDIDATES:
        if (cand / "initdb").is_file() and (cand / "pg_ctl").is_file():
            return cand
    initdb = shutil.which("initdb")
    pg_ctl = shutil.which("pg_ctl")
    return Path(initdb).parent if initdb and pg_ctl else None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _DisposablePG17:
    """Isolated ephemeral PostgreSQL 17 cluster with dedicated logical sov_jobs database."""

    def __init__(self) -> None:
        self.external_dsn = os.environ.get("SOV_JOB2_PG17_DSN", "").strip()
        self.dsn: str = ""
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._pg_bin: Path | None = None
        self._data_dir: Path | None = None

    def start(self) -> str | None:
        if self.external_dsn:
            self.dsn = self.external_dsn
            return self.dsn
        self._pg_bin = _find_pg_bin()
        if self._pg_bin is None:
            return None
        self._tmp = tempfile.TemporaryDirectory(prefix="pg-job2-")
        root = Path(self._tmp.name)
        self._data_dir = root / "data"
        sock_dir = root / "sock"
        sock_dir.mkdir()
        port = _free_port()
        subprocess.run(
            [str(self._pg_bin / "initdb"), "-D", str(self._data_dir), "-U", "postgres", "--auth=trust", "--no-locale", "-E", "UTF8"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            [
                str(self._pg_bin / "pg_ctl"), "-D", str(self._data_dir), "-l", str(root / "pg.log"),
                "-o", f"-h 127.0.0.1 -p {port} -k {sock_dir} -c listen_addresses=127.0.0.1",
                "start",
            ],
            check=True, capture_output=True, text=True,
        )
        admin_dsn = f"postgresql://postgres@127.0.0.1:{port}/postgres"
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {DEFAULT_DB_NAME}")
        self.dsn = f"postgresql://postgres@127.0.0.1:{port}/{DEFAULT_DB_NAME}"
        return self.dsn

    def stop(self) -> None:
        if self._pg_bin and self._data_dir and self._data_dir.is_dir():
            subprocess.run(
                [str(self._pg_bin / "pg_ctl"), "-D", str(self._data_dir), "-m", "immediate", "stop"],
                check=False, capture_output=True, text=True,
            )
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


class EventQueueSpecTests(unittest.TestCase):
    def test_canonical_dedup_key_and_spec_validation(self) -> None:
        spec1 = validate_event_spec(
            program="filmstudio", work_id="shot-01", revision=_REV_A,
            resource_class="gpu:bombadil-4090", payload_ref="s3://bucket/a.json",
            payload_sha256=_SHA_A, max_attempts=3,
        )
        spec2 = validate_event_spec(
            program="filmstudio", work_id="shot-01", revision=_REV_B,
            resource_class="gpu:bombadil-4090", payload_ref="s3://bucket/b.json",
            payload_sha256=_SHA_B, max_attempts=3,
        )
        self.assertEqual(build_event_job_key(spec1), build_event_job_key(spec2))
        self.assertNotEqual(build_spec_digest(spec1), build_spec_digest(spec2))
        self.assertEqual(channel_names(DEFAULT_SCHEMA), (JOBS_NOTIFY_CHANNEL, RESULTS_NOTIFY_CHANNEL))
        self.assertEqual(channel_names("sov_jobs_alt"), ("sov_jobs_sov_jobs_alt", "sov_job_results_sov_jobs_alt"))

    def test_invalid_inputs_and_dsn_scrubbing(self) -> None:
        with self.assertRaises(ValueError):
            validate_event_spec(
                program="filmstudio", work_id="shot-01", revision=_REV_A,
                resource_class="gpu:bombadil-4090", payload_ref="s3://a",
                payload_sha256="not-a-sha", max_attempts=3,
            )
        with self.assertRaises(ValueError):
            validate_event_spec(
                program="filmstudio", work_id="shot-01", revision=_REV_A,
                resource_class="gpu:bombadil-4090", payload_ref="s3://a",
                payload_sha256=_SHA_A, max_attempts=0,
            )
        q = SharedEventQueue(dsn="postgresql://user:supersecret@127.0.0.1:5432/sov_jobs")
        self.assertNotIn("supersecret", repr(q))
        self.assertIn("***", repr(q))


class SharedEventQueuePG17ProofTests(unittest.TestCase):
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

    def _new_queue(self) -> SharedEventQueue:
        if not self.dsn:
            self.skipTest("PostgreSQL 17 binary and SOV_JOB2_PG17_DSN unavailable")
        type(self)._case_seq += 1
        schema = f"sov_jobs_t{os.getpid()}_{type(self)._case_seq}"
        queue = SharedEventQueue(dsn=self.dsn, schema=schema)
        queue.ensure_schema()
        return queue

    def _submit(
        self,
        queue: SharedEventQueue,
        work_id: str,
        *,
        revision: str = _REV_A,
        resource_class: str = "gpu:bombadil-4090",
        payload_ref: str = "artifact://prime/job.json",
        payload_sha256: str = _SHA_A,
        max_attempts: int = 2,
    ) -> Any:
        return queue.submit_job(
            program="filmstudio", work_id=work_id, revision=revision,
            resource_class=resource_class, payload_ref=payload_ref,
            payload_sha256=payload_sha256, max_attempts=max_attempts,
        )

    def test_concurrent_arrival_and_single_claim_under_contention(self) -> None:
        queue = self._new_queue()
        ready = threading.Barrier(5)

        def worker(idx: int) -> Any:
            entered = False

            def hook(event: str, _data: dict[str, Any]) -> None:
                nonlocal entered
                if event == "recheck_durable" and not entered:
                    entered = True
                    ready.wait(timeout=5.0)

            return queue.claim_job("gpu:bombadil-4090", f"gpu-worker-{idx}", lease_s=30.0, wait_s=5.0, lifecycle_hook=hook)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(worker, i) for i in range(4)]
            ready.wait(timeout=5.0)
            t0 = time.monotonic()
            submitted = [self._submit(queue, f"shot-{i}") for i in range(4)]
            leases = [f.result(timeout=5.0) for f in futs]
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 2.5)
        self.assertTrue(all(lease is not None for lease in leases))
        claimed_ids = {lease.job_id for lease in leases if lease is not None}
        self.assertEqual(claimed_ids, {rec.job_id for rec in submitted})
        self.assertEqual(len({lease.claim_token for lease in leases if lease is not None}), 4)

        # 5 workers racing for 1 single job: exactly 1 wins, 4 time out cleanly.
        race_ready = threading.Barrier(6)

        def racer(idx: int) -> Any:
            seen = False

            def hook(event: str, _data: dict[str, Any]) -> None:
                nonlocal seen
                if event == "recheck_durable" and not seen:
                    seen = True
                    race_ready.wait(timeout=5.0)

            return queue.claim_job("gpu:bombadil-4090", f"racer-{idx}", lease_s=30.0, wait_s=0.45, lifecycle_hook=hook)

        with ThreadPoolExecutor(max_workers=5) as pool:
            rfuts = [pool.submit(racer, i) for i in range(5)]
            race_ready.wait(timeout=5.0)
            single = self._submit(queue, "shot-race-1")
            outcomes = [f.result(timeout=5.0) for f in rfuts]

        winners = [x for x in outcomes if x is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].job_id, single.job_id)

    def test_reconnect_commits_listen_before_rechecking_durable_rows(self) -> None:
        queue = self._new_queue()
        events: list[str] = []
        first_pid: list[int] = []
        blocked = threading.Event()

        def claim_hook(event: str, data: dict[str, Any]) -> None:
            events.append(event)
            if event == "listen_committed" and not first_pid:
                first_pid.append(int(data["pid"]))
            elif event == "recheck_durable" and not blocked.is_set():
                blocked.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(queue.claim_job, "gpu:bombadil-4090", "gpu-reconnect", lease_s=30.0, wait_s=6.0, lifecycle_hook=claim_hook)
            self.assertTrue(blocked.wait(timeout=4.0))
            assert self.dsn is not None
            with psycopg.connect(self.dsn, autocommit=True) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (first_pid[0],))
            job = self._submit(queue, "shot-during-disconnect")
            lease = fut.result(timeout=6.0)

        self.assertIsNotNone(lease)
        assert lease is not None
        self.assertEqual(lease.job_id, job.job_id)
        rec_idx = events.index("reconnect")
        self.assertEqual(events[rec_idx + 1], "listen_committed")
        self.assertEqual(events[rec_idx + 2], "recheck_durable")

        # Same reconnect guarantee on wait_result.
        res_events: list[str] = []
        res_pid: list[int] = []
        res_blocked = threading.Event()

        def res_hook(event: str, data: dict[str, Any]) -> None:
            res_events.append(event)
            if event == "listen_committed" and not res_pid:
                res_pid.append(int(data["pid"]))
            elif event == "recheck_durable" and not res_blocked.is_set():
                res_blocked.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            rfut = pool.submit(queue.wait_result, job.job_id, wait_s=6.0, lifecycle_hook=res_hook)
            self.assertTrue(res_blocked.wait(timeout=4.0))
            with psycopg.connect(self.dsn, autocommit=True) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (res_pid[0],))
            queue.complete_job(job.job_id, lease.claim_token, outcome="succeeded", result_ref="artifact://ok", result_sha256=_RES_SHA)
            res = rfut.result(timeout=6.0)

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.outcome, "succeeded")
        r_idx = res_events.index("reconnect")
        self.assertEqual(res_events[r_idx + 1], "listen_committed")
        self.assertEqual(res_events[r_idx + 2], "recheck_durable")

    def test_idle_expiry_requeues_and_times_out_without_traffic(self) -> None:
        queue = self._new_queue()
        # Case A: max_attempts=2, worker 1 dies silently, blocked worker 2 wakes on lease_expires_at.
        job_a = self._submit(queue, "shot-idle-retry", max_attempts=2)
        lease1 = queue.claim_job("gpu:bombadil-4090", "worker-silent", lease_s=0.35, wait_s=1.0)
        self.assertIsNotNone(lease1)
        assert lease1 is not None

        t0 = time.monotonic()
        lease2 = queue.claim_job("gpu:bombadil-4090", "worker-reclaim", lease_s=30.0, wait_s=5.0)
        elapsed_a = time.monotonic() - t0
        self.assertIsNotNone(lease2)
        assert lease2 is not None
        self.assertLess(elapsed_a, 2.0)
        self.assertEqual(lease2.job_id, job_a.job_id)
        self.assertEqual(lease2.attempt, 2)
        self.assertNotEqual(lease2.claim_token, lease1.claim_token)

        # Client wait timeout is NOT a job failure.
        self.assertIsNone(queue.wait_result(job_a.job_id, wait_s=0.15))
        still_claimed = queue.get_job(job_a.job_id)
        self.assertIsNotNone(still_claimed)
        assert still_claimed is not None
        self.assertEqual(still_claimed.status, "claimed")

        # Case B: max_attempts=1, producer waiting BEFORE claim wakes right on lease_expires_at with ZERO traffic.
        job_b = self._submit(queue, "shot-idle-timeout", max_attempts=1)
        waiter_ready = threading.Event()

        def hook(event: str, _data: dict[str, Any]) -> None:
            if event == "recheck_durable":
                waiter_ready.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            wf = pool.submit(queue.wait_result, job_b.job_id, wait_s=5.0, lifecycle_hook=hook)
            self.assertTrue(waiter_ready.wait(timeout=3.0))
            t1 = time.monotonic()
            claimed_b = queue.claim_job("gpu:bombadil-4090", "worker-crash", lease_s=0.35, wait_s=1.0)
            self.assertIsNotNone(claimed_b)
            result_b = wf.result(timeout=4.0)
            elapsed_b = time.monotonic() - t1

        self.assertIsNotNone(result_b)
        assert result_b is not None
        self.assertLess(elapsed_b, 2.0)
        self.assertEqual(result_b.outcome, "timed_out")
        self.assertEqual(result_b.attempt, 1)

        # Case C: release_job with retry_delay_s wakes blocked worker right on available_at.
        job_c = self._submit(queue, "shot-delayed-retry", max_attempts=2)
        lc1 = queue.claim_job("gpu:bombadil-4090", "worker-yield", lease_s=30.0, wait_s=1.0)
        assert lc1 is not None
        queue.release_job(job_c.job_id, lc1.claim_token, retry_delay_s=0.35, error_detail="transient")
        t2 = time.monotonic()
        lc2 = queue.claim_job("gpu:bombadil-4090", "worker-after-delay", lease_s=30.0, wait_s=5.0)
        self.assertIsNotNone(lc2)
        assert lc2 is not None
        self.assertEqual(lc2.attempt, 2)
        self.assertGreaterEqual(time.monotonic() - t2, 0.25)
        self.assertLess(time.monotonic() - t2, 2.0)

        # Releasing on final attempt transitions to durable terminal failed and wakes wait_result.
        rel_final = queue.release_job(job_c.job_id, lc2.claim_token, error_detail="exhausted")
        self.assertEqual(rel_final.status, "failed")
        res_c = queue.wait_result(job_c.job_id, wait_s=1.0)
        self.assertIsNotNone(res_c)
        assert res_c is not None
        self.assertEqual(res_c.outcome, "failed")

    def test_stale_completion_and_unexpired_lease_fencing(self) -> None:
        queue = self._new_queue()
        job = self._submit(queue, "shot-fenced", max_attempts=2)
        lease1 = queue.claim_job("gpu:bombadil-4090", "worker-1", lease_s=0.25, wait_s=1.0)
        assert lease1 is not None
        time.sleep(0.35)

        # Even before any worker reclaims, expired lease MUST fail writes.
        with self.assertRaises(LeaseFenceError):
            queue.heartbeat_job(job.job_id, lease1.claim_token, lease_s=30.0)
        with self.assertRaises(LeaseFenceError):
            queue.complete_job(job.job_id, lease1.claim_token, outcome="succeeded", result_ref="stale://1", result_sha256=_RES_SHA)

        # Worker 2 reclaims attempt 2; worker 1 remains fenced; worker 2 produces the one durable terminal result.
        lease2 = queue.claim_job("gpu:bombadil-4090", "worker-2", lease_s=30.0, wait_s=2.0)
        assert lease2 is not None
        self.assertEqual(lease2.attempt, 2)
        with self.assertRaises(LeaseFenceError):
            queue.release_job(job.job_id, lease1.claim_token)
        with self.assertRaises(LeaseFenceError):
            queue.complete_job(job.job_id, lease1.claim_token, outcome="failed", error_detail="stale")

        hb = queue.heartbeat_job(job.job_id, lease2.claim_token, lease_s=45.0)
        self.assertGreater(hb.lease_expires_at, lease2.lease_expires_at)

        final = queue.complete_job(job.job_id, lease2.claim_token, outcome="succeeded", result_ref="artifact://w2", result_sha256=_RES_SHA)
        self.assertEqual(final.outcome, "succeeded")
        self.assertEqual(final.result_ref, "artifact://w2")

        # Duplicate / late completions cannot overwrite the one durable terminal result.
        with self.assertRaises(LeaseFenceError):
            queue.complete_job(job.job_id, lease2.claim_token, outcome="failed", error_detail="dup")
        with self.assertRaises(LeaseFenceError):
            queue.complete_job(job.job_id, lease1.claim_token, outcome="cancelled")
        with self.assertRaises(JobNotFoundError):
            queue.wait_result("nonexistent-job-id", wait_s=0.1)

        stored = queue.wait_result(job.job_id, wait_s=0.5)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.outcome, "succeeded")
        self.assertEqual(stored.result_ref, "artifact://w2")
        self.assertEqual(stored.result_sha256, _RES_SHA)
        self.assertEqual(stored.execution_guarantee, EXECUTION_GUARANTEE)

    def test_duplicate_delivery_conflict_checks_and_gpu_runner_admission(self) -> None:
        queue = self._new_queue()
        first = self._submit(queue, "shot-dup-1", max_attempts=2)
        self.assertTrue(first.created)
        dup = self._submit(queue, "shot-dup-1", max_attempts=2)
        self.assertFalse(dup.created)
        self.assertEqual(dup.job_id, first.job_id)

        with self.assertRaises(ConflictingJobInputError):
            self._submit(queue, "shot-dup-1", revision=_REV_B, max_attempts=2)
        with self.assertRaises(ConflictingJobInputError):
            self._submit(queue, "shot-dup-1", payload_sha256=_SHA_B, max_attempts=2)

        # Duplicate NOTIFY hints delivered to an active listener never cause double claims.
        assert self.dsn is not None
        # Different resource_class cannot steal the queued GPU job.
        self.assertIsNone(queue.claim_job("cpu:other", "cpu-worker", lease_s=30.0, wait_s=0.1))
        queued = queue.get_job(first.job_id)
        assert queued is not None
        self.assertEqual(queued.status, "queued")

        rechecked = threading.Event()
        stop_listener = threading.Event()

        def on_life(ev: str, meta: dict[str, object]) -> None:
            # Only the losing listener sees the committed, unexpired lease.
            if ev == "recheck_durable" and not meta.get("found") and float(meta.get("next_deadline_s") or 0) > 1:
                rechecked.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [
                pool.submit(queue.claim_job, "gpu:bombadil-4090", worker, lease_s=30.0,
                            wait_s=10.0, lifecycle_hook=on_life, stop_event=stop_listener)
                for worker in ("hq-gpu-runner", "hq-gpu-runner-2")
            ]
            try:
                self.assertTrue(rechecked.wait(2.0), "listener did not observe the claimed job")
                with psycopg.connect(self.dsn, autocommit=True) as conn:
                    for _ in range(3):
                        rechecked.clear()
                        conn.execute("SELECT pg_notify(%s, %s)", (queue.jobs_channel, '{"resource_class":"gpu:bombadil-4090"}'))
                        self.assertTrue(rechecked.wait(2.0), "duplicate notification did not wake listener")
            finally:
                stop_listener.set()
            claimed = [lease for future in claims if (lease := future.result(timeout=3.0)) is not None]
        self.assertEqual(len(claimed), 1)
        lease = claimed[0]

        # Clean shutdown via stop_event interrupts a long block promptly without failing jobs.
        stop = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            t_stop = time.monotonic()
            sf = pool.submit(queue.claim_job, "gpu:bombadil-4090", "stopping-worker", lease_s=30.0, wait_s=30.0, stop_event=stop)
            time.sleep(0.15)
            stop.set()
            self.assertIsNone(sf.result(timeout=3.0))
            self.assertLess(time.monotonic() - t_stop, 2.0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            prime_wait = pool.submit(queue.wait_result, first.job_id, wait_s=5.0)
            queue.heartbeat_job(first.job_id, lease.claim_token, lease_s=60.0)
            queue.complete_job(first.job_id, lease.claim_token, outcome="succeeded", result_ref="artifact://gpu/out.mp4", result_sha256=_RES_SHA)
            res = prime_wait.result(timeout=5.0)

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.outcome, "succeeded")
        self.assertEqual(res.result_ref, "artifact://gpu/out.mp4")

    def test_heartbeat_and_complete_fenced_after_lock_wait_past_expiry(self) -> None:
        for op in ("heartbeat", "complete"):
            with self.subTest(op=op):
                queue = self._new_queue()
                job = self._submit(queue, f"shot-{op}-lock-exp", max_attempts=1)
                lease = queue.claim_job("gpu:bombadil-4090", "worker-1", lease_s=0.35, wait_s=1.0)
                assert lease is not None
                assert self.dsn is not None
                # Stale token is always refused while locked/unexpired.
                with self.assertRaises(LeaseFenceError):
                    if op == "heartbeat":
                        queue.heartbeat_job(job.job_id, "stale-token", lease_s=10.0)
                    else:
                        queue.complete_job(job.job_id, "stale-token", outcome="succeeded", result_ref="bad://1", result_sha256=_RES_SHA)

                locked = threading.Event()
                release_lock = threading.Event()

                def hold_lock(
                    schema: str = queue.schema,
                    jid: str = job.job_id,
                    ev_locked: threading.Event = locked,
                    ev_release: threading.Event = release_lock,
                ) -> None:
                    with psycopg.connect(self.dsn, autocommit=False) as conn:
                        conn.execute(f"SELECT 1 FROM {schema}.job_events WHERE job_id = %s FOR UPDATE", (jid,))
                        ev_locked.set()
                        ev_release.wait(timeout=2.0)
                        conn.rollback()

                with ThreadPoolExecutor(max_workers=2) as pool:
                    lf = pool.submit(hold_lock)
                    self.assertTrue(locked.wait(timeout=2.0))
                    if op == "heartbeat":
                        mf = pool.submit(queue.heartbeat_job, job.job_id, lease.claim_token, lease_s=10.0)
                    else:
                        mf = pool.submit(queue.complete_job, job.job_id, lease.claim_token, outcome="succeeded", result_ref="late://1", result_sha256=_RES_SHA)
                    time.sleep(0.55)
                    release_lock.set()
                    lf.result(timeout=2.0)
                    with self.assertRaises(LeaseFenceError):
                        mf.result(timeout=2.0)
                stored = queue.get_job(job.job_id)
                assert stored is not None
                self.assertEqual(stored.status, "claimed")
                self.assertIsNone(stored.outcome)
                self.assertEqual(stored.lease_expires_at, lease.lease_expires_at)

        # Current unexpired owner can still heartbeat and complete cleanly.
        queue = self._new_queue()
        job_ok = self._submit(queue, "shot-hb-comp-ok", max_attempts=1)
        lease_ok = queue.claim_job("gpu:bombadil-4090", "worker-ok", lease_s=5.0, wait_s=1.0)
        assert lease_ok is not None
        hb_ok = queue.heartbeat_job(job_ok.job_id, lease_ok.claim_token, lease_s=10.0)
        self.assertGreater(hb_ok.lease_expires_at, lease_ok.lease_expires_at)
        res_ok = queue.complete_job(job_ok.job_id, lease_ok.claim_token, outcome="succeeded", result_ref="ok://1", result_sha256=_RES_SHA)
        self.assertEqual(res_ok.outcome, "succeeded")

    def test_release_fenced_after_lock_wait_past_expiry(self) -> None:
        queue = self._new_queue()
        job = self._submit(queue, "shot-rel-fence", max_attempts=1)
        lease = queue.claim_job("gpu:bombadil-4090", "worker-1", lease_s=0.25, wait_s=1.0)
        assert lease is not None
        assert self.dsn is not None
        locked = threading.Event()
        release_lock = threading.Event()

        def hold_lock() -> None:
            with psycopg.connect(self.dsn, autocommit=False) as conn:
                conn.execute(f"SELECT 1 FROM {queue.schema}.job_events WHERE job_id = %s FOR UPDATE", (job.job_id,))
                locked.set()
                release_lock.wait(timeout=2.0)
                conn.rollback()

        with ThreadPoolExecutor(max_workers=2) as pool:
            lf = pool.submit(hold_lock)
            self.assertTrue(locked.wait(timeout=2.0))
            rf = pool.submit(queue.release_job, job.job_id, lease.claim_token, error_detail="late")
            time.sleep(0.45)
            release_lock.set()
            lf.result(timeout=2.0)
            with self.assertRaises(LeaseFenceError):
                rf.result(timeout=2.0)
        stored = queue.get_job(job.job_id)
        assert stored is not None
        self.assertEqual(stored.status, "claimed")
        self.assertIsNone(stored.outcome)

    def test_claim_wakes_promptly_after_locked_queued_row_rollback(self) -> None:
        queue = self._new_queue()
        job = self._submit(queue, "shot-locked-rb", max_attempts=2)
        assert self.dsn is not None
        locked = threading.Event()
        rechecked = threading.Event()

        def hold_queued_row() -> None:
            with psycopg.connect(self.dsn, autocommit=False) as conn:
                conn.execute(f"SELECT 1 FROM {queue.schema}.job_events WHERE job_id = %s FOR UPDATE", (job.job_id,))
                locked.set()
                rechecked.wait(timeout=2.0)
                conn.rollback()

        def hook(ev: str, meta: dict[str, object]) -> None:
            if ev == "recheck_durable" and not meta.get("found"):
                rechecked.set()

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            lf = pool.submit(hold_queued_row)
            self.assertTrue(locked.wait(timeout=2.0))
            cf = pool.submit(queue.claim_job, "gpu:bombadil-4090", "worker-after-rb", lease_s=5.0, wait_s=2.0, lifecycle_hook=hook)
            self.assertTrue(rechecked.wait(timeout=2.0))
            lf.result(timeout=2.0)
            lease = cf.result(timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(lease)
        self.assertLess(elapsed, 0.8)

    def test_heartbeat_shortening_notifies_blocked_claimant(self) -> None:
        queue = self._new_queue()
        job = self._submit(queue, "shot-hb-shorten", max_attempts=2)
        lease1 = queue.claim_job("gpu:bombadil-4090", "worker-1", lease_s=10.0, wait_s=1.0)
        assert lease1 is not None
        rechecked = threading.Event()

        def hook(ev: str, meta: dict[str, object]) -> None:
            if ev == "recheck_durable" and not meta.get("found"):
                rechecked.set()

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            cf = pool.submit(queue.claim_job, "gpu:bombadil-4090", "worker-2", lease_s=5.0, wait_s=2.0, lifecycle_hook=hook)
            self.assertTrue(rechecked.wait(timeout=2.0))
            queue.heartbeat_job(job.job_id, lease1.claim_token, lease_s=0.15)
            lease2 = cf.result(timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(lease2)
        assert lease2 is not None
        self.assertEqual(lease2.attempt, 2)
        self.assertLess(elapsed, 0.8)

    def test_claim_wakes_promptly_after_locked_overdue_claim_rollback(self) -> None:
        queue = self._new_queue()
        job = self._submit(queue, "shot-overdue-rb", max_attempts=2)
        lease1 = queue.claim_job("gpu:bombadil-4090", "worker-1", lease_s=0.15, wait_s=1.0)
        assert lease1 is not None
        assert self.dsn is not None
        locked = threading.Event()
        rechecked = threading.Event()

        def hold_overdue_row() -> None:
            with psycopg.connect(self.dsn, autocommit=False) as conn:
                conn.execute(f"SELECT 1 FROM {queue.schema}.job_events WHERE job_id = %s FOR UPDATE", (job.job_id,))
                locked.set()
                time.sleep(0.25)
                rechecked.wait(timeout=2.0)
                conn.rollback()

        def hook(ev: str, meta: dict[str, object]) -> None:
            if ev == "recheck_durable" and not meta.get("found"):
                rechecked.set()

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            lf = pool.submit(hold_overdue_row)
            self.assertTrue(locked.wait(timeout=2.0))
            time.sleep(0.22)
            cf = pool.submit(queue.claim_job, "gpu:bombadil-4090", "worker-after-overdue", lease_s=5.0, wait_s=2.0, lifecycle_hook=hook)
            self.assertTrue(rechecked.wait(timeout=2.0))
            lf.result(timeout=2.0)
            lease2 = cf.result(timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(lease2)
        assert lease2 is not None
        self.assertEqual(lease2.attempt, 2)
        self.assertLess(elapsed, 0.9)

    def test_single_snapshot_deadline_handles_concurrent_short_lease_commit(self) -> None:
        from shared_jobs.event_queue_waiter import open_worker_conn
        queue = self._new_queue()
        # Empty queue still blocks indefinitely (deadline is None).
        with open_worker_conn(queue._dsn) as empty_conn, empty_conn.transaction():
            claimed_empty, empty_deadline = queue._try_claim_once(empty_conn, "gpu:bombadil-4090", "w0", 5.0)
            self.assertIsNone(claimed_empty)
            self.assertIsNone(empty_deadline)
        job = self._submit(queue, "shot-snap-race", max_attempts=2)
        assert self.dsn is not None
        # Verify single-snapshot _try_claim_once always returns a bounded deadline across queued->claimed commit.
        with psycopg.connect(self.dsn, autocommit=False) as tx_claim, open_worker_conn(queue._dsn) as tx_read:
            tx_claim.execute(
                f"UPDATE {queue.schema}.job_events SET status='claimed', attempt=1, worker_id='w1', "
                "claim_token='tok1', claimed_at=clock_timestamp(), "
                "lease_expires_at=clock_timestamp() + interval '0.15 seconds' WHERE job_id=%s",
                (job.job_id,),
            )
            with tx_read.transaction():
                _, pre_deadline = queue._try_claim_once(tx_read, "gpu:bombadil-4090", "w2", 5.0)
            self.assertIsNotNone(pre_deadline)
            assert pre_deadline is not None
            self.assertLessEqual(pre_deadline, 0.1)
            tx_claim.commit()
            with tx_read.transaction():
                _, post_deadline = queue._try_claim_once(tx_read, "gpu:bombadil-4090", "w2", 5.0)
            self.assertIsNotNone(post_deadline)
            assert post_deadline is not None
            self.assertLessEqual(post_deadline, 0.25)

    def test_terminal_status_rejects_null_outcome_and_inf_seconds(self) -> None:
        from shared_jobs.event_queue_schema import validate_positive_seconds
        with self.assertRaises(ValueError):
            validate_positive_seconds("lease_s", float("inf"))
        queue = self._new_queue()
        job = self._submit(queue, "shot-null-outcome", max_attempts=1)
        assert self.dsn is not None
        with psycopg.connect(self.dsn, autocommit=True) as conn, self.assertRaises(psycopg.errors.CheckViolation):
            conn.execute(f"UPDATE {queue.schema}.job_events SET status = 'failed', completed_at = now() WHERE job_id = %s", (job.job_id,))

    def test_clean_wheel_includes_shared_jobs_and_imports_isolated(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        build_py = sys.executable
        if subprocess.run([build_py, "-c", "import setuptools.build_meta, wheel"], capture_output=True).returncode != 0:
            build_py = "/usr/bin/python3"
        with tempfile.TemporaryDirectory(prefix="wf-whl-build-") as td:
            src, out, ext = Path(td) / "src", Path(td) / "out", Path(td) / "ext"
            out.mkdir()
            ext.mkdir()
            shutil.copytree(repo_root, src, ignore=shutil.ignore_patterns(".git", "build", "*.egg-info", "__pycache__"))
            built = subprocess.run([build_py, "-c", "import setuptools.build_meta as bm, sys\nprint(bm.build_wheel(sys.argv[1]))", str(out)], cwd=src, check=True, capture_output=True, text=True)
            whl_path = out / built.stdout.strip().splitlines()[-1]
            with zipfile.ZipFile(whl_path) as zf:
                names = set(zf.namelist())
                for req in ("shared_jobs/__init__.py", "shared_jobs/event_queue.py", "shared_jobs/event_queue_schema.py", "shared_jobs/event_queue_waiter.py", "shared_jobs/digest_test_worker.py", "sov_workflow/runtime.py"):
                    self.assertIn(req, names)
                zf.extractall(ext)
            sp = [p for p in sys.path if "site-packages" in p or "dist-packages" in p]
            probe = "import pathlib, sys\nsys.path[:0] = sys.argv[2:]\nimport shared_jobs\nfrom shared_jobs import SharedEventQueue\nassert SharedEventQueue.__module__ == 'shared_jobs.event_queue'\nassert pathlib.Path(shared_jobs.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[1]).resolve())"
            res = subprocess.run([sys.executable, "-I", "-c", probe, str(ext), str(ext), *sp], cwd=ext, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
