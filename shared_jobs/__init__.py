"""Shared staging jobs."""

from .digest_test_worker import (
    ALLOWED_PROJECTS,
    ALLOWED_SUITES,
    DEFAULT_QUEUE_NAME,
    DigestWorker,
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
from .event_queue import SharedEventQueue
from .event_queue_schema import (
    DEFAULT_DB_NAME,
    DEFAULT_SCHEMA,
    EXECUTION_GUARANTEE,
    JOBS_NOTIFY_CHANNEL,
    RESULTS_NOTIFY_CHANNEL,
    TERMINAL_OUTCOMES,
    ClaimLease,
    ConflictingJobInputError,
    EventQueueError,
    JobNotFoundError,
    JobRecord,
    JobResult,
    JobSpec,
    LeaseFenceError,
    LeaseHeartbeat,
    build_event_job_key,
    build_spec_digest,
    ensure_event_queue_schema,
    validate_event_spec,
)

__all__ = [
    "ALLOWED_PROJECTS", "ALLOWED_SUITES", "DEFAULT_QUEUE_NAME", "DigestWorker", "TransientJobError",
    "build_isolated_env", "build_job_key", "create_worker_runtime", "lookup_result", "materialize_verified_checkout",
    "run_digest_suite_isolated", "run_with_bounded_retries", "validate_job_spec", "verify_checkout_revision", "verify_no_conflict",
    "ClaimLease", "ConflictingJobInputError", "DEFAULT_DB_NAME", "DEFAULT_SCHEMA", "EXECUTION_GUARANTEE",
    "EventQueueError", "JOBS_NOTIFY_CHANNEL", "JobNotFoundError", "JobRecord", "JobResult", "JobSpec",
    "LeaseFenceError", "LeaseHeartbeat", "RESULTS_NOTIFY_CHANNEL", "SharedEventQueue", "TERMINAL_OUTCOMES",
    "build_event_job_key", "build_spec_digest", "ensure_event_queue_schema", "validate_event_spec",
]
