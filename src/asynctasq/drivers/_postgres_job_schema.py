"""Versioned PostgreSQL schema for durable jobs and worker health."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

from ._sql import validate_table_name

if TYPE_CHECKING:
    from asyncpg import Connection
    from asyncpg.pool import PoolConnectionProxy

READY_AT = "GREATEST(available_at, locked_until)"
_V1 = "asynctasq durable jobs v1"
_V2 = "asynctasq durable jobs v2"
_VERSION = "asynctasq durable jobs v3"
_STATES = "'queued', 'running', 'succeeded', 'failed', 'cancelled'"
_FINISHED = "'succeeded', 'failed', 'cancelled'"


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
        suffix = sha256(self.table.encode()).hexdigest()[:24]
        self.worker_table = f"_asynctasq_workers_{suffix}"

    def workers_relation(self, jobs: str) -> str:
        return f'{jobs.rsplit(".", 1)[0]}."{self.worker_table}"'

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
        if row["relkind"] != b"r" or row["version"] not in (_V1, _V2, _VERSION):
            raise PostgresJobSchemaError(
                f"PostgreSQL table {relation} has an incompatible durable job schema"
            )
        return row["version"]

    async def current_relation(self, conn: Connection | PoolConnectionProxy) -> str | None:
        relation = await self._qualified_relation(conn)
        return relation if await self._version(conn, relation) == _VERSION else None

    @staticmethod
    def _create_jobs(relation: str) -> str:
        return f"""
            CREATE TABLE {relation} (
                task_id UUID PRIMARY KEY,
                queue_name TEXT NOT NULL,
                task_name TEXT NOT NULL,
                payload BYTEA NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ({_STATES})),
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
                cancellable BOOLEAN NOT NULL DEFAULT FALSE,
                cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
                UNIQUE (queue_name, task_name, idempotency_key),
                CHECK ((claim_token IS NULL) = (locked_until IS NULL)),
                CHECK ((finished_at IS NOT NULL) = (status IN ({_FINISHED}))),
                CHECK ((result IS NOT NULL) = (status = 'succeeded')),
                CHECK ((error_code IS NOT NULL) = (status = 'failed')),
                CHECK ((idempotency_key IS NULL) = (fingerprint IS NULL)),
                CHECK (current_attempt <= max_attempts),
                CHECK (NOT cancel_requested OR (cancellable AND status = 'running'))
            )
        """

    @staticmethod
    async def _add_cancellation(conn: Connection | PoolConnectionProxy, relation: str) -> str:
        # PostgreSQL chose and may have truncated the names of these two v2.1 constraints.
        checks = await conn.fetch(
            """
            SELECT pg_catalog.quote_ident(c.conname) AS name
            FROM pg_catalog.pg_constraint AS c
            JOIN pg_catalog.pg_attribute AS s ON s.attrelid = c.conrelid AND s.attname = 'status'
            JOIN pg_catalog.pg_attribute AS f ON f.attrelid = c.conrelid AND f.attname = 'finished_at'
            WHERE c.conrelid = pg_catalog.to_regclass($1) AND c.contype = 'c'
              AND c.conkey @> ARRAY[s.attnum] AND c.conkey <@ ARRAY[s.attnum, f.attnum]
            """,
            relation,
        )
        if len(checks) != 2:
            raise PostgresJobSchemaError(f"Unexpected lifecycle constraints on {relation}")
        drop = ", ".join(f"DROP CONSTRAINT {row['name']}" for row in checks)
        return f"""
            ALTER TABLE {relation} {drop},
                ADD COLUMN cancellable BOOLEAN NOT NULL DEFAULT FALSE,
                ADD COLUMN cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
                ADD CHECK (status IN ({_STATES})),
                ADD CHECK ((finished_at IS NOT NULL) = (status IN ({_FINISHED}))),
                ADD CHECK (NOT cancel_requested OR (cancellable AND status = 'running'))
        """

    @staticmethod
    async def _legacy_indexes(
        conn: Connection | PoolConnectionProxy, relation: str, version: str
    ) -> list[tuple[str, str]]:
        # Only replace indexes with the definitions shipped by the earlier migrations.
        definitions = [
            "(finished_at, task_id) WHERE (status = ANY (ARRAY['succeeded'::text, 'failed'::text]))"
        ]
        if version == _V1:
            definitions.append(
                "(queue_name, available_at, created_at, task_id) "
                "WHERE (status = ANY (ARRAY['queued'::text, 'running'::text]))"
            )
        names = await conn.fetch(
            """
            SELECT pg_catalog.format('%I.%I', ns.nspname, idx.relname) AS name
            FROM pg_catalog.pg_index AS i
            JOIN pg_catalog.pg_class AS idx ON idx.oid = i.indexrelid
            JOIN pg_catalog.pg_namespace AS ns ON ns.oid = idx.relnamespace
            WHERE i.indrelid = pg_catalog.to_regclass($1) AND NOT i.indisunique
              AND NOT i.indisclustered AND idx.reltablespace = 0 AND idx.reloptions IS NULL
              AND idx.relname ~ '_(finished_at_task_id|queue_name_available_at.*)_idx[0-9]*$'
              AND pg_catalog.obj_description(idx.oid, 'pg_class') IS NULL
              AND pg_catalog.substring(pg_catalog.pg_get_indexdef(idx.oid), ' USING btree (.*)$')
                  = ANY($2::text[])
            """,
            relation,
            definitions,
        )
        return [
            (f"Replace obsolete index {row['name']}", f"DROP INDEX {row['name']}") for row in names
        ]

    async def _statements(
        self, conn: Connection | PoolConnectionProxy, relation: str
    ) -> list[tuple[str, str]]:
        version = await self._version(conn, relation)
        if version == _VERSION:
            return []
        if version is None:
            statements = [(f"Create durable job table {relation}", self._create_jobs(relation))]
        else:
            statements = [
                (
                    f"Add durable cancellation to {relation}",
                    await self._add_cancellation(conn, relation),
                ),
                *await self._legacy_indexes(conn, relation, version),
            ]
        if version != _V2:
            statements.append(
                (
                    f"Index claimable jobs in {relation}",
                    f"""
                    CREATE INDEX ON {relation} (queue_name, ({READY_AT}), created_at, task_id)
                    WHERE status IN ('queued', 'running')
                    """,
                )
            )
        workers = self.workers_relation(relation)
        return [
            *statements,
            (
                f"Index retained outcomes in {relation}",
                f"CREATE INDEX ON {relation} (finished_at, task_id) WHERE finished_at IS NOT NULL",
            ),
            (
                f"Index retained outcomes per queue in {relation}",
                f"CREATE INDEX ON {relation} (queue_name, finished_at, task_id) WHERE finished_at IS NOT NULL",
            ),
            (
                f"Create worker health table {workers}",
                f"""
                CREATE TABLE {workers} (
                    session_id UUID PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    queues TEXT[] NOT NULL,
                    active_tasks INTEGER NOT NULL,
                    concurrency INTEGER NOT NULL,
                    tasks_processed BIGINT NOT NULL,
                    started_at TIMESTAMPTZ NOT NULL,
                    last_heartbeat TIMESTAMPTZ NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL,
                    draining BOOLEAN NOT NULL
                )
                """,
            ),
            (
                f"Index live workers in {workers}",
                f"CREATE INDEX ON {workers} (expires_at, session_id)",
            ),
            (
                f"Record schema version for {relation}",
                f"COMMENT ON TABLE {relation} IS '{_VERSION}'",
            ),
        ]

    async def plan(self, conn: Connection) -> list[tuple[str, str]]:
        return await self._statements(conn, await self._qualified_relation(conn))

    async def migrate(self, conn: Connection | PoolConnectionProxy) -> None:
        async with conn.transaction(isolation="read_committed"):
            relation = await self._qualified_relation(conn)
            await conn.execute(
                "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended($1, 0))",
                relation,
            )
            await conn.execute("SET LOCAL search_path TO pg_catalog, pg_temp")
            for _, statement in await self._statements(conn, relation):
                await conn.execute(statement)
