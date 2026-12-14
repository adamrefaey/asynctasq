"""Expiring PostgreSQL worker observations, independent of delivery ownership."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from ._postgres_jobs import PostgresJobStore

_IO_TIMEOUT = 2
_PRUNE_BATCH = 64
MAX_WORKERS = 1000


class PostgresWorkerHealth:
    def __init__(self, jobs: PostgresJobStore) -> None:
        self._jobs = jobs

    async def heartbeat(
        self,
        session_id: UUID,
        *,
        worker_id: str,
        queues: list[str],
        active: int,
        concurrency: int,
        processed: int,
        draining: bool,
        lifetime: float,
    ) -> None:
        async with asyncio.timeout(_IO_TIMEOUT):
            pool, jobs = await self._jobs.ready()
            table = self._jobs.schema.workers_relation(jobs)
            await pool.execute(
                f"""
                WITH stale AS MATERIALIZED (
                    SELECT session_id FROM {table}
                    WHERE expires_at <= statement_timestamp() AND session_id <> $1
                    ORDER BY expires_at, session_id LIMIT $9 FOR UPDATE SKIP LOCKED
                ), removed AS (
                    DELETE FROM {table} AS worker USING stale
                    WHERE worker.session_id = stale.session_id
                      AND worker.expires_at <= statement_timestamp()
                )
                INSERT INTO {table} (session_id, worker_id, queues, active_tasks, concurrency,
                    tasks_processed, started_at, last_heartbeat, expires_at, draining)
                VALUES ($1, $2, $3, $4, $5, $6, statement_timestamp(), statement_timestamp(),
                    statement_timestamp() + $8 * INTERVAL '1 second', $7)
                ON CONFLICT (session_id) DO UPDATE SET active_tasks = excluded.active_tasks,
                    tasks_processed = excluded.tasks_processed, last_heartbeat = excluded.last_heartbeat,
                    expires_at = excluded.expires_at, draining = excluded.draining
                """,
                session_id,
                worker_id,
                queues,
                active,
                concurrency,
                processed,
                draining,
                lifetime,
                _PRUNE_BATCH,
            )

    async def forget(self, session_id: UUID) -> None:
        async with asyncio.timeout(_IO_TIMEOUT):
            pool, jobs = await self._jobs.ready()
            table = self._jobs.schema.workers_relation(jobs)
            await pool.execute(f"DELETE FROM {table} WHERE session_id = $1", session_id)

    async def list(self, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= MAX_WORKERS:
            raise ValueError(f"Worker limit must be between 1 and {MAX_WORKERS}")
        async with asyncio.timeout(_IO_TIMEOUT):
            pool, jobs = await self._jobs.ready()
            table = self._jobs.schema.workers_relation(jobs)
            rows = await pool.fetch(
                f"""
                SELECT session_id::text, worker_id, queues, active_tasks, tasks_processed,
                       last_heartbeat, expires_at,
                       CASE WHEN draining THEN 'draining' WHEN active_tasks > 0 THEN 'active'
                            ELSE 'idle' END AS status,
                       EXTRACT(EPOCH FROM (statement_timestamp() - started_at))::bigint AS uptime_seconds,
                       100.0::float8 * active_tasks / concurrency AS load_percentage
                FROM {table} WHERE expires_at > statement_timestamp()
                ORDER BY expires_at DESC, session_id DESC LIMIT $1
                """,
                limit,
            )
        return [dict(row) for row in rows]
