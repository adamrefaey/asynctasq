"""Application clients and handles for durable tasks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self
from uuid import UUID

from asynctasq.config import Config
from asynctasq.drivers._jobs import TaskCancellation, durable_job_store
from asynctasq.drivers._postgres_jobs import PostgresJobSchemaError, PostgresJobStore
from asynctasq.drivers._redis_jobs import RedisDurableConfigError
from asynctasq.serializers.msgspec_serializer import MsgspecSerializer

from .dispatcher import Dispatcher
from .driver_factory import DriverFactory

if TYPE_CHECKING:
    from asynctasq.serializers import BaseSerializer
    from asynctasq.tasks import BaseTask


class TaskStatus(StrEnum):
    """Persisted states of a durable task."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobEventKind(StrEnum):
    """Redacted lifecycle and progress records in a durable job history."""

    SUBMITTED = "submitted"
    STARTED = "started"
    RETRY_SCHEDULED = "retry_scheduled"
    LEASE_LOST = "lease_lost"
    CANCEL_REQUESTED = "cancel_requested"
    PROGRESS = "progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class JobEvent:
    """A job-scoped cursor and bounded public event fields."""

    cursor: int
    kind: JobEventKind
    attempt: int
    recorded_at: datetime
    percent: int | None = None
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class JobEventPage:
    """A snapshot of a job and its next page of retained history."""

    events: tuple[JobEvent, ...]
    status: TaskStatus
    next_cursor: int
    oldest_cursor: int | None
    has_more: bool

    @property
    def complete(self) -> bool:
        """Whether the job is terminal and this page reaches the end of its history."""
        return not self.has_more and self.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING)


class JobEventCursorExpiredError(ValueError):
    """Some events after the requested cursor have been pruned."""

    def __init__(self, oldest_cursor: int) -> None:
        self.oldest_cursor = oldest_cursor
        super().__init__(f"The event cursor has expired. Oldest retained event is {oldest_cursor}.")


@dataclass(frozen=True, slots=True)
class TaskInspection:
    """Task metadata without the input envelope or encoded result."""

    task_id: str
    task_name: str
    queue: str
    status: TaskStatus
    current_attempt: int
    max_attempts: int
    created_at: datetime
    available_at: datetime
    finished_at: datetime | None
    error_code: str | None
    error_message: str | None
    cancel_requested: bool = False


class TaskNotFoundError(LookupError):
    """The task ID is invalid or absent from the client's durable table."""


class TaskFailedError(RuntimeError):
    """The worker committed a failed outcome."""

    def __init__(self, task_id: str, code: str, summary: str) -> None:
        self.task_id = task_id
        self.code = code
        self.summary = summary
        super().__init__(f"Task {task_id} failed ({code}). {summary}")


class TaskCancelledError(RuntimeError):
    """The task has a terminal cancelled outcome."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"Task {task_id} was cancelled")


class TaskResultTimeoutError(TimeoutError):
    """The deadline for waiting on a result expired."""


class TaskResultDecodeError(ValueError):
    """The stored result exceeds the size limit or could not be decoded."""


@dataclass(frozen=True, slots=True)
class TaskHandle:
    """A durable task ID bound to an open result client."""

    id: str
    _client: _DurableResultClient = field(repr=False)

    async def status(self) -> TaskStatus:
        """Read the current persisted task state."""
        return (await self._client.inspect(self.id)).status

    async def result(self, timeout: float | None = None) -> Any:
        """Wait for the committed result, with an optional timeout in seconds."""
        return await self._client._result(self.id, timeout)

    async def cancel(self) -> TaskCancellation:
        """Cancel a queued job or request cooperative cancellation of a running job."""
        return await self._client.cancel(self.id)

    async def read_events(self, *, after: int = 0, limit: int = 100) -> JobEventPage:
        """Read retained PostgreSQL events after this job's cursor."""
        return await self._client._read_events(self.id, after, limit)


def _task_uuid(task_id: str) -> UUID:
    try:
        return UUID(task_id)
    except (AttributeError, TypeError, ValueError):
        raise TaskNotFoundError("Invalid durable task ID. Expected a UUID.") from None


