"""Exercise durable PostgreSQL transitions through real producers and workers."""

import argparse
import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from multiprocessing import get_context
import os
from uuid import UUID, uuid4

import asyncpg
from asyncpg.transaction import Transaction
from pydantic import SecretStr
import pytest
import pytest_asyncio

from asynctasq import TaskCancellation, get_task_context, report_progress
from asynctasq.cli.commands.migrate import MigrationError, run_migrate
from asynctasq.cli.commands.tasks import run_tasks
from asynctasq.cli.parser import create_parser
from asynctasq.config import Config, PostgresConfig
from asynctasq.core.dispatcher import Dispatcher, cleanup
from asynctasq.core.driver_factory import DriverFactory
from asynctasq.core.postgres_results import (
    JobEventCursorExpiredError,
    PostgresResultClient,
    TaskFailedError,
    TaskNotFoundError,
    TaskResultDecodeError,
    TaskResultTimeoutError,
    TaskStatus,
)
from asynctasq.core.worker import Worker
from asynctasq.drivers._postgres_job_schema import EVENT_RETENTION
from asynctasq.drivers._postgres_jobs import (
    MAX_RESULT_BYTES,
    JobFailure,
    PostgresJobClaim,
    PostgresJobStore,
    postgres_job_store,
)
from asynctasq.drivers.postgres_driver import PostgresDriver
from asynctasq.serializers import MsgspecSerializer
from asynctasq.tasks import AsyncProcessTask, AsyncTask, SyncProcessTask, SyncTask, task

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
_WORKER_CRASH = 72


class _DurableTask(AsyncTask):
    fail_first: bool
    large_result: bool
    return_attempt: bool
    options: dict[str, str | set[str]]

    async def execute(self):
        if self.fail_first and self.current_attempt == 1:
            raise ValueError("retry me")
        if self.large_result:
            return b"x" * MAX_RESULT_BYTES
        return self.current_attempt if self.return_attempt else None


class _ThreadResult(SyncTask):
    def execute(self) -> str:
        return "class thread"


class _ProcessResult(SyncProcessTask):
    def execute(self) -> str:
        return "class process"


class _AsyncProcessResult(AsyncProcessTask):
    async def execute(self) -> str:
        return "class async process"


@task
async def _async_result() -> str:
    return "decorated async"


@task
def _thread_result() -> str:
    return "decorated thread"


@task(process=True)
def _process_result() -> str:
    return "decorated process"


@task(process=True)
async def _async_process_result() -> str:
    return "decorated async process"


def _task(
    *, fail_first: bool = False, large_result: bool = False, return_attempt: bool = True
) -> _DurableTask:
    return (
        _DurableTask(
            fail_first=fail_first, large_result=large_result, return_attempt=return_attempt
        )
        .max_attempts(3)
        .retry_after(0)
    )


class _CrashingStore(PostgresJobStore):
    def __init__(self, driver: PostgresDriver, table: str, crash_at: str) -> None:
        super().__init__(driver, table)
        self.crash_at = crash_at

    async def start(self, claim: PostgresJobClaim, *, cancellable: bool = False) -> int | None:
        if self.crash_at == "before_start":
            os._exit(_WORKER_CRASH)
        attempt = await super().start(claim, cancellable=cancellable)
        if attempt is not None and self.crash_at == "after_start":
            os._exit(_WORKER_CRASH)
        return attempt

    async def reschedule(
        self, claim: PostgresJobClaim, delay: int, *, before_start: bool = False
    ) -> str | None:
        settled = await super().reschedule(claim, delay, before_start=before_start)
        if settled and not before_start and self.crash_at == "after_retry":
            os._exit(_WORKER_CRASH)
        return settled

    async def finish(
        self,
        claim: PostgresJobClaim,
        *,
        result: bytes | None = None,
        failure: JobFailure | None = None,
        before_start: bool = False,
    ) -> str | None:
        if self.crash_at == "before_finish":
            os._exit(_WORKER_CRASH)
        settled = await super().finish(
            claim, result=result, failure=failure, before_start=before_start
        )
        if settled and self.crash_at == "after_finish":
            os._exit(_WORKER_CRASH)
        return settled


def _crashing_worker(dsn: str, table: str, crash_at: str) -> None:
    config = Config(
        driver="postgres",
        postgres=PostgresConfig(dsn=dsn, durable_table=table, min_pool_size=1, max_pool_size=2),
    )
    driver = DriverFactory.create("postgres", config)
    driver._job_store = _CrashingStore(driver, table, crash_at)
    asyncio.run(
        Worker(driver, concurrency=1, max_tasks=1, config=config).start(handle_signals=False)
    )


