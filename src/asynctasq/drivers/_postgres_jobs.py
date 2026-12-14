"""PostgreSQL schema and atomic transitions for opt-in durable jobs."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from ._sql import validate_table_name

if TYPE_CHECKING:
    from asyncpg import Connection, Pool, Record
    from asyncpg.pool import PoolConnectionProxy

    from .base_driver import BaseDriver
    from .postgres_driver import PostgresDriver
    from .retry_utils import RetryStrategy

_PREVIOUS_SCHEMA_VERSION = "asynctasq durable jobs v1"
_SCHEMA_VERSION = "asynctasq durable jobs v2"
_READY_AT = "GREATEST(available_at, locked_until)"
_WORKER_IO_TIMEOUT = 5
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


@dataclass(frozen=True, slots=True)
class PostgresJobSubmission:
    task_id: UUID
    queue: str
    task_name: str
    payload: bytes
    delay: int
    visibility_timeout: int
    max_attempts: int
    retry_delay: int
    retry_strategy: RetryStrategy
    idempotency_key: str | None = None
    fingerprint: bytes | None = None


@dataclass(frozen=True, slots=True)
class PostgresJobClaim:
    task_id: UUID
    token: UUID
    queue: str
    payload: bytes
    max_attempts: int
    retry_delay: int
    retry_strategy: RetryStrategy


@dataclass(frozen=True, slots=True)
class ExpiredPostgresJob:
    task_id: UUID
    task_name: str
    attempts: int


class PostgresJobSchemaError(RuntimeError):
    """The configured durable table is unavailable or incompatible."""


class PostgresJobSchema:
    def __init__(self, table: str, queue_table: str, dead_letter_table: str) -> None:
        self.table = validate_table_name(table).lower()
        if self.table in (queue_table.lower(), dead_letter_table.lower()):
            raise PostgresJobSchemaError(
                "The PostgreSQL durable table must be separate from queue-only tables"
            )
        self.relation = f'"{self.table}"'

    @staticmethod
    def _statements(relation: str, version: str | None) -> list[tuple[str, str]]:
        if version == _SCHEMA_VERSION:
            return []
        statements = []
        if version is None:
            statements.append(
                (
                    f"Create durable job table {relation}",
                    f"""
                CREATE TABLE {relation} (
                    task_id UUID PRIMARY KEY,
                    queue_name TEXT NOT NULL,
                    task_name TEXT NOT NULL,
                    payload BYTEA NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
                    available_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    claim_token UUID,
                    locked_until TIMESTAMPTZ,
                    last_transition_id UUID,
                    current_attempt INTEGER NOT NULL DEFAULT 0 CHECK (current_attempt >= 0),
                    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
                    visibility_timeout_seconds INTEGER NOT NULL CHECK (visibility_timeout_seconds > 0),
                    retry_delay_seconds INTEGER NOT NULL CHECK (retry_delay_seconds >= 0),
                    retry_strategy TEXT NOT NULL CHECK (retry_strategy IN ('fixed', 'exponential')),
                    result BYTEA,
                    error_code TEXT,
                    error_message TEXT,
                    finished_at TIMESTAMPTZ,
                    idempotency_key TEXT,
                    fingerprint BYTEA,
                    UNIQUE (queue_name, task_name, idempotency_key),
                    CHECK ((claim_token IS NULL) = (locked_until IS NULL)),
                    CHECK ((finished_at IS NOT NULL) = (status IN ('succeeded', 'failed'))),
                    CHECK ((result IS NOT NULL) = (status = 'succeeded')),
                    CHECK ((error_code IS NOT NULL) = (status = 'failed')),
                    CHECK ((idempotency_key IS NULL) = (fingerprint IS NULL)),
                    CHECK (current_attempt <= max_attempts)
                )
                """,
                )
            )
        statements.extend(
            [
                (
                    f"Index claimable jobs in {relation}",
                    f"""
                CREATE INDEX ON {relation} (queue_name, ({_READY_AT}), created_at, task_id)
                WHERE status IN ('queued', 'running')
                """,
                ),
                (
                    f"Index finished jobs in {relation}",
                    f"""
                CREATE INDEX ON {relation} (finished_at, task_id)
                WHERE status IN ('succeeded', 'failed')
                """,
                ),
                (
                    f"Record schema version for {relation}",
                    f"COMMENT ON TABLE {relation} IS '{_SCHEMA_VERSION}'",
                ),
            ]
        )
        return statements

    async def _qualified_relation(self, conn: Connection | PoolConnectionProxy) -> str:
        schema = await conn.fetchval("SELECT pg_catalog.quote_ident(pg_catalog.current_schema())")
        if schema is None:
            raise PostgresJobSchemaError("Select a PostgreSQL schema for durable jobs")
        return f"{schema}.{self.relation}"

    @staticmethod
    async def _version(conn: Connection | PoolConnectionProxy, relation: str) -> str | None:
        row = await conn.fetchrow(
            """
            SELECT c.relkind, pg_catalog.obj_description(c.oid, 'pg_class') AS version
            FROM pg_catalog.pg_class AS c
            WHERE c.oid = pg_catalog.to_regclass($1)
            """,
            relation,
        )
        if row is None:
            return None
        if row["relkind"] != b"r" or row["version"] not in (
            _PREVIOUS_SCHEMA_VERSION,
            _SCHEMA_VERSION,
        ):
            raise PostgresJobSchemaError(
                f"PostgreSQL table {relation} has an incompatible durable job schema"
            )
        return row["version"]

    async def current_relation(self, conn: Connection | PoolConnectionProxy) -> str | None:
        relation = await self._qualified_relation(conn)
        return relation if await self._version(conn, relation) == _SCHEMA_VERSION else None

    async def plan(self, conn: Connection) -> list[tuple[str, str]]:
        relation = await self._qualified_relation(conn)
        return self._statements(relation, await self._version(conn, relation))

    async def migrate(self, conn: Connection | PoolConnectionProxy) -> None:
        async with conn.transaction(isolation="read_committed"):
            relation = await self._qualified_relation(conn)
            await conn.execute(
                "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended($1, 0))",
                relation,
            )
            await conn.execute("SET LOCAL search_path TO pg_catalog, pg_temp")
            for _, statement in self._statements(relation, await self._version(conn, relation)):
                await conn.execute(statement)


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
                   created_at, available_at, finished_at, error_code, error_message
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
                    raise ValueError("Idempotency key already used for a different job submission")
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
                    WHERE status IN ('succeeded', 'failed')
                      AND finished_at <= statement_timestamp() - $1 * INTERVAL '1 second'
                    ORDER BY finished_at, task_id
                    LIMIT $2
                ), deleted AS (
                    DELETE FROM {table} AS job USING expired
                    WHERE job.task_id = expired.task_id AND job.status IN ('succeeded', 'failed')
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
        try:
            async with asyncio.timeout(_WORKER_IO_TIMEOUT):
                pool, table = await self.ready()
                row = await pool.fetchrow(
                    f"""
                WITH candidate AS (
                    SELECT task_id, current_attempt >= max_attempts AS exhausted
                    FROM {table}
                    WHERE queue_name = $1 AND status IN ('queued', 'running')
                      AND {_READY_AT} <= statement_timestamp()
                    ORDER BY {_READY_AT}, created_at, task_id
                    LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE {table} AS job
                SET status = CASE WHEN candidate.exhausted THEN 'failed' ELSE 'queued' END,
                    claim_token = CASE WHEN candidate.exhausted THEN NULL ELSE $2::uuid END,
                    locked_until = CASE WHEN candidate.exhausted THEN NULL
                        ELSE clock_timestamp() + visibility_timeout_seconds * INTERVAL '1 second' END,
                    finished_at = CASE WHEN candidate.exhausted THEN clock_timestamp() END,
                    error_code = CASE WHEN candidate.exhausted THEN $3::text END,
                    error_message = CASE WHEN candidate.exhausted THEN $4::text END
                FROM candidate WHERE job.task_id = candidate.task_id
                RETURNING job.task_id, job.task_name, job.current_attempt,
                          CASE WHEN NOT candidate.exhausted THEN job.payload END AS payload,
                          job.max_attempts, job.retry_delay_seconds, job.retry_strategy,
                          candidate.exhausted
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
        if row["exhausted"]:
            return ExpiredPostgresJob(row["task_id"], row["task_name"], row["current_attempt"])
        return PostgresJobClaim(
            row["task_id"],
            token,
            queue,
            row["payload"],
            row["max_attempts"],
            row["retry_delay_seconds"],
            row["retry_strategy"],
        )

    async def _write(
        self,
        claim: PostgresJobClaim,
        state: str,
        changes: str,
        *values: Any,
        confirm_running: bool = False,
    ) -> int | None:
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
            RETURNING job.current_attempt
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
                    f"SELECT current_attempt FROM {table} WHERE {confirmation}",
                    claim.task_id,
                    transition_id,
                )
            if committed is not None:
                return committed
            if attempt and write_error is not None:
                raise write_error
        return None

    async def start(self, claim: PostgresJobClaim) -> int | None:
        return await self._write(
            claim,
            "queued",
            "status = 'running', current_attempt = current_attempt + 1",
            confirm_running=True,
        )

    async def reschedule(
        self, claim: PostgresJobClaim, delay: int, *, before_start: bool = False
    ) -> bool:
        return (
            await self._write(
                claim,
                "queued" if before_start else "running",
                """
                status = 'queued', claim_token = NULL, locked_until = NULL,
                available_at = clock_timestamp() + $5 * INTERVAL '1 second'
                """,
                delay,
            )
            is not None
        )

    async def finish(
        self,
        claim: PostgresJobClaim,
        *,
        result: bytes | None = None,
        failure: JobFailure | None = None,
        before_start: bool = False,
    ) -> bool:
        return (
            await self._write(
                claim,
                "queued" if before_start else "running",
                """
                status = $5, result = $6, error_code = $7, error_message = $8,
                claim_token = NULL, locked_until = NULL,
                finished_at = clock_timestamp()
                """,
                "failed" if failure is not None else "succeeded",
                result,
                failure.value if failure is not None else None,
                failure.summary if failure is not None else None,
            )
            is not None
        )


def postgres_job_store(driver: BaseDriver) -> PostgresJobStore | None:
    store = getattr(driver, "_job_store", None)
    return store if isinstance(store, PostgresJobStore) else None
