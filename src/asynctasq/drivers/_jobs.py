"""Values shared by durable job stores and the managed worker."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from ._postgres_jobs import PostgresJobStore
    from ._redis_jobs import RedisJobStore
    from .base_driver import BaseDriver
    from .retry_utils import RetryStrategy

    type JobStore = PostgresJobStore | RedisJobStore

MAX_RESULT_BYTES = 64 * 1024


class JobFailure(StrEnum):
    INVALID_PAYLOAD = "invalid_payload"
    EXECUTION_ERROR = "execution_error"
    EXECUTION_TIMEOUT = "execution_timeout"
    RESULT_ENCODING = "result_encoding"
    LEASE_EXPIRED = "lease_expired"

    @property
    def summary(self) -> str:
        return _FAILURE_SUMMARIES[self]


_FAILURE_SUMMARIES = {
    JobFailure.INVALID_PAYLOAD: "The task message was rejected",
    JobFailure.EXECUTION_ERROR: "Task execution failed",
    JobFailure.EXECUTION_TIMEOUT: "The task exceeded its execution timeout",
    JobFailure.RESULT_ENCODING: "The task result could not be stored",
    JobFailure.LEASE_EXPIRED: "The final execution attempt lost its delivery lease",
}


class TaskCancellation(StrEnum):
    """Outcome of an operator or application's cancellation request."""

    CANCELLED = "cancelled"
    REQUESTED = "requested"
    UNSUPPORTED = "unsupported"
    ALREADY_FINISHED = "already_finished"


class TaskSubmissionConflictError(ValueError):
    """A durable submission key already identifies different work."""


@dataclass(frozen=True, slots=True)
class JobSubmission:
    task_id: UUID
    queue: str
    task_name: str
    payload: bytes
    delay: int
    visibility_timeout: int
    max_attempts: int
    retry_delay: int
    retry_strategy: "RetryStrategy"
    idempotency_key: str | None = None
    fingerprint: bytes | None = None


@dataclass(frozen=True, slots=True)
class JobClaim:
    task_id: UUID
    token: UUID
    queue: str
    payload: bytes
    max_attempts: int
    retry_delay: int
    retry_strategy: "RetryStrategy"
    visibility_timeout: int
    deadline: float
    ready_wait: float | None = None


@dataclass(frozen=True, slots=True)
class JobLease:
    deadline: float
    cancel_requested: bool


@dataclass(frozen=True, slots=True)
class RecoveredJob:
    task_id: UUID
    task_name: str
    attempts: int
    failure: JobFailure | None = JobFailure.LEASE_EXPIRED


def durable_job_store(driver: "BaseDriver") -> "JobStore | None":
    store = getattr(driver, "_job_store", None)
    if store is None:
        return None
    from ._postgres_jobs import PostgresJobStore
    from ._redis_jobs import RedisJobStore

    return store if isinstance(store, (PostgresJobStore, RedisJobStore)) else None