@dataclass
class _Database:
    config: Config
    driver: PostgresDriver
    db: asyncpg.Connection
    table: str

    @property
    def store(self) -> PostgresJobStore:
        store = postgres_job_store(self.driver)
        assert store is not None
        return store

    async def job(self, task_id: str) -> asyncpg.Record:
        row = await self.db.fetchrow(
            f"SELECT * FROM {self.table} WHERE task_id = $1", UUID(task_id)
        )
        assert row is not None
        return row

    async def expire(self, task_id: str) -> None:
        updated = await self.db.execute(
            f"""
            UPDATE {self.table} SET locked_until = clock_timestamp() - INTERVAL '1 second'
            WHERE task_id = $1 AND locked_until > clock_timestamp()
            """,
            UUID(task_id),
        )
        assert updated == "UPDATE 1"

    async def run_worker(self) -> None:
        driver = DriverFactory.create("postgres", self.config)
        worker = Worker(driver, concurrency=1, max_tasks=1, config=self.config)
        await asyncio.wait_for(worker.start(handle_signals=False), 10)

    async def crash_worker(self, crash_at: str) -> None:
        process = get_context("spawn").Process(
            target=_crashing_worker, args=(self.driver.dsn, self.table, crash_at)
        )
        process.start()
        try:
            await asyncio.to_thread(process.join, 15)
            assert process.exitcode == _WORKER_CRASH, f"Worker did not reach {crash_at}"
        finally:
            if process.is_alive():
                process.kill()
                await asyncio.to_thread(process.join)
            process.close()


@pytest_asyncio.fixture
async def database() -> AsyncIterator[_Database]:
    table = f"durable_test_{uuid4().hex}"
    dsn = os.getenv("ASYNCTASQ_POSTGRES_DSN", "postgresql://test:test@localhost:5432/test_db")
    config = Config(
        driver="postgres",
        postgres=PostgresConfig(
            dsn=dsn,
            durable_table=table,
            queue_table=f"{table}_legacy",
            dead_letter_table=f"{table}_dead",
            min_pool_size=1,
            max_pool_size=4,
        ),
    )
    driver = DriverFactory.create("postgres", config)
    db = await asyncpg.connect(dsn)
    try:
        yield _Database(config, driver, db, table)
    finally:
        await driver.disconnect()
        store = postgres_job_store(driver)
        assert store is not None
        schema = store.schema
        await db.execute(
            f"DROP TABLE IF EXISTS {schema.event_table}, {table}, {schema.worker_table}"
        )
        await db.execute(f"DROP FUNCTION IF EXISTS {schema.event_function}()")
        await db.close()


@pytest_asyncio.fixture
async def durable(database: _Database) -> _Database:
    await database.driver.init_schema()
    return database


async def test_durable_migration_is_explicit_and_safe_to_rerun(database: _Database) -> None:
    dispatcher = Dispatcher(database.driver, config=database.config)
    with pytest.raises(RuntimeError, match="durable table .* is missing"):
        await dispatcher.dispatch(_task())

    await run_migrate(argparse.Namespace(dry_run=True), database.config)
    assert await database.db.fetchval("SELECT to_regclass($1)", database.table) is None

    await asyncio.gather(
        run_migrate(argparse.Namespace(), database.config), database.driver.init_schema()
    )
    task_id = await dispatcher.dispatch(_task())
    await run_migrate(argparse.Namespace(force=True), database.config)
    assert (await database.job(task_id))["status"] == "queued"
    assert await database.db.fetchval("SELECT to_regclass($1)", database.driver.queue_table) is None


async def test_migration_rejects_an_existing_unversioned_table(database: _Database) -> None:
    await database.db.execute(f"CREATE TABLE {database.table} (id INTEGER)")
    with pytest.raises(MigrationError, match="incompatible durable job schema"):
        await run_migrate(argparse.Namespace(), database.config)
    assert (
        await database.db.fetchval(
            "SELECT pg_catalog.obj_description(to_regclass($1), 'pg_class')", database.table
        )
        is None
    )


@pytest.mark.parametrize("version", [1, 2, 3])
async def test_durable_schema_upgrades_existing_results_and_keys(
    durable: _Database, version: int
) -> None:
    dispatcher = Dispatcher(durable.driver, config=durable.config)
    task_id = await dispatcher.dispatch(_task(), idempotency_key="before-index-upgrade")
    await durable.run_worker()
    await durable.driver.disconnect()
    await durable.db.execute(f"DROP FUNCTION {durable.store.schema.event_function}() CASCADE")
    await durable.db.execute(f"DROP TABLE {durable.store.schema.event_table}")
    await durable.db.execute(f"ALTER TABLE {durable.table} DROP COLUMN progress_percent")
    await durable.db.execute(
        f"COMMENT ON TABLE {durable.table} IS 'asynctasq durable jobs v{version}'"
    )
    if version < 3:
        await durable.db.execute(
            f"ALTER TABLE {durable.table} DROP COLUMN cancellable, DROP COLUMN cancel_requested"
        )
        await durable.db.execute(f"DROP TABLE {durable.store.schema.worker_table}")
        # Reproduce the old indexes while preserving the rows.
        indexes = await durable.db.fetch(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = $1", durable.table
        )
        for index in indexes:
            definition = index["indexdef"]
            if "finished_at" in definition or (version == 1 and "GREATEST" in definition):
                await durable.db.execute(f'DROP INDEX "{index["indexname"]}"')
        if version == 1:
            await durable.db.execute(
                f"""
                CREATE INDEX ON {durable.table} (queue_name, available_at, created_at, task_id)
                WHERE status IN ('queued', 'running')
                """
            )
        await durable.db.execute(
            f"""
            CREATE INDEX ON {durable.table} (finished_at, task_id)
            WHERE status IN ('succeeded', 'failed')
            """
        )
    await durable.db.execute(
        f"""
        CREATE INDEX "custom_{durable.table[:40]}" ON {durable.table} (finished_at, task_id)
        WHERE status IN ('succeeded', 'failed')
        """
    )

    with pytest.raises(RuntimeError, match="needs migration"):
        await dispatcher.dispatch(_task())
    await run_migrate(argparse.Namespace(dry_run=True), durable.config)
    await asyncio.gather(durable.driver.init_schema(), durable.driver.init_schema())
    assert await dispatcher.dispatch(_task(), idempotency_key="before-index-upgrade") == task_id
    async with PostgresResultClient(durable.config) as reader:
        assert await reader.handle(task_id).result(timeout=2) == 1
        history = await reader.read_events(task_id)
        assert history.complete and not history.events
    with pytest.raises(asyncpg.CheckViolationError):
        await durable.db.execute(f"UPDATE {durable.table} SET progress_percent = 101")
    definitions = await durable.db.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = $1", durable.table
    )
    index_defs = [
        index["indexdef"] for index in definitions if not index["indexname"].startswith("custom_")
    ]
    assert len([definition for definition in index_defs if "GREATEST" in definition]) == 1
    assert (
        len([definition for definition in index_defs if "finished_at IS NOT NULL" in definition])
        == 2
    )
    assert not any("available_at, created_at" in definition for definition in index_defs)
    assert [
        index["indexname"] for index in definitions if index["indexname"].startswith("custom_")
    ] == [f"custom_{durable.table[:40]}"]