class _DurableResultClient:
    _driver_name: ClassVar[Literal["postgres", "redis"]]

    def __init__(
        self,
        config: Config | None = None,
        *,
        serializer: BaseSerializer | None = None,
        poll_interval: float = 0.2,
    ) -> None:
        if not isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("The result polling interval must be positive and finite")

        config = config if config is not None else Config.get()
        if self._driver_name == "postgres" and config.postgres.durable_table is None:
            raise PostgresJobSchemaError(
                "Set ASYNCTASQ_POSTGRES_DURABLE_TABLE to use PostgreSQL durable results."
            )
        if self._driver_name == "redis" and config.redis.durable_namespace is None:
            raise RedisDurableConfigError(
                "Set ASYNCTASQ_REDIS_DURABLE_NAMESPACE to use Redis durable results."
            )
        self._driver = DriverFactory.create(self._driver_name, config)
        store = durable_job_store(self._driver)
        assert store is not None
        self._store = store
        self._dispatcher = Dispatcher(self._driver, serializer, config=config)
        self._serializer = self._dispatcher.serializer
        self._poll_interval = poll_interval
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def _check_loop(self) -> None:
        if self._closed:
            raise RuntimeError("The durable result client is closed")
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("The durable result client is in use on another event loop")
        self._loop = loop

    async def __aenter__(self) -> Self:
        self._check_loop()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the client's database pool."""
        if not self._closed:
            self._check_loop()
            self._closed = True
            await self._driver.disconnect()

    def handle(self, task_id: str) -> TaskHandle:
        """Reopen a task ID for this table, with lookup deferred until a read."""
        return TaskHandle(str(_task_uuid(task_id)), self)

    async def submit(
        self,
        task: BaseTask,
        queue: str | None = None,
        delay: int | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> TaskHandle:
        """Commit a task to this client's table and return its handle."""
        self._check_loop()
        task_id = await self._dispatcher._dispatch(
            task, queue, delay, idempotency_key=idempotency_key, driver=self._driver
        )
        return TaskHandle(task_id, self)

    async def inspect(self, task_id: str) -> TaskInspection:
        """Read metadata by public task ID without loading the task or result."""
        self._check_loop()
        job_id = _task_uuid(task_id)
        row = await self._store.inspect(job_id)
        if row is None:
            raise TaskNotFoundError(f"Unknown durable task ID {job_id}")
        return TaskInspection(
            task_id=str(row["task_id"]),
            task_name=row["task_name"],
            queue=row["queue_name"],
            status=TaskStatus(row["status"]),
            current_attempt=row["current_attempt"],
            max_attempts=row["max_attempts"],
            created_at=row["created_at"],
            available_at=row["available_at"],
            finished_at=row["finished_at"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            cancel_requested=row["cancel_requested"],
        )

    async def cancel(self, task_id: str) -> TaskCancellation:
        """Persist a cancellation by public task ID."""
        self._check_loop()
        job_id = _task_uuid(task_id)
        outcome = await self._store.cancel(job_id)
        if outcome is None:
            raise TaskNotFoundError(f"Unknown durable task ID {job_id}")
        return outcome

    async def _read_events(self, task_id: str, after: int, limit: int) -> JobEventPage:
        self._check_loop()
        store = self._store
        if not isinstance(store, PostgresJobStore):
            raise NotImplementedError("Job event history requires durable PostgreSQL")
        if type(after) is not int or not 0 <= after < 2**63:
            raise ValueError("The event cursor must be a nonnegative 64-bit integer")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("The event page size must be between 1 and 100")
        job_id = _task_uuid(task_id)
        rows = await store.history(job_id, after, limit)
        if not rows:
            raise TaskNotFoundError(f"Unknown durable task ID {job_id}")

        first = rows[0]
        oldest = first["oldest"]
        latest = first["latest"] or 0
        if after and oldest is not None and after < oldest - 1:
            raise JobEventCursorExpiredError(oldest)
        if after > latest:
            raise ValueError("The event cursor is ahead of this job's history")
        events = tuple(
            JobEvent(
                row["cursor"],
                JobEventKind(row["kind"]),
                row["attempt"],
                row["recorded_at"],
                row["percent"],
                row["failure_code"],
            )
            for row in rows
            if row["cursor"] is not None
        )
        next_cursor = events[-1].cursor if events else after
        return JobEventPage(
            events, TaskStatus(first["status"]), next_cursor, oldest, next_cursor < latest
        )

    async def _result(self, task_id: str, timeout: float | None) -> Any:
        if timeout is not None and (not isfinite(timeout) or timeout < 0):
            raise ValueError("The result timeout must be nonnegative and finite")
        job_id = _task_uuid(task_id)
        deadline = asyncio.timeout(timeout)
        try:
            async with deadline:
                while True:
                    self._check_loop()
                    row = await self._store.outcome(job_id)
                    if row is None:
                        raise TaskNotFoundError(f"Unknown durable task ID {job_id}")
                    if row["status"] == TaskStatus.SUCCEEDED:
                        return await self._decode_result(row["result"])
                    if row["status"] == TaskStatus.FAILED:
                        raise TaskFailedError(str(job_id), row["error_code"], row["error_message"])
                    if row["status"] == TaskStatus.CANCELLED:
                        raise TaskCancelledError(str(job_id))
                    await asyncio.sleep(self._poll_interval)
        except TimeoutError:
            if deadline.expired():
                raise TaskResultTimeoutError(
                    f"Timed out waiting for durable task {job_id}"
                ) from None
            raise

    async def _decode_result(self, data: bytes | None) -> Any:
        if data is None:
            raise TaskResultDecodeError("Stored task result exceeds the encoded size limit")
        serializer = self._serializer
        try:
            if type(serializer) is MsgspecSerializer:
                result = await serializer.restore_params(serializer.decode_data(data))
            else:
                result = await serializer.deserialize(data)
            return result["result"]
        except TimeoutError:
            raise
        except Exception as error:
            raise TaskResultDecodeError("Could not decode the stored task result") from error


class PostgresResultClient(_DurableResultClient):
    """Read and submit tasks using the configured durable PostgreSQL table.

    Use as an async context manager or call `aclose()` in the owning event loop.
    Pass the worker's serializer when it uses a custom codec.
    """

    _driver_name = "postgres"

    async def read_events(self, task_id: str, *, after: int = 0, limit: int = 100) -> JobEventPage:
        """Read a bounded event page. Zero starts at the oldest retained record."""
        return await self._read_events(task_id, after, limit)


class RedisResultClient(_DurableResultClient):
    """Read and submit tasks in an explicit Redis durable preview namespace."""

    _driver_name = "redis"
