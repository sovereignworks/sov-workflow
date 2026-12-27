"""Exercise JOB1 with real unittest subprocesses and disposable DBOS storage."""
import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path

from shared_jobs import (
    ALLOWED_PROJECTS,
    ALLOWED_SUITES,
    DEFAULT_QUEUE_NAME,
    TransientJobError,
    build_isolated_env,
    build_job_key,
    create_worker_runtime,
    lookup_result,
    materialize_verified_checkout,
    run_digest_suite_isolated,
    run_with_bounded_retries,
    validate_job_spec,
    verify_checkout_revision,
    verify_no_conflict,
)

SPEC = {"project": "sov-workflow", "revision": "a" * 40, "suite_id": "decision_digest"}


class SpecTests(unittest.TestCase):
    def test_canonical_job_key(self):
        self.assertEqual(ALLOWED_PROJECTS, ("sov-workflow",))
        self.assertEqual(ALLOWED_SUITES, {
            "decision_digest": (
                "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-p", "test_decision_digest*.py", "-v",
            ),
        })
        self.assertEqual(validate_job_spec(SPEC), SPEC)
        reordered = dict(reversed(SPEC.items()))
        self.assertEqual(build_job_key(SPEC), "f6bb7589a212efcaa73ca27f6a9015fee09ae372d611b872d429e3640b14e27d")
        self.assertEqual(build_job_key(SPEC), build_job_key(reordered))
        verify_no_conflict(SPEC, reordered)
        other = dict(SPEC, revision="b" * 40)
        self.assertNotEqual(build_job_key(SPEC), build_job_key(other))
        with self.assertRaisesRegex(ValueError, "^conflicting_job_input$"):
            verify_no_conflict(SPEC, other)

    def test_invalid_payloads(self):
        invalid = [None, [], "job", {}, dict(SPEC, project="other"), dict(SPEC, suite_id="../tests")]
        for key in SPEC:
            invalid.append({k: v for k, v in SPEC.items() if k != key})
            invalid.append({**SPEC, key: []})
        invalid.extend({**SPEC, key: "x"} for key in ("command", "cwd", "secret", "env", "checkout_dir", "extra"))
        invalid.extend(dict(SPEC, revision=sha) for sha in ("a" * 39, "b" * 41, "A" * 40, "g" * 40, "0" * 40 + "\n"))
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_job_spec(payload)

    def test_environment_is_allowlisted(self):
        safe = dict(PATH="/bin", LANG="C", LC_ALL="C", HOME="/home/test", TMPDIR="/tmp")
        unsafe = ("dsn", "Database", "Pg", "SECRET", "Token", "Key", "password", "Credential", "auth", "other")
        source = {**safe, **{f"prefix_{key}_suffix": "private" for key in unsafe}, "PYTHONPATH": "/bad"}
        self.assertEqual(build_isolated_env(source), {**safe, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(build_isolated_env({}), {"PYTHONDONTWRITEBYTECODE": "1"})


class RetryTests(unittest.TestCase):
    def test_transient_recovery_and_exhaustion(self):
        calls = []

        def flaky(*, attempt):
            calls.append(attempt)
            if attempt < 3:
                raise TransientJobError("temporary")
            return "done"

        self.assertEqual(run_with_bounded_retries(flaky), "done")
        self.assertEqual(calls, [1, 2, 3])
        calls.clear()
        with self.assertRaisesRegex(TransientJobError, "temporary"):
            run_with_bounded_retries(flaky, max_attempts=2)
        self.assertEqual(calls, [1, 2])

    def test_non_transient_failure(self):
        calls = []

        def permanent(*, attempt):
            calls.append(attempt)
            raise ValueError("permanent")

        with self.assertRaisesRegex(ValueError, "permanent"):
            run_with_bounded_retries(permanent)
        self.assertEqual(calls, [1])


# Record the exact runner output, including variable timing, for independent hashing.
FIXTURE = """
import os
import sys
import unittest
from pathlib import Path

class Transcript:
    def write(self, text):
        with open('../transcript', 'ab') as log:
            log.write(text.encode())
        return sys.__stderr__.write(text)

    def flush(self):
        sys.__stderr__.flush()

sys.stderr = Transcript()

class DecisionDigest(unittest.TestCase):
    def test_boundary(self):
        with open('../runs', 'a') as log:
            log.write('x')
        print('private-output')
        self.assertNotIn('JOB1_TEST_DATABASE_DSN', os.environ)
        self.assertNotIn('PGPASSWORD', os.environ)
        self.assertEqual(os.environ['PYTHONDONTWRITEBYTECODE'], '1')
        if Path('../fail').exists():
            self.fail('private-failure')
"""


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.checkout = self.root / "checkout"
        tests = self.checkout / "tests"
        tests.mkdir(parents=True)
        self.fixture = tests / "test_decision_digest_sample.py"
        self.fixture.write_text(FIXTURE)
        (tests / "test_other.py").write_text("raise RuntimeError('wrong suite')")

        self.git("init", "-q")
        self.revision = self.commit()
        self.spec = dict(SPEC, revision=self.revision)

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args], cwd=cwd or self.checkout, text=True, env=build_isolated_env(),
        ).strip()

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Worker", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def run_suite(self, **kwargs):
        return run_digest_suite_isolated(
            self.spec, checkout_dir=self.checkout, pinned_revision=self.revision, worker_id="cpu", **kwargs,
        )

    def test_passing_suite_without_git_metadata(self):
        self.checkout.joinpath(".git").rename(self.root / "metadata")
        for revision in ("a" * 40, "b" * 40):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                run_digest_suite_isolated(
                    dict(SPEC, revision=revision), checkout_dir=self.checkout, pinned_revision=revision, worker_id="cpu",
                )
        self.assertFalse((self.root / "runs").exists())

    def test_revision_mismatch(self):
        with self.assertRaisesRegex(ValueError, "^revision_mismatch$"):
            run_digest_suite_isolated(SPEC, checkout_dir=self.checkout, pinned_revision=self.revision, worker_id="cpu")
        self.assertFalse((self.root / "runs").exists())

    def test_materialize_prior_commit(self):
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.fixture.write_text("raise AssertionError")
        self.commit()
        dest = self.root / "clone"
        self.assertEqual(materialize_verified_checkout(self.checkout, self.revision, dest), dest)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}", cwd=dest), tree)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=dest), "HEAD")
        self.assertEqual(verify_checkout_revision(dest, self.revision), dest)
        with self.assertRaises(ValueError):
            materialize_verified_checkout(self.checkout, self.revision, dest)

    def test_invalid_source_or_revision(self):
        dest = self.root / "clone"
        for revision in ("HEAD", "A" * 40, "a" * 40, self.git("rev-parse", "HEAD^{tree}")):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                materialize_verified_checkout(self.checkout, revision, dest)
        with self.assertRaises(ValueError):
            materialize_verified_checkout(self.root, self.revision, dest)
        self.assertFalse(dest.exists())
        with self.assertRaisesRegex(ValueError, "^invalid_revision$"):
            verify_checkout_revision(self.checkout, "A" * 40)

    def test_metadata_and_evidence(self):
        name = "JOB1_TEST_DATABASE_DSN"
        previous = os.environ.get(name)
        os.environ[name] = "postgresql://user:private@localhost/db"
        if previous is None:
            self.addCleanup(os.environ.pop, name)
        else:
            self.addCleanup(os.environ.__setitem__, name, previous)

        for outcome, code in (("passed", 0), ("failed", 1)):
            with self.subTest(outcome=outcome):
                if code:
                    (self.root / "fail").touch()
                transcript = self.root / "transcript"
                transcript.write_bytes(b"")
                result = self.run_suite(attempt=2)
                output = b"private-output\n" + transcript.read_bytes()
                self.assertIn(b"private-failure" if code else b"OK", output)
                evidence = dict(self.spec, job_key=build_job_key(self.spec), outcome=outcome, returncode=code)
                canonical = json.dumps(
                    dict(evidence, stdout_stderr_sha256=hashlib.sha256(output).hexdigest()),
                    sort_keys=True, separators=(",", ":"),
                )
                started, finished = (datetime.fromisoformat(result[k]) for k in ("started_at", "finished_at"))
                self.assertEqual(started.tzinfo, UTC)
                self.assertEqual(finished.tzinfo, UTC)
                self.assertLessEqual(started, finished)
                self.assertEqual(result, {
                    **evidence, "worker_id": "cpu", "attempt": 2,
                    "started_at": started.isoformat(), "finished_at": finished.isoformat(),
                    "execution_guarantee": "at_least_once_with_durable_dedup",
                    "evidence_digest": hashlib.sha256(canonical.encode()).hexdigest(),
                })
                self.assertNotIn("private", json.dumps(result))

    def test_missing_or_non_directory_checkout(self):
        for path in (self.root / "missing", self.fixture, self.fixture.parent):
            with self.subTest(path=path), self.assertRaises(ValueError):
                verify_checkout_revision(path, self.revision)

    def test_launch_and_timeout_are_transient(self):
        with self.assertRaises(TransientJobError):
            self.run_suite(python_executable=self.root / "absent")
        self.fixture.write_text("import time\ntime.sleep(30)")
        self.spec["revision"] = self.revision = self.commit()
        with self.assertRaises(TransientJobError):
            self.run_suite(timeout_s=0.1)

    def check_restart(self, dsn):
        from dbos import DBOS

        schema = "job1_" + uuid.uuid4().hex
        key = build_job_key(self.spec)

        def start(executor_id="worker-1", pin=self.revision):
            return create_worker_runtime(
                dsn=dsn, schema=schema, operator_checkout_dir=self.checkout,
                operator_pinned_revision=pin, executor_id=executor_id,
            )

        worker = start()
        try:
            with self.assertRaisesRegex(ValueError, "^revision_mismatch$"):
                worker.submit(SPEC)
            self.assertIsNone(lookup_result(build_job_key(SPEC)))
            self.assertIsNone(lookup_result(key))
            handle = worker.submit(self.spec)
            self.assertEqual(handle.get_workflow_id(), key)
            status = DBOS.get_workflow_status(key)
            self.assertEqual(status.queue_name, DEFAULT_QUEUE_NAME)
            self.assertEqual(status.queue_partition_key, "")
            if status.status == "ENQUEUED":
                self.assertEqual(status.deduplication_id, key)
            deadline = time.monotonic() + 20
            while status.status in ("ENQUEUED", "PENDING") and time.monotonic() < deadline:
                time.sleep(0.1)
                status = DBOS.get_workflow_status(key)
            self.assertEqual(status.status, "SUCCESS")
            result = handle.get_result()
            self.assertEqual(result["outcome"], "passed")
        finally:
            worker.shutdown()

        def assert_rejected(error):
            with self.assertRaisesRegex(ValueError, error):
                self.run_suite()
            with self.assertRaisesRegex(ValueError, error):
                start("worker-2")

        extra = self.checkout / "extra"
        extra.touch()
        assert_rejected("dirty_checkout")
        extra.unlink()
        self.fixture.write_text(FIXTURE + "# changed")
        assert_rejected("dirty_checkout")
        self.git("add", ".")
        assert_rejected("dirty_checkout")
        new_revision = self.commit()
        assert_rejected("revision_mismatch")

        # Even a durable result for the old revision cannot bypass the new pin.
        repinned = start("repinned", new_revision)
        try:
            self.assertEqual(lookup_result(key), result)
            with self.assertRaisesRegex(ValueError, "^revision_mismatch$"):
                repinned.submit(self.spec)
        finally:
            repinned.shutdown()

        self.git("checkout", "-q", "--detach", self.revision)
        restarted = start("worker-2")
        try:
            self.assertEqual(lookup_result(key), result)
            self.assertEqual(restarted.submit(self.spec).get_result(), result)
        finally:
            restarted.shutdown()

    @unittest.skipUnless(find_spec("dbos"), "DBOS not installed")
    def test_sqlite_restart(self):
        self.check_restart(f"sqlite:///{self.root / 'worker.sqlite'}")
        self.assertEqual((self.root / "runs").read_text(), "x")

    @unittest.skipUnless(os.environ.get("SOV_JOB1_PG17_DSN"), "SOV_JOB1_PG17_DSN not set")
    def test_disposable_pg17_restart(self):
        self.check_restart(os.environ["SOV_JOB1_PG17_DSN"])
        self.assertEqual((self.root / "runs").read_text(), "x")
