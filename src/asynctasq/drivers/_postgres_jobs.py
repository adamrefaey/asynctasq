"""PostgreSQL schema and atomic transitions for opt-in durable jobs."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from ._jobs import (
    MAX_RESULT_BYTES as MAX_RESULT_BYTES,
)
from ._jobs import (
    JobClaim as PostgresJobClaim,
)
from ._jobs import (
    JobFailure as JobFailure,
)
from ._jobs import (
    JobLease,
    TaskCancellation,
    TaskSubmissionConflictError,
)
from ._jobs import (
    JobSubmission as PostgresJobSubmission,
)
from ._jobs import (
    RecoveredJob as ExpiredPostgresJob,
)
from ._postgres_job_schema import (
    READY_AT,
)
from ._postgres_job_schema import (
    PostgresJobSchema as PostgresJobSchema,
)
from ._postgres_job_schema import (
    PostgresJobSchemaError as PostgresJobSchemaError,
)
from ._postgres_worker_health import PostgresWorkerHealth

if TYPE_CHECKING:
    from asyncpg import Pool, Record

    from .base_driver import BaseDriver
    from .postgres_driver import PostgresDriver

_WORKER_IO_TIMEOUT = 5
_QUEUE_SAMPLE = 1001


class PostgresJobStore:
    """Store the delivery and the durable outcome in the same row."""

    def __init__(self, driver: PostgresDriver, table: str) -> None:
        from asyncpg import (
            AdminShutdownError,
            CannotConnectNowError,
            CrashShutdownError,
            DeadlockDetectedError,
            PostgresConnectionError,
            SerializationError,
            TooManyConnectionsError,
        )

        self.schema = PostgresJobSchema(table, driver.queue_table, driver.dead_letter_table)
        self.health = PostgresWorkerHealth(self)
        self._driver = driver
        self._schema_lock = asyncio.Lock()
        self._prepared: tuple[Pool, str] | None = None
        self._transient_errors = (
            OSError,
            AdminShutdownError,
            CannotConnectNowError,
            CrashShutdownError,
            PostgresConnectionError,
            DeadlockDetectedError,
            SerializationError,
            TooManyConnectionsError,
        )

    async def _pool(self) -> Pool:
        if self._driver.pool is None:
            await self._driver.connect()
        assert self._driver.pool is not None
        return self._driver.pool

    async def migrate(self) -> None:
        pool = await self._pool()
        async with pool.acquire() as conn:
            await self.schema.migrate(conn)

    async def ready(self) -> tuple[Pool, str]:
        prepared = self._prepared
        if prepared is not None and prepared[0] is self._driver.pool:
            return prepared

        async with self._schema_lock:
            pool = await self._pool()
            prepared = self._prepared
            if prepared is None or prepared[0] is not pool:
                async with pool.acquire() as conn:
                    table = await self.schema.current_relation(conn)
                if table is None:
                    raise PostgresJobSchemaError(
                        f"PostgreSQL durable table {self.schema.table!r} is missing or needs migration. "
                        "Run asynctasq migrate with the same durable table setting."
                    )
                prepared = self._prepared = (pool, table)
            return prepared

    async def inspect(self, task_id: UUID) -> Record | None:
        pool, table = await self.ready()
        return await pool.fetchrow(
            f"""
            SELECT task_id, task_name, queue_name, status, current_attempt, max_attempts,
                   created_at, available_at, finished_at, error_code, error_message, cancel_requested
            FROM {table} WHERE task_id = $1
            """,
            task_id,
        )

    async def outcome(self, task_id: UUID) -> Record | None:
        pool, table = await self.ready()
        return await pool.fetchrow(
            f"""
            SELECT status, CASE WHEN octet_length(result) <= $2 THEN result END AS result,
                   error_code, error_message
            FROM {table} WHERE task_id = $1
            """,
            task_id,
            MAX_RESULT_BYTES,
        )

    async def history(self, task_id: UUID, after: int, limit: int) -> list[Record]:
        async with asyncio.timeout(_WORKER_IO_TIMEOUT):
            pool, table = await self.ready()
            events = self.schema.events_relation(table)
            return await pool.fetch(
                f"""
                SELECT job.status,
                       (SELECT cursor FROM {events} WHERE task_id = $1
                           ORDER BY cursor LIMIT 1) AS oldest,
                       (SELECT cursor FROM {events} WHERE task_id = $1
                           ORDER BY cursor DESC LIMIT 1) AS latest,
                       page.cursor, page.kind, page.attempt, page.recorded_at, page.percent,
                       page.failure_code
                FROM {table} AS job
                LEFT JOIN LATERAL (
                    SELECT cursor, kind, attempt, recorded_at, percent, failure_code
                    FROM {events} WHERE task_id = $1 AND cursor > $2
                    ORDER BY cursor LIMIT $3
                ) AS page ON TRUE
                WHERE job.task_id = $1
                ORDER BY page.cursor
                """,
                task_id,
                after,
                limit,
            )

    async def report_progress(self, claim: PostgresJobClaim, percent: int) -> bool:
        async with asyncio.timeout(_WORKER_IO_TIMEOUT):
            pool, table = await self.ready()
            return await pool.fetchval(
                f"""
                WITH owned AS MATERIALIZED (
                    SELECT task_id, locked_until, progress_percent FROM {table}
                    WHERE task_id = $1 AND claim_token = $2 AND status = 'running'
                      AND NOT cancel_requested
                    FOR UPDATE
                ), live AS MATERIALIZED (
                    SELECT task_id, progress_percent FROM owned
                    WHERE locked_until > clock_timestamp()
                ), written AS (
                    UPDATE {table} AS job SET progress_percent = $3 FROM live
                    WHERE job.task_id = live.task_id AND live.progress_percent IS DISTINCT FROM $3
                )
                SELECT EXISTS (SELECT 1 FROM live)
                """,
                claim.task_id,
                claim.token,
                percent,
            )

    async def oldest_ready_age(self, queues: list[str]) -> float:
        """Sample the first ready row for each of up to 64 configured queues."""
        async with asyncio.timeout(_WORKER_IO_TIMEOUT):
            pool, table = await self.ready()
            return await pool.fetchval(
                f"""
                SELECT COALESCE(EXTRACT(EPOCH FROM statement_timestamp() - min(first.ready_at)), 0)::float8
                FROM unnest($1::text[]) AS queues(name)
                CROSS JOIN LATERAL (
                    SELECT {READY_AT} AS ready_at FROM {table}
                    WHERE queue_name = queues.name AND status IN ('queued', 'running')
                      AND {READY_AT} <= statement_timestamp()
                    ORDER BY {READY_AT}, created_at, task_id LIMIT 1
                ) AS first
                """,
                queues[:64],
            )

    async def queue_stats(self, queue: str) -> dict[str, Any]:
        async with asyncio.timeout(_WORKER_IO_TIMEOUT):
            pool, table = await self.ready()
            row = await pool.fetchrow(
                f"""
                WITH active AS MATERIALIZED (
                    SELECT available_at, locked_until FROM {table}
                    WHERE queue_name = $1 AND status IN ('queued', 'running')
                    ORDER BY {READY_AT}, created_at, task_id LIMIT $2
                ), finished AS MATERIALIZED (
                    SELECT status FROM {table} WHERE queue_name = $1 AND finished_at IS NOT NULL
                    ORDER BY finished_at DESC, task_id DESC LIMIT $2
                )
                SELECT
                    (SELECT count(*) FROM active WHERE available_at <= statement_timestamp()
                        AND (locked_until IS NULL OR locked_until <= statement_timestamp())) AS depth,
                    (SELECT count(*) FROM active WHERE locked_until > statement_timestamp()) AS processing,
                    count(*) FILTER (WHERE status = 'succeeded') AS completed_total,
                    count(*) FILTER (WHERE status = 'failed') AS failed_total,
                    count(*) FILTER (WHERE status = 'cancelled') AS cancelled_total,
                    (count(*) >= $2 OR (SELECT count(*) >= $2 FROM active)) AS truncated
                FROM finished
                """,
                queue,
                _QUEUE_SAMPLE,
            )
        assert row is not None
        return {"name": queue, "count_scope": "durable_retained", **dict(row)}

    async def cancel(self, task_id: UUID) -> TaskCancellation | None:
        pool, table = await self.ready()
        async with asyncio.timeout(_WORKER_IO_TIMEOUT):
            outcome = await pool.fetchval(
                f"""
                WITH locked AS MATERIALIZED (
                    SELECT task_id, status, locked_until, cancellable FROM {table}
                    WHERE task_id = $1 FOR UPDATE
                ), decision AS MATERIALIZED (
                    SELECT task_id, CASE
                        WHEN status IN ('queued', 'cancelled') THEN 'cancelled'
                        WHEN status <> 'running' THEN 'already_finished'
                        WHEN locked_until <= clock_timestamp() THEN 'cancelled'
                        WHEN cancellable THEN 'requested'
                        ELSE 'unsupported'
                    END AS outcome
                    FROM locked
                ), changed AS (
                    UPDATE {table} AS job
                    SET status = CASE WHEN d.outcome = 'cancelled' THEN 'cancelled' ELSE job.status END,
                        claim_token = CASE WHEN d.outcome = 'requested' THEN job.claim_token END,
                        locked_until = CASE WHEN d.outcome = 'requested' THEN job.locked_until END,
                        finished_at = CASE WHEN d.outcome = 'cancelled' THEN clock_timestamp() END,
                        cancellable = d.outcome = 'requested', cancel_requested = d.outcome = 'requested'
                    FROM decision AS d WHERE job.task_id = d.task_id
                       AND ((d.outcome = 'cancelled' AND job.status <> 'cancelled')
                         OR (d.outcome = 'requested' AND NOT job.cancel_requested))
                )
                SELECT outcome FROM decision
                """,
                task_id,
            )
        return TaskCancellation(outcome) if outcome is not None else None

    async def submit(self, job: PostgresJobSubmission) -> tuple[UUID, bool]:
        pool, table = await self.ready()
        insert = f"""
            INSERT INTO {table} (
                task_id, queue_name, task_name, payload, available_at,
                max_attempts, visibility_timeout_seconds, retry_delay_seconds,
                retry_strategy, idempotency_key, fingerprint
            )
            VALUES ($1, $2, $3, $4, clock_timestamp() + $5 * INTERVAL '1 second',
                    $6, $7, $8, $9, $10, $11)
        """
        args = (
            job.task_id,
            job.queue,
            job.task_name,
            job.payload,
            job.delay,
            job.max_attempts,
            job.visibility_timeout,
            job.retry_delay,
            job.retry_strategy,
            job.idempotency_key,
            job.fingerprint,
        )
        if job.idempotency_key is None:
            await pool.execute(insert, *args)
            return job.task_id, True

        # Each statement under read committed sees the transaction that won the unique key.
        insert += (
            " ON CONFLICT (queue_name, task_name, idempotency_key) DO NOTHING RETURNING task_id"
        )
        async with pool.acquire() as conn, conn.transaction(isolation="read_committed"):
            for _ in range(2):
                if await conn.fetchval(insert, *args) is not None:
                    return job.task_id, True

                existing = await conn.fetchrow(
                    f"""
                    SELECT task_id, fingerprint FROM {table}
                    WHERE queue_name = $1 AND task_name = $2 AND idempotency_key = $3
                    """,
                    job.queue,
                    job.task_name,
                    job.idempotency_key,
                )
                if existing is None:
                    # Retention may delete the conflicting row between the insert and the read.
                    continue
                if existing["fingerprint"] != job.fingerprint:
                    raise TaskSubmissionConflictError(
                        "Idempotency key already used for a different job submission"
                    )
                return existing["task_id"], False

        raise RuntimeError(
            "The idempotency record expired during submission. Retry with the same key."
        )

    async def prune(self, older_than: int, limit: int) -> int:
        if older_than < 1 or limit < 1:
            raise ValueError("Retention age and batch size must be positive")
        pool, table = await self.ready()
        async with asyncio.timeout(_WORKER_IO_TIMEOUT):
            return await pool.fetchval(
                f"""
                WITH expired AS MATERIALIZED (
                    SELECT task_id FROM {table}
                    WHERE finished_at <= statement_timestamp() - $1 * INTERVAL '1 second'
                    ORDER BY finished_at, task_id
                    LIMIT $2
                ), deleted AS (
                    DELETE FROM {table} AS job USING expired
                    WHERE job.task_id = expired.task_id
                      AND job.finished_at <= statement_timestamp() - $1 * INTERVAL '1 second'
                    RETURNING 1
                )
                SELECT count(*) FROM deleted
                """,
                older_than,
                limit,
            )

    async def claim(self, queue: str) -> PostgresJobClaim | ExpiredPostgresJob | None:
        token = uuid4()
        failure = JobFailure.LEASE_EXPIRED
        sent = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(_WORKER_IO_TIMEOUT):
                pool, table = await self.ready()
                row = await pool.fetchrow(
                    f"""
                WITH candidate AS (
                    SELECT task_id, current_attempt >= max_attempts AS exhausted, cancel_requested,
                           {READY_AT} AS ready_at
                    FROM {table}
                    WHERE queue_name = $1 AND status IN ('queued', 'running')
                      AND {READY_AT} <= statement_timestamp()
                    ORDER BY {READY_AT}, created_at, task_id
                    LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE {table} AS job
                SET status = CASE WHEN candidate.cancel_requested THEN 'cancelled'
                                  WHEN candidate.exhausted THEN 'failed' ELSE 'queued' END,
                    claim_token = CASE WHEN NOT (candidate.exhausted OR candidate.cancel_requested)
                        THEN $2::uuid END,
                    locked_until = CASE WHEN NOT (candidate.exhausted OR candidate.cancel_requested)
                        THEN clock_timestamp() + visibility_timeout_seconds * INTERVAL '1 second' END,
                    finished_at = CASE WHEN candidate.exhausted OR candidate.cancel_requested
                        THEN clock_timestamp() END,
                    error_code = CASE WHEN candidate.exhausted AND NOT candidate.cancel_requested
                        THEN $3::text END,
                    error_message = CASE WHEN candidate.exhausted AND NOT candidate.cancel_requested
                        THEN $4::text END,
                    cancellable = FALSE, cancel_requested = FALSE
                FROM candidate WHERE job.task_id = candidate.task_id
                RETURNING job.task_id, job.task_name, job.current_attempt,
                          CASE WHEN job.status = 'queued' THEN job.payload END AS payload,
                          job.max_attempts, job.retry_delay_seconds, job.retry_strategy,
                          job.status, job.visibility_timeout_seconds,
                          EXTRACT(EPOCH FROM job.locked_until - clock_timestamp())::float8 AS remaining,
                          EXTRACT(EPOCH FROM clock_timestamp() - candidate.ready_at)::float8 AS ready_wait
                """,
                    queue,
                    token,
                    failure.value,
                    failure.summary,
                )
        except self._transient_errors as error:
            raise ConnectionError("PostgreSQL job claim could not be confirmed") from error

        if row is None:
            return None
        if row["status"] != "queued":
            return ExpiredPostgresJob(
                row["task_id"],
                row["task_name"],
                row["current_attempt"],
                failure if row["status"] == "failed" else None,
            )
        return PostgresJobClaim(
            row["task_id"],
            token,
            queue,
            row["payload"],
            row["max_attempts"],
            row["retry_delay_seconds"],
            row["retry_strategy"],
            row["visibility_timeout_seconds"],
            sent + row["remaining"],
            row["ready_wait"],
        )

    async def lease(self, claim: PostgresJobClaim, *, renew: bool = False) -> JobLease | None:
        sent = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(_WORKER_IO_TIMEOUT):
                pool, table = await self.ready()
                current = "task_id = $1 AND claim_token = $2 AND status IN ('queued', 'running')"
                projection = (
                    "EXTRACT(EPOCH FROM job.locked_until - clock_timestamp())::float8 AS remaining, "
                    "job.cancel_requested"
                )
                query = (
                    f"""
                    WITH owned AS MATERIALIZED (
                        SELECT task_id, locked_until FROM {table} WHERE {current} FOR UPDATE
                    )
                    UPDATE {table} AS job SET locked_until = GREATEST(owned.locked_until,
                        clock_timestamp() + job.visibility_timeout_seconds * INTERVAL '1 second')
                    FROM owned WHERE job.task_id = owned.task_id AND owned.locked_until > clock_timestamp()
                    RETURNING {projection}
                    """
                    if renew
                    else f"SELECT {projection} FROM {table} AS job "
                    f"WHERE {current} AND locked_until > clock_timestamp()"
                )
                row = await pool.fetchrow(query, claim.task_id, claim.token)
        except self._transient_errors as error:
            raise ConnectionError("PostgreSQL job ownership could not be confirmed") from error
        if row is None:
            return None
        return JobLease(sent + row["remaining"], row["cancel_requested"])

    async def _write(
        self,
        claim: PostgresJobClaim,
        state: str,
        changes: str,
        *values: Any,
        confirm_running: bool = False,
        returning: str = "current_attempt",
    ) -> Any:
        pool, table = await self.ready()
        transition_id = uuid4()
        # Materialize the locked row before checking its deadline against the database clock.
        query = f"""
            WITH owned AS MATERIALIZED (
                SELECT task_id, locked_until FROM {table}
                WHERE task_id = $1 AND claim_token = $2 AND status = $3
                FOR UPDATE
            )
            UPDATE {table} AS job SET last_transition_id = $4, {changes}
            FROM owned
            WHERE job.task_id = owned.task_id AND owned.locked_until > clock_timestamp()
            RETURNING job.{returning}
        """
        for attempt in range(2):
            try:
                async with asyncio.timeout(_WORKER_IO_TIMEOUT):
                    updated = await pool.fetchval(
                        query, claim.task_id, claim.token, state, transition_id, *values
                    )
            except self._transient_errors as error:
                write_error = error
            else:
                if attempt == 0 or updated is not None:
                    return updated
                write_error = None

            # An empty retry can mean the first write committed after its confirmation read.
            confirmation = "task_id = $1 AND last_transition_id = $2"
            if confirm_running:
                confirmation += " AND status = 'running' AND locked_until > clock_timestamp()"
            async with asyncio.timeout(_WORKER_IO_TIMEOUT):
                committed = await pool.fetchval(
                    f"SELECT {returning} FROM {table} WHERE {confirmation}",
                    claim.task_id,
                    transition_id,
                )
            if committed is not None:
                return committed
            if attempt and write_error is not None:
                raise write_error
        return None

    async def start(self, claim: PostgresJobClaim, *, cancellable: bool = False) -> int | None:
        return await self._write(
            claim,
            "queued",
            "status = 'running', current_attempt = current_attempt + 1, "
            "cancellable = $5, progress_percent = NULL",
            cancellable,
            confirm_running=True,
        )

    async def reschedule(
        self, claim: PostgresJobClaim, delay: int, *, before_start: bool = False
    ) -> str | None:
        return await self._write(
            claim,
            "queued" if before_start else "running",
            """
            status = CASE WHEN job.cancel_requested THEN 'cancelled' ELSE 'queued' END,
            finished_at = CASE WHEN job.cancel_requested THEN clock_timestamp() END,
            claim_token = NULL, locked_until = NULL, cancellable = FALSE, cancel_requested = FALSE,
            available_at = CASE WHEN job.cancel_requested THEN job.available_at
                ELSE clock_timestamp() + $5 * INTERVAL '1 second' END
            """,
            delay,
            returning="status",
        )

    async def finish(
        self,
        claim: PostgresJobClaim,
        *,
        result: bytes | None = None,
        failure: JobFailure | None = None,
        before_start: bool = False,
    ) -> str | None:
        return await self._write(
            claim,
            "queued" if before_start else "running",
            """
            status = CASE WHEN job.cancel_requested THEN 'cancelled' ELSE $5::text END,
            result = CASE WHEN NOT job.cancel_requested THEN $6::bytea END,
            error_code = CASE WHEN NOT job.cancel_requested THEN $7::text END,
            error_message = CASE WHEN NOT job.cancel_requested THEN $8::text END,
            claim_token = NULL, locked_until = NULL, cancellable = FALSE, cancel_requested = FALSE,
            finished_at = clock_timestamp()
            """,
            "failed" if failure is not None else "succeeded",
            result,
            failure.value if failure is not None else None,
            failure.summary if failure is not None else None,
            returning="status",
        )


def postgres_job_store(driver: BaseDriver) -> PostgresJobStore | None:
    store = getattr(driver, "_job_store", None)
    return store if isinstance(store, PostgresJobStore) else None
