"""Staging-only digest tests. Steps run at least once with a durable workflow/dedup ID.

The operator must keep the same immutable local checkout available across restarts.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dbos import WorkflowHandle

    from sov_workflow.runtime import DBOSRuntime

ALLOWED_PROJECTS = ("sov-workflow",)
ALLOWED_SUITES = {
    "decision_digest": (
        "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-p", "test_decision_digest*.py", "-v",
    ),
}
DEFAULT_QUEUE_NAME = "job1_digest_tests"


class TransientJobError(Exception):
    """The test process could not start or finish in time."""


def _validate_revision(revision: str) -> None:
    if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("invalid_revision")


def validate_job_spec(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict) or payload.keys() != {"project", "revision", "suite_id"}:
        raise ValueError("invalid_job_spec")
    if not all(isinstance(value, str) for value in payload.values()):
        raise ValueError("invalid_job_spec")
    if payload["project"] not in ALLOWED_PROJECTS or payload["suite_id"] not in ALLOWED_SUITES:
        raise ValueError("unsupported_job")
    _validate_revision(payload["revision"])
    return dict(payload)


def _digest(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build_job_key(spec: object) -> str:
    return _digest(validate_job_spec(spec))


def verify_no_conflict(existing_spec: object, incoming_spec: object) -> None:
    if validate_job_spec(existing_spec) != validate_job_spec(incoming_spec):
        raise ValueError("conflicting_job_input")


def build_isolated_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {key: source[key] for key in ("PATH", "LANG", "LC_ALL", "HOME", "TMPDIR") if key in source}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _git(directory: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", *args], cwd=directory, env=build_isolated_env(),
            stdin=subprocess.DEVNULL, capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("invalid_git_checkout") from exc
    return os.fsdecode(result.stdout).removesuffix("\n")


def verify_checkout_revision(checkout_dir: str | Path, pinned_revision: str) -> Path:
    """Require a clean working tree rooted at the operator's checkout."""
    _validate_revision(pinned_revision)
    directory = Path(checkout_dir).resolve()
    if not directory.is_dir():
        raise ValueError("invalid_checkout_dir")
    if _git(directory, "rev-parse", "--is-inside-work-tree") != "true":
        raise ValueError("invalid_git_checkout")
    if Path(_git(directory, "rev-parse", "--show-toplevel")).resolve() != directory:
        raise ValueError("invalid_checkout_dir")
    if _git(directory, "rev-parse", "--verify", "HEAD^{commit}") != pinned_revision:
        raise ValueError("revision_mismatch")
    if _git(directory, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("dirty_checkout")
    return directory


def materialize_verified_checkout(source_repo: str | Path, revision: str, dest_dir: str | Path) -> Path:
    """Clone a local commit into a new or empty directory and verify its tree."""
    _validate_revision(revision)
    source = Path(source_repo).resolve()
    dest = Path(dest_dir).resolve()
    if _git(source, "rev-parse", "--verify", f"{revision}^{{commit}}") != revision:
        raise ValueError("revision_mismatch")
    source_tree = _git(source, "rev-parse", f"{revision}^{{tree}}")
    # Git refuses to clone into an existing nonempty directory.
    _git(source, "clone", "--local", "--no-hardlinks", "--no-checkout", "--", str(source), str(dest))
    _git(dest, "checkout", "--detach", revision)
    checkout = verify_checkout_revision(dest, revision)
    if _git(checkout, "rev-parse", f"{revision}^{{tree}}") != source_tree:
        raise ValueError("tree_mismatch")
    return checkout


def _pinned_job(spec: object, pinned_revision: str) -> dict[str, str]:
    job = validate_job_spec(spec)
    if job["revision"] != pinned_revision:
        raise ValueError("revision_mismatch")
    return job


def run_digest_suite_isolated(
    spec: object, *, checkout_dir: str | Path, pinned_revision: str, worker_id: str, attempt: int = 1,
    python_executable: str | Path | None = None, timeout_s: float = 60.0,
) -> dict[str, Any]:
    job = _pinned_job(spec, pinned_revision)
    directory = verify_checkout_revision(checkout_dir, pinned_revision)
    started = datetime.now(UTC).isoformat()
    try:
        result = subprocess.run(
            [python_executable or sys.executable, *ALLOWED_SUITES[job["suite_id"]]],
            cwd=directory, env=build_isolated_env(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout_s, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TransientJobError("suite_execution_interrupted") from exc

    evidence = {
        **job, "job_key": _digest(job), "returncode": result.returncode,
        "outcome": "passed" if result.returncode == 0 else "failed",
    }
    output_hash = hashlib.sha256(result.stdout)
    output_hash.update(result.stderr)
    return {
        **evidence, "started_at": started, "finished_at": datetime.now(UTC).isoformat(),
        "attempt": attempt, "worker_id": worker_id,
        "evidence_digest": _digest({**evidence, "stdout_stderr_sha256": output_hash.hexdigest()}),
        "execution_guarantee": "at_least_once_with_durable_dedup",
    }


def run_with_bounded_retries[T](fn: Callable[..., T], *, max_attempts: int = 3) -> T:
    if max_attempts < 1:
        raise ValueError("invalid_max_attempts")
    for attempt in range(1, max_attempts):
        try:
            return fn(attempt=attempt)
        except TransientJobError:
            continue
    return fn(attempt=max_attempts)


@dataclass(frozen=True)
class DigestWorker:
    runtime: DBOSRuntime
    submit: Callable[[object], WorkflowHandle[dict[str, Any]]]

    def shutdown(self) -> None:
        self.runtime.shutdown()


def lookup_result(job_key: str) -> dict[str, Any] | None:
    """Wait for an existing job, or return None if it was never submitted."""
    from dbos import DBOS

    if DBOS.get_workflow_status(job_key) is None:
        return None
    return DBOS.retrieve_workflow(job_key).get_result()


def create_worker_runtime(
    *, dsn_file: str | Path | None = None, dsn: str | None = None, schema: str = "job1_worker",
    executor_id: str = "worker-1", operator_checkout_dir: str | Path, operator_pinned_revision: str,
) -> DigestWorker:
    from dbos import DBOS

    from sov_workflow.runtime import enqueue_partitioned, launch_service_dbos, make_queue

    checkout = verify_checkout_revision(operator_checkout_dir, operator_pinned_revision)

    @DBOS.step(name="job1_digest_suite")
    def execute(job: dict[str, str]) -> dict[str, Any]:
        return run_with_bounded_retries(
            lambda attempt: run_digest_suite_isolated(
                job, checkout_dir=checkout, pinned_revision=operator_pinned_revision,
                worker_id=executor_id, attempt=attempt,
            ),
            max_attempts=3,
        )

    @DBOS.workflow(name="job1_digest_workflow")
    def workflow(job: dict[str, str]) -> dict[str, Any]:
        return execute(job)

    runtime = launch_service_dbos(
        "job1-digest-tests", dsn_file=dsn_file, dsn=dsn, schema=schema, executor_id=executor_id,
    )
    try:
        queue = make_queue(DEFAULT_QUEUE_NAME, global_concurrency=1, partition_concurrency=1)
    except Exception:
        runtime.shutdown()
        raise

    def submit(payload: object) -> WorkflowHandle[dict[str, Any]]:
        job = _pinned_job(payload, operator_pinned_revision)
        key = _digest(job)
        existing = DBOS.get_workflow_status(key)
        if existing is not None:
            if existing.input is None or len(existing.input["args"]) != 1:
                raise ValueError("conflicting_job_input")
            verify_no_conflict(existing.input["args"][0], job)
            return DBOS.retrieve_workflow(key)
        # DBOS 3.7 permits a dedup ID with the single empty-string partition.
        # NULL would be invisible to a partitioned queue's poller.
        return enqueue_partitioned(queue, workflow, job, partition_key="", workflow_id=key, deduplication_id=key)

    return DigestWorker(runtime, submit)