async def test_durable_migration_and_reads_use_the_current_schema(durable: _Database) -> None:
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
    schema = f"other_{uuid4().hex}"
    await durable.db.execute(f"CREATE SCHEMA {schema}")
    separator = "&" if "?" in durable.driver.dsn else "?"
    scoped = PostgresDriver(
        dsn=f"{durable.driver.dsn}{separator}search_path={schema},public",
        durable_table=durable.table,
        min_pool_size=1,
        max_pool_size=1,
    )
    try:
        await scoped.init_schema()
        store = postgres_job_store(scoped)
        assert store is not None
        assert await store.inspect(UUID(task_id)) is None
        assert (await durable.job(task_id))["status"] == "queued"
    finally:
        await scoped.disconnect()
        await durable.db.execute(f"DROP SCHEMA {schema} CASCADE")


async def test_concurrent_clients_verify_the_schema_once_per_pool(
    durable: _Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema_type = type(durable.store.schema)
    current_relation = schema_type.current_relation
    checks = 0

    async def count_check(schema, conn):
        nonlocal checks
        checks += 1
        return await current_relation(schema, conn)

    monkeypatch.setattr(schema_type, "current_relation", count_check)
    await asyncio.gather(*(durable.store.ready() for _ in range(8)))
    assert checks == 1

    await durable.driver.disconnect()
    await asyncio.gather(*(durable.store.ready() for _ in range(8)))
    assert checks == 2


async def test_prune_deletes_only_expired_terminal_jobs_and_releases_keys(
    durable: _Database, capsys: pytest.CaptureFixture[str]
) -> None:
    async with PostgresResultClient(durable.config) as client:
        old = await client.submit(_task(), queue="old", idempotency_key="report")
        failed = await client.submit(_task(), queue="failed")
        recent = await client.submit(_task(), queue="recent")
        queued = await client.submit(_task(), delay=3600, idempotency_key="delayed")
        running = await client.submit(_task(), queue="running")
        for queue in ("old", "failed", "recent", "running"):
            claim = await durable.store.claim(queue)
            assert isinstance(claim, PostgresJobClaim)
            assert await durable.store.start(claim) == 1
            if queue == "failed":
                assert await durable.store.finish(claim, failure=JobFailure.EXECUTION_ERROR)
            elif queue != "running":
                result = MsgspecSerializer().serialize({"result": None})
                assert await durable.store.finish(claim, result=result)

        for handle, seconds in ((old, 120), (failed, 90)):
            await durable.db.execute(
                f"""
                UPDATE {durable.table}
                SET finished_at = statement_timestamp() - $1 * INTERVAL '1 second'
                WHERE task_id = $2
                """,
                seconds,
                UUID(handle.id),
            )
        await durable.db.execute(
            f"""
            UPDATE {durable.table}
            SET created_at = statement_timestamp() - INTERVAL '2 hours'
            WHERE task_id = $1
            """,
            UUID(queued.id),
        )

        args = create_parser().parse_args(["tasks", "prune", "--older-than", "60", "--limit", "1"])
        await run_tasks(args, durable.config)
        assert capsys.readouterr().out.strip() == '{"deleted": 1}'
        with pytest.raises(TaskNotFoundError):
            await old.status()
        assert await failed.status() is TaskStatus.FAILED

        assert await durable.store.prune(60, 100) == 1
        assert await recent.result(timeout=2) is None
        assert await queued.status() is TaskStatus.QUEUED
        delayed = await client.submit(_task(), delay=3600, idempotency_key="delayed")
        assert delayed.id == queued.id
        assert await running.status() is TaskStatus.RUNNING
        assert (await client.submit(_task(), queue="old", idempotency_key="report")).id != old.id


async def test_concurrent_submission_keys_and_delayed_claims(durable: _Database) -> None:
    a = Dispatcher(durable.driver, config=durable.config)
    second_driver = DriverFactory.create("postgres", durable.config)
    b = Dispatcher(second_driver, config=durable.config)
    try:
        first = _task()
        first.options = {"groups": {"one", "two"}, "region": "cairo"}
        second = _task()
        second.options = {"region": "cairo", "groups": {"two", "one"}}
        first_id, second_id = await asyncio.gather(
            a.dispatch(first, delay=3600, idempotency_key="daily-report"),
            b.dispatch(second, delay=3600, idempotency_key="daily-report"),
        )
        assert first_id == second_id
        assert await durable.store.claim("default") is None
        with pytest.raises(ValueError, match="different job submission"):
            await b.dispatch(second, delay=3601, idempotency_key="daily-report")

        concurrent = await asyncio.gather(
            a.dispatch(_task(), delay=3600, idempotency_key="conflicting"),
            b.dispatch(_task(), delay=3601, idempotency_key="conflicting"),
            return_exceptions=True,
        )
        assert sum(isinstance(value, str) for value in concurrent) == 1
        error = next(value for value in concurrent if isinstance(value, BaseException))
        assert isinstance(error, ValueError) and "different job submission" in str(error)
        assert await durable.db.fetchval(f"SELECT count(*) FROM {durable.table}") == 2
    finally:
        await second_driver.disconnect()


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
async def test_lost_submission_response_can_be_retried(
    durable: _Database, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    exit_transaction = Transaction.__aexit__
    disconnected = asyncpg.ConnectionDoesNotExistError("Lost the submission response")

    async def drop_response(transaction, exc_type, exc, traceback):
        assert exc is None
        if committed:
            await exit_transaction(transaction, exc_type, exc, traceback)
        else:
            await exit_transaction(transaction, type(disconnected), disconnected, None)
        raise disconnected

    task = _task()
    async with PostgresResultClient(durable.config) as client:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(Transaction, "__aexit__", drop_response)
            with pytest.raises(asyncpg.ConnectionDoesNotExistError, match="submission response"):
                await client.submit(task, idempotency_key="report")

    async with PostgresResultClient(durable.config) as retry:
        handle = await retry.submit(_task(), idempotency_key="report")
        assert (handle.id == task._task_id) is committed
        assert await handle.status() is TaskStatus.QUEUED
        assert (await retry.submit(_task(), idempotency_key="report")).id == handle.id
    assert await durable.db.fetchval(f"SELECT count(*) FROM {durable.table}") == 1


@pytest.mark.parametrize(
    ("crash_at", "attempts_before_recovery", "max_attempts", "expected_result"),
    [
        ("before_start", 0, 3, 1),
        ("after_start", 1, 3, 2),
        ("after_start", 1, 0, None),
        ("after_retry", 1, 3, 2),
        ("before_finish", 1, 3, 2),
        ("after_finish", 1, 3, 1),
    ],
)
async def test_worker_crash_recovers_one_job(
    durable: _Database,
    crash_at: str,
    attempts_before_recovery: int,
    max_attempts: int,
    expected_result: int | None,
) -> None:
    task = _task(fail_first=crash_at == "after_retry").max_attempts(max_attempts)
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(task)
    await durable.crash_worker(crash_at)

    interrupted = await durable.job(task_id)
    assert interrupted["current_attempt"] == attempts_before_recovery
    if crash_at in ("before_start", "after_start", "before_finish"):
        await durable.expire(task_id)
    elif crash_at == "after_retry":
        assert interrupted["status"] == "queued"
        assert interrupted["claim_token"] is None
    else:
        assert interrupted["status"] == "succeeded"
        assert await durable.store.claim("default") is None
        return

    await durable.run_worker()
    row = await durable.job(task_id)
    assert row["payload"] == interrupted["payload"]
    assert row["locked_until"] is None
    assert await durable.db.fetchval(f"SELECT count(*) FROM {durable.table}") == 1
    if expected_result is None:
        assert (row["status"], row["current_attempt"], row["error_code"]) == (
            "failed",
            1,
            "lease_expired",
        )
    else:
        assert (row["status"], row["current_attempt"]) == ("succeeded", expected_result)
        assert await MsgspecSerializer().deserialize(row["result"]) == {"result": expected_result}
    assert await durable.store.claim("default") is None


async def test_expired_and_stale_claims_cannot_reschedule_or_settle(durable: _Database) -> None:
    other_driver = DriverFactory.create("postgres", durable.config)
    other = postgres_job_store(other_driver)
    assert other is not None
    try:
        task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
        claims = await asyncio.gather(durable.store.claim("default"), other.claim("default"))
        assert sum(claim is not None for claim in claims) == 1
        original = next(claim for claim in claims if claim is not None)
        assert isinstance(original, PostgresJobClaim)
        assert await durable.store.start(original) == 1
        assert await durable.store.start(original) is None
        assert await other.claim("default") is None

        await durable.expire(task_id)
        assert not await durable.store.finish(original, result=b"late")
        current = await other.claim("default")
        assert isinstance(current, PostgresJobClaim) and current.token != original.token
        assert await other.start(current) == 2
        assert not await durable.store.reschedule(original, 0)
        assert not await durable.store.finish(original, failure=JobFailure.EXECUTION_ERROR)
        assert await other.finish(current, result=b"winner")
        assert (await durable.job(task_id))["result"] == b"winner"
    finally:
        await other_driver.disconnect()


async def test_settlement_checks_expiry_after_waiting_for_row_lock(durable: _Database) -> None:
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
    claim = await durable.store.claim("default")
    assert isinstance(claim, PostgresJobClaim)
    assert await durable.store.start(claim) == 1
    pool = durable.driver.pool
    assert pool is not None

    async with asyncio.TaskGroup() as tasks:
        async with durable.db.transaction():
            await durable.db.execute(
                f"SELECT task_id FROM {durable.table} WHERE task_id = $1 FOR UPDATE",
                claim.task_id,
            )
            settlement = tasks.create_task(durable.store.finish(claim, result=b"late"))
            async with asyncio.timeout(3):
                while not await pool.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_stat_activity
                        WHERE datname = current_database() AND wait_event_type = 'Lock'
                          AND strpos(query, $1) > 0
                    )
                    """,
                    f'."{durable.table}" AS job SET',
                ):
                    await asyncio.sleep(0.01)

            # Expire the lease after settlement's statement has started and before it gets the lock.
            await durable.db.execute(
                f"UPDATE {durable.table} SET locked_until = clock_timestamp() WHERE task_id = $1",
                claim.task_id,
            )

    assert not settlement.result()
    assert (await durable.job(task_id))["status"] == "running"


@pytest.mark.parametrize("write", ["start", "retry", "finish", "stale_finish"])
@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
async def test_connection_loss_during_transition_is_reconciled(
    durable: _Database, monkeypatch: pytest.MonkeyPatch, write: str, committed: bool
) -> None:
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
    claim = await durable.store.claim("default")
    assert isinstance(claim, PostgresJobClaim)
    if write != "start":
        assert await durable.store.start(claim) == 1
    if write == "stale_finish":
        assert await durable.store.reschedule(claim, 0)

    # Roll back the write or drop its response after a real commit.
    assert durable.driver.pool is not None
    pool_type = type(durable.driver.pool)
    fetchval = pool_type.fetchval
    lost = False

    async def drop_response(pool, query, *args, **kwargs):
        nonlocal lost
        if not lost and "WITH owned AS MATERIALIZED" in query:
            lost = True
            if committed:
                await fetchval(pool, query, *args, **kwargs)
            else:
                async with pool.acquire() as conn, conn.transaction():
                    await conn.fetchval(query, *args, **kwargs)
                    raise ConnectionError("Lost the transition response")
            raise ConnectionError("Lost the transition response")
        return await fetchval(pool, query, *args, **kwargs)

    monkeypatch.setattr(pool_type, "fetchval", drop_response)
    if write == "start":
        assert await durable.store.start(claim) == 1
        assert (await durable.job(task_id))["status"] == "running"
    elif write == "retry":
        assert await durable.store.reschedule(claim, 0)
        assert (await durable.job(task_id))["status"] == "queued"
    elif write == "stale_finish":
        assert not await durable.store.finish(claim, result=b"late")
        assert (await durable.job(task_id))["status"] == "queued"
    else:
        assert await durable.store.finish(claim, result=b"result")
        assert (await durable.job(task_id))["result"] == b"result"
    assert lost
    assert (await durable.job(task_id))["current_attempt"] == 1


async def test_start_is_confirmed_when_commit_follows_first_read(
    durable: _Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
    claim = await durable.store.claim("default")
    assert isinstance(claim, PostgresJobClaim)

    assert durable.driver.pool is not None
    pool_type = type(durable.driver.pool)
    fetchval = pool_type.fetchval
    transaction = durable.db.transaction()
    await transaction.start()
    lost = False
    committed = False

    async def lose_response_before_commit(pool, query, *args, **kwargs):
        nonlocal lost, committed
        if not lost and "WITH owned AS MATERIALIZED" in query:
            lost = True
            assert await durable.db.fetchval(query, *args, **kwargs) == 1
            raise ConnectionError("Lost the start response")
        result = await fetchval(pool, query, *args, **kwargs)
        if lost and not committed and "last_transition_id = $2" in query:
            assert result is None
            await transaction.commit()
            committed = True
        return result

    monkeypatch.setattr(pool_type, "fetchval", lose_response_before_commit)
    try:
        assert await durable.store.start(claim) == 1
        assert committed
        row = await durable.job(task_id)
        assert (row["status"], row["current_attempt"], row["claim_token"]) == (
            "running",
            1,
            claim.token,
        )
    finally:
        if not committed:
            await transaction.rollback()


@pytest.mark.parametrize(
    "error_type", [asyncpg.CannotConnectNowError, asyncpg.TooManyConnectionsError]
)
async def test_worker_keeps_polling_after_postgres_rejects_a_connection(
    durable: _Database, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception]
) -> None:
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
    assert durable.driver.pool is not None
    pool_type = type(durable.driver.pool)
    fetchrow = pool_type.fetchrow
    rejected = False

    async def reject_first_claim(pool, query, *args, **kwargs):
        nonlocal rejected
        if not rejected and "WITH candidate AS (" in query:
            rejected = True
            raise error_type("PostgreSQL is temporarily unavailable")
        return await fetchrow(pool, query, *args, **kwargs)

    monkeypatch.setattr(pool_type, "fetchrow", reject_first_claim)
    await durable.run_worker()
    assert rejected
    assert (await durable.job(task_id))["status"] == "succeeded"


@pytest.mark.parametrize("large_result", [False, True])
async def test_worker_settles_none_or_oversized_result(
    durable: _Database, large_result: bool
) -> None:
    task = _task(large_result=large_result, return_attempt=False)
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(task)
    await durable.run_worker()
    row = await durable.job(task_id)
    assert row["current_attempt"] == 1
    if large_result:
        assert (row["status"], row["error_code"]) == ("failed", "result_encoding")
    else:
        assert row["status"] == "succeeded"
        assert await MsgspecSerializer().deserialize(row["result"]) == {"result": None}

    async with PostgresResultClient(durable.config) as reader:
        handle = reader.handle(task_id)
        if large_result:
            assert await handle.status() is TaskStatus.FAILED
            with pytest.raises(TaskFailedError) as error:
                await handle.result(timeout=2)
            assert error.value.task_id == task_id
            assert error.value.code == "result_encoding"
        else:
            assert await handle.status() is TaskStatus.SUCCEEDED
            assert await handle.result(timeout=2) is None


async def test_reader_refuses_an_oversized_stored_result(durable: _Database) -> None:
    task_id = await Dispatcher(durable.driver, config=durable.config).dispatch(_task())
    await durable.run_worker()
    oversized = MsgspecSerializer().serialize({"result": b"x" * MAX_RESULT_BYTES})
    await durable.db.execute(
        f"UPDATE {durable.table} SET result = $1 WHERE task_id = $2",
        oversized,
        UUID(task_id),
    )
    outcome = await durable.store.outcome(UUID(task_id))
    assert outcome is not None and outcome["result"] is None

    async with PostgresResultClient(durable.config) as client:
        handle = client.handle(task_id)
        assert await handle.status() is TaskStatus.SUCCEEDED
        with pytest.raises(TaskResultDecodeError, match="size limit"):
            await handle.result(timeout=2)


async def test_result_wait_timeout_and_reopen(durable: _Database) -> None:
    async with PostgresResultClient(durable.config, poll_interval=0.01) as producer:
        handle = await producer.submit(_task(), idempotency_key="reopen")
        assert type(handle.id) is str
        assert await handle.status() is TaskStatus.QUEUED
        with pytest.raises(TaskResultTimeoutError):
            await handle.result(timeout=0.03)
        queued = await producer.inspect(handle.id)
        assert (queued.status, queued.current_attempt) == (TaskStatus.QUEUED, 0)
        assert (await producer.submit(_task(), idempotency_key="reopen")).id == handle.id
    await durable.run_worker()

    async with PostgresResultClient(durable.config) as reader:
        reopened = reader.handle(handle.id)
        assert await reopened.result(timeout=2) == 1
        completed = await reader.inspect(reopened.id)
        assert completed.task_id == handle.id
        assert completed.status is TaskStatus.SUCCEEDED
        assert completed.finished_at is not None
        with pytest.raises(TaskNotFoundError, match="Unknown durable task ID"):
            await reader.handle(str(uuid4())).result(timeout=2)
        with pytest.raises(TaskNotFoundError, match="Invalid durable task ID"):
            await reader.inspect("invalid")


async def test_durable_results_across_execution_modes(durable: _Database) -> None:
    durable.config.task_modules = (__name__,)
    async with PostgresResultClient(durable.config) as client:
        jobs = (
            _task(),
            _ThreadResult(),
            _ProcessResult(),
            _AsyncProcessResult(),
            _async_result(),
            _thread_result(),
            _process_result(),
            _async_process_result(),
        )
        handles = [await client.submit(job) for job in jobs]
        worker = Worker(
            DriverFactory.create("postgres", durable.config),
            concurrency=1,
            max_tasks=len(jobs),
            process_pool_size=1,
            config=durable.config,
        )
        await asyncio.wait_for(worker.start(handle_signals=False), 25)
        assert [await handle.result(timeout=2) for handle in handles] == [
            1,
            "class thread",
            "class process",
            "class async process",
            "decorated async",
            "decorated thread",
            "decorated process",
            "decorated async process",
        ]


async def test_signed_task_dispatch_and_job_identity(
    durable: _Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    durable.config.task_signing_key = SecretStr("11" * 32)
    monkeypatch.setattr(Config, "_instance", durable.config)
    try:
        task_id = await _task().dispatch(idempotency_key="signed")
        dispatcher = Dispatcher(durable.driver, config=durable.config)
        delayed_id = await dispatcher.dispatch(_task(), delay=3600)
        delayed = await durable.job(delayed_id)
        await durable.db.execute(
            f"UPDATE {durable.table} SET payload = $1 WHERE task_id = $2",
            delayed["payload"],
            UUID(task_id),
        )
        await durable.run_worker()
        rejected = await durable.job(task_id)
        assert (rejected["status"], rejected["current_attempt"], rejected["error_code"]) == (
            "failed",
            0,
            "invalid_payload",
        )
    finally:
        await cleanup()


async def test_history_is_atomic_and_orders_concurrent_progress(durable: _Database) -> None:
    store = durable.store
    async with PostgresResultClient(durable.config) as client:
        handle = await client.submit(_task(), idempotency_key="history")
        assert (await client.submit(_task(), idempotency_key="history")).id == handle.id
        first = await handle.read_events(limit=1)
        assert [event.kind for event in first.events] == ["submitted"]
        claim = await store.claim("default")
        assert isinstance(claim, PostgresJobClaim)
        assert await store.start(claim, cancellable=True) == 1

        transaction = durable.db.transaction()
        await transaction.start()
        try:
            await durable.db.execute(
                f"UPDATE {durable.table} SET progress_percent = 80 WHERE task_id = $1",
                UUID(handle.id),
            )
            assert [event.kind for event in (await handle.read_events(after=1)).events] == [
                "started"
            ]
        finally:
            await transaction.rollback()

        progress = await asyncio.gather(
            *(store.report_progress(claim, value) for value in range(16))
        )
        assert all(progress)
        assert await handle.cancel() is TaskCancellation.REQUESTED
        assert not await store.report_progress(claim, 81)
        assert await store.finish(claim) == "cancelled"
        page = await handle.read_events(after=1)

    assert page.complete and page.status == TaskStatus.CANCELLED
    assert [event.cursor for event in page.events] == list(range(2, 21))
    assert [event.kind for event in page.events] == [
        "started",
        *(["progress"] * 16),
        "cancel_requested",
        "cancelled",
    ]
    assert {event.percent for event in page.events if event.kind == "progress"} == set(range(16))


async def test_history_distinguishes_retry_recovery_and_redacted_failure(
    durable: _Database,
) -> None:
    store = durable.store
    async with PostgresResultClient(durable.config) as client:
        handle = await client.submit(_task())
        first = await store.claim("default")
        assert isinstance(first, PostgresJobClaim)
        assert await store.start(first) == 1
        assert await store.report_progress(first, 50)
        row_version = f"SELECT ctid::text FROM {durable.table} WHERE task_id = $1"
        before = await durable.db.fetchval(row_version, first.task_id)
        assert await store.report_progress(first, 50)
        assert await durable.db.fetchval(row_version, first.task_id) == before
        assert await store.reschedule(first, 0) == "queued"
        second = await store.claim("default")
        assert isinstance(second, PostgresJobClaim)
        assert await store.start(second) == 2
        await durable.db.execute(
            f"UPDATE {durable.table} SET locked_until = clock_timestamp() - interval '1 second' "
            "WHERE task_id = $1",
            UUID(handle.id),
        )
        assert not await store.report_progress(second, 80)
        third = await store.claim("default")
        assert isinstance(third, PostgresJobClaim)
        assert await store.start(third) == 3
        assert await store.report_progress(third, 50)
        assert await store.finish(third, failure=JobFailure.EXECUTION_ERROR) == "failed"
        page = await client.read_events(handle.id)

    assert page.complete and page.status == TaskStatus.FAILED
    assert [(event.kind, event.attempt) for event in page.events] == [
        ("submitted", 0),
        ("started", 1),
        ("progress", 1),
        ("retry_scheduled", 1),
        ("started", 2),
        ("lease_lost", 2),
        ("started", 3),
        ("progress", 3),
        ("failed", 3),
    ]
    assert page.events[-1].failure_code == "execution_error"


async def test_event_retention_and_resume_are_bounded(durable: _Database) -> None:
    store = durable.store
    async with PostgresResultClient(durable.config) as client:
        handle = await client.submit(_task())
        claim = await store.claim("default")
        assert isinstance(claim, PostgresJobClaim)
        assert await store.start(claim) == 1
        for progress in range(EVENT_RETENTION + 8):
            assert await store.report_progress(claim, progress % 101)
        assert await store.finish(claim, result=MsgspecSerializer().serialize({"result": 1}))
        with pytest.raises(JobEventCursorExpiredError) as error:
            await handle.read_events(after=1)
        first = await handle.read_events(limit=40)
        assert first.oldest_cursor == error.value.oldest_cursor == first.events[0].cursor
        assert first.oldest_cursor is not None
        assert await handle.read_events(after=first.oldest_cursor - 1, limit=40) == first
        second = await handle.read_events(after=first.next_cursor)
        assert len(first.events) + len(second.events) == EVENT_RETENTION
        assert first.has_more and second.complete
        with pytest.raises(ValueError, match="ahead"):
            await handle.read_events(after=second.next_cursor + 1)

        await durable.db.execute(
            f"UPDATE {durable.table} SET finished_at = clock_timestamp() - interval '1 hour' "
            "WHERE task_id = $1",
            UUID(handle.id),
        )
        assert await store.prune(60, 1) == 1
        with pytest.raises(TaskNotFoundError):
            await handle.read_events()
        event_table = store.schema.event_table
        assert await durable.db.fetchval(f"SELECT count(*) FROM {event_table}") == 0


@task(max_attempts=3)
async def _metered_report(value: str) -> str:
    context = get_task_context()
    assert context is not None
    assert await report_progress(25)
    if context.attempt == 1:
        raise ValueError(value)
    if context.attempt == 2:
        await asyncio.sleep(60)
    assert await report_progress(100)
    assert context.correlation_id is not None
    return context.correlation_id


@task
def _thread_context() -> str | None:
    context = get_task_context()
    return context.correlation_id if context is not None else None


@task(process=True)
def _process_context() -> bool:
    return get_task_context() is None


async def test_attempt_context_reaches_threads_and_is_scoped_to_execution(
    durable: _Database,
) -> None:
    thread = _thread_context()
    thread.config["correlation_id"] = "request-thread"
    process = _process_context()
    process.config["correlation_id"] = "request-process"
    async with PostgresResultClient(durable.config) as client:
        thread_handle = await client.submit(thread)
        process_handle = await client.submit(process)
        driver = DriverFactory.create("postgres", durable.config)
        worker = Worker(driver, concurrency=1, max_tasks=2, config=durable.config)
        await asyncio.wait_for(worker.start(handle_signals=False), 15)
        assert await thread_handle.result(timeout=2) == "request-thread"
        assert await process_handle.result(timeout=2) is True
    assert get_task_context() is None
    with pytest.raises(RuntimeError, match="native async PostgreSQL"):
        await report_progress(50)


async def test_telemetry_links_signed_attempts_with_bounded_attributes(
    durable: _Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opentelemetry import metrics, trace
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import (
        HistogramDataPoint,
        InMemoryMetricReader,
        NumberDataPoint,
    )
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    spans = InMemorySpanExporter()
    traces = TracerProvider()
    traces.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    meters = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(trace, "get_tracer", traces.get_tracer)
    monkeypatch.setattr(metrics, "get_meter", meters.get_meter)
    config = durable.config.model_copy(
        update={"task_signing_key": SecretStr("11" * 32), "telemetry_enabled": True}
    )
    worker = Worker(
        DriverFactory.create("postgres", config),
        concurrency=1,
        max_tasks=1,
        heartbeat_interval=0.05,
        config=config,
    )
    store = postgres_job_store(worker.queue_driver)
    assert store is not None
    real_lease = store.lease
    lost = False

    async def lose_first_lease(claim: PostgresJobClaim, *, renew: bool = False):
        nonlocal lost
        if not lost:
            row = await store.inspect(claim.task_id)
            if row is not None and row["current_attempt"] == 2 and row["status"] == "running":
                lost = True
                return None
        return await real_lease(claim, renew=renew)

    monkeypatch.setattr(store, "lease", lose_first_lease)
    task = _metered_report("private task argument").retry_after(0).visibility_timeout(1)
    task.config["correlation_id"] = "private-correlation-id"
    try:
        async with PostgresResultClient(config) as client:
            handle = await client.submit(task)
            await asyncio.wait_for(worker.start(handle_signals=False), 10)
            assert await handle.result(timeout=2) == "private-correlation-id"
            replay = await handle.read_events()
            assert replay.complete and replay.events[-1].attempt == 3

        recorded = spans.get_finished_spans()
        [producer] = [span for span in recorded if span.name == "send"]
        attempts = [span for span in recorded if span.name == "process"]
        assert len(attempts) == 3
        producer_context = producer.get_span_context()
        assert producer_context is not None
        assert all(
            len(span.links) == 1
            and span.links[0].context.trace_id == producer_context.trace_id
            and span.links[0].context.span_id == producer_context.span_id
            for span in attempts
        )
        assert attempts[0].attributes is not None
        assert attempts[0].attributes["error.type"] == "execution_error"
        assert all(not span.events for span in recorded)

        data = reader.get_metrics_data()
        assert data is not None
        points = {
            metric.name: metric.data.data_points
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        duration = 0
        for span in attempts:
            assert span.start_time is not None and span.end_time is not None
            duration += span.end_time - span.start_time
        histogram = [
            point
            for point in points["messaging.process.duration"]
            if isinstance(point, HistogramDataPoint)
        ]
        assert sum(point.count for point in histogram) == len(attempts)
        assert sum(point.sum for point in histogram) == pytest.approx(duration / 1_000_000_000)
        assert "asynctasq.queue.wait.duration" in points
        assert "asynctasq.queue.oldest_ready.age" in points
        retries = points["asynctasq.job.retries"][0]
        losses = points["asynctasq.job.lease_losses"][0]
        assert isinstance(retries, NumberDataPoint) and retries.value == 1
        assert isinstance(losses, NumberDataPoint) and losses.value == 1
        attribute_sets = [span.attributes for span in recorded] + [
            point.attributes for group in points.values() for point in group
        ]
        assert all(
            attributes is not None
            and set(attributes)
            <= {
                "messaging.system.name",
                "messaging.operation.name",
                "messaging.operation.type",
                "error.type",
            }
            and all("private" not in str(value) for value in attributes.values())
            for attributes in attribute_sets
        )
    finally:
        traces.shutdown()
        meters.shutdown()
