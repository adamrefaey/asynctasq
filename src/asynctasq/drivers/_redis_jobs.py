"""Opt-in durable jobs for one persistent Redis server."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import msgspec

from . import _redis_job_scripts as scripts
from ._jobs import (
    MAX_RESULT_BYTES,
    JobClaim,
    JobFailure,
    JobLease,
    JobSubmission,
    RecoveredJob,
    TaskCancellation,
    TaskSubmissionConflictError,
)

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from .redis_driver import RedisDriver

_NAMESPACE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_IO_TIMEOUT = 5
_CLAIM_BATCH = 32
_PRUNE_LIMIT = 1000
_MAX_SECONDS = 2**31 - 1
_DURABILITY_SETTINGS = {
    "maxmemory-policy": "noeviction",
    "appendonly": "yes",
    "appendfsync": "always",
    "no-appendfsync-on-rewrite": "no",
}


class RedisDurableConfigError(RuntimeError):
    """The Redis server is unsuitable for the durable preview."""


class RedisJobStore:
    def __init__(self, driver: RedisDriver, namespace: str) -> None:
        from redis.exceptions import (
            AuthenticationError,
            BusyLoadingError,
            OutOfMemoryError,
        )
        from redis.exceptions import (
            ConnectionError as RedisConnectionError,
        )
        from redis.exceptions import (
            TimeoutError as RedisTimeoutError,
        )

        if not _NAMESPACE.fullmatch(namespace):
            raise ValueError(
                "Redis durable namespaces must contain 1 to 64 ASCII letters, digits, _ or -"
            )
        self._driver = driver
        self._prefix = f"asynctasq:durable:v1:{namespace}"
        self._records = f"{self._prefix}:jobs"
        self._finished = f"{self._prefix}:finished"
        self._auth_error = AuthenticationError
        self._transient = (
            RedisConnectionError,
            RedisTimeoutError,
            OutOfMemoryError,
            BusyLoadingError,
        )
        self._prepared: Redis | None = None
        self._prepare_lock = asyncio.Lock()

    async def ready(self) -> Redis:
        client = self._driver.client
        if client is not None and self._prepared is client:
            return client
        async with self._prepare_lock:
            if self._driver.client is None:
                await self._driver.connect()
            client = self._driver.client
            assert client is not None
            if self._prepared is not client:
                async with asyncio.timeout(_IO_TIMEOUT), client.pipeline(transaction=False) as pipe:
                    pipe.info("server")
                    pipe.info("replication")
                    pipe.info("persistence")
                    # Redis 6.2 takes one CONFIG GET parameter per command.
                    for setting in _DURABILITY_SETTINGS:
                        pipe.config_get(setting)
                    server, replication, persistence, *options = await pipe.execute()
                if server["redis_mode"] != "standalone" or replication["role"] != "master":
                    raise RedisDurableConfigError(
                        "The Redis durable preview requires a standalone primary"
                    )
                if any(
                    option.get(setting) != required
                    for (setting, required), option in zip(
                        _DURABILITY_SETTINGS.items(), options, strict=True
                    )
                ):
                    raise RedisDurableConfigError(
                        "The Redis durable preview requires noeviction and AOF with fsync always, including during rewrite"
                    )
                if (
                    persistence.get("aof_enabled") != 1
                    or persistence.get("aof_last_write_status") != "ok"
                    or persistence.get("aof_rewrite_scheduled")
                    or (
                        persistence.get("aof_rewrite_in_progress")
                        and not persistence.get("aof_current_size")
                    )
                ):
                    raise RedisDurableConfigError(
                        "The Redis append-only file is not ready for durable jobs"
                    )
                self._prepared = client
            return client

    def _keys(self, queue: str | None) -> list[str]:
        keys = [self._records, self._finished]
        if queue is not None:
            keys.append(f"{self._prefix}:queue:{sha256(queue.encode()).hexdigest()}")
        return keys

    async def _run(self, script: str, queue: str | None, *args: str | bytes | int) -> Any:
        keys = self._keys(queue)
        try:
            async with asyncio.timeout(_IO_TIMEOUT):
                await self.ready()
                return await self._driver._run_script(script, len(keys), *keys, *args)
        except self._auth_error:
            raise
        except (*self._transient, TimeoutError) as error:
            self._prepared = None
            raise ConnectionError("Redis durable operation could not be confirmed") from error

    async def submit(self, job: JobSubmission) -> tuple[UUID, bool]:
        if max(job.delay, job.visibility_timeout, job.max_attempts, job.retry_delay) > _MAX_SECONDS:
            raise ValueError("Redis durable job timing or attempt limit is out of range")
        metadata: dict[str, Any] = {
            "id": str(job.task_id),
            "queue": job.queue,
            "name": job.task_name,
            "delay": job.delay,
            "status": "queued",
            "attempts": 0,
            "max_attempts": job.max_attempts,
            "visibility": job.visibility_timeout,
            "retry_delay": job.retry_delay,
            "retry_strategy": job.retry_strategy,
        }
        if job.idempotency_key is not None:
            assert job.fingerprint is not None
            scope = msgspec.msgpack.encode([job.queue, job.task_name, job.idempotency_key])
            metadata["key"] = f"k:{sha256(scope).hexdigest()}"
            metadata["fingerprint"] = job.fingerprint.hex()
        answer = await self._run(
            scripts.SUBMIT,
            job.queue,
            str(job.task_id),
            msgspec.msgpack.encode(metadata),
            job.payload,
        )
        if not answer:
            raise TaskSubmissionConflictError(
                "Idempotency key already used for a different job submission"
            )
        return UUID(answer[0].decode()), bool(answer[1])

    async def claim(self, queue: str) -> JobClaim | RecoveredJob | None:
        sent = asyncio.get_running_loop().time()
        failure = JobFailure.LEASE_EXPIRED
        token = uuid4()
        answer = await self._run(
            scripts.CLAIM, queue, str(token), failure.value, failure.summary, _CLAIM_BATCH
        )
        if not answer:
            return None
        job = msgspec.msgpack.decode(answer[0])
        task_id = UUID(job["id"])
        if job["status"] != "queued":
            return RecoveredJob(
                task_id,
                job["name"],
                job["attempts"],
                failure if job["status"] == "failed" else None,
            )
        duration = job["visibility"]
        return JobClaim(
            task_id,
            token,
            queue,
            answer[1],
            job["max_attempts"],
            job["retry_delay"],
            job["retry_strategy"],
            duration,
            sent + duration,
            answer[2] / 1000,
        )

    async def lease(self, claim: JobClaim, *, renew: bool = False) -> JobLease | None:
        sent = asyncio.get_running_loop().time()
        answer = await self._run(
            scripts.LEASE, claim.queue, str(claim.task_id), str(claim.token), int(renew)
        )
        return JobLease(sent + answer[0] / 1000, bool(answer[1])) if answer else None

    async def _transition(
        self, claim: JobClaim, operation: str, state: str, *args: str | bytes | int
    ) -> Any:
        parameters = (str(claim.task_id), str(claim.token), operation, state, str(uuid4()), *args)
        try:
            answer = await self._run(scripts.TRANSITION, claim.queue, *parameters)
        except ConnectionError:
            # The transaction ID and live receipt make a single replay safe.
            answer = await self._run(scripts.TRANSITION, claim.queue, *parameters)
        return answer.decode() if isinstance(answer, bytes) else answer

    async def start(self, claim: JobClaim, *, cancellable: bool = False) -> int | None:
        return await self._transition(claim, "start", "queued", int(cancellable))

    async def reschedule(
        self, claim: JobClaim, delay: int, *, before_start: bool = False
    ) -> str | None:
        return await self._transition(
            claim, "retry", "queued" if before_start else "running", min(delay, _MAX_SECONDS)
        )

    async def finish(
        self,
        claim: JobClaim,
        *,
        result: bytes | None = None,
        failure: JobFailure | None = None,
        before_start: bool = False,
    ) -> str | None:
        if result is not None and len(result) > MAX_RESULT_BYTES:
            raise ValueError("Durable job result exceeds the encoded size limit")
        return await self._transition(
            claim,
            "finish",
            "queued" if before_start else "running",
            int(result is not None),
            failure.value if failure is not None else "",
            failure.summary if failure is not None else "",
            result if result is not None else b"",
        )

    async def _metadata(self, task_id: UUID) -> dict[str, Any] | None:
        from .redis_driver import maybe_await

        async with asyncio.timeout(_IO_TIMEOUT):
            client = await self.ready()
            packed = await maybe_await(client.hget(self._records, f"j:{task_id}"))
        return msgspec.msgpack.decode(packed) if packed is not None else None

    async def inspect(self, task_id: UUID) -> dict[str, Any] | None:
        job = await self._metadata(task_id)
        if job is None:
            return None
        return {
            "task_id": job["id"],
            "task_name": job["name"],
            "queue_name": job["queue"],
            "status": job["status"],
            "current_attempt": job["attempts"],
            "max_attempts": job["max_attempts"],
            "created_at": _timestamp(job["created"]),
            "available_at": _timestamp(job["available"]),
            "finished_at": _timestamp(job.get("finished")),
            "error_code": job.get("error_code"),
            "error_message": job.get("error_message"),
            "cancel_requested": job.get("cancel_requested", False),
        }

    async def outcome(self, task_id: UUID) -> dict[str, Any] | None:
        answer = await self._run(scripts.OUTCOME, None, str(task_id), MAX_RESULT_BYTES)
        if not answer:
            return None
        job = msgspec.msgpack.decode(answer[0])
        return {
            "status": job["status"],
            "result": answer[1] if len(answer) == 2 else None,
            "error_code": job.get("error_code"),
            "error_message": job.get("error_message"),
        }

    async def cancel(self, task_id: UUID) -> TaskCancellation | None:
        job = await self._metadata(task_id)
        if job is None:
            return None
        answer = await self._run(scripts.CANCEL, job["queue"], str(task_id))
        return TaskCancellation(answer.decode()) if answer else None

    async def prune(self, older_than: int, limit: int) -> int:
        if older_than < 1 or not 1 <= limit <= _PRUNE_LIMIT:
            raise ValueError(
                f"Retention age must be positive and Redis batch size between 1 and {_PRUNE_LIMIT}"
            )
        return await self._run(scripts.PRUNE, None, older_than, limit)


def _timestamp(ms: int | None) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000, UTC) if ms is not None else None
