"""Exercise renewable ownership and cancellation on both real durable stores."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
from multiprocessing import get_context
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

import asyncpg
from pydantic import SecretStr
import pytest
import pytest_asyncio
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from asynctasq import (
    AsyncProcessTask,
    AsyncTask,
    Config,
    DriverFactory,
    MonitoringService,
    PostgresConfig,
    PostgresResultClient,
    RedisConfig,
    RedisResultClient,
    SyncProcessTask,
    SyncTask,
    TaskCancellation,
    TaskCancelledError,
    TaskNotFoundError,
    TaskStatus,
    Worker,
    task,
)
from asynctasq.cli.commands.tasks import run_tasks
from asynctasq.drivers import _redis_job_scripts as redis_scripts
from asynctasq.drivers._jobs import JobClaim, RecoveredJob, durable_job_store
from asynctasq.drivers._postgres_jobs import PostgresJobStore
from asynctasq.drivers._redis_jobs import RedisDurableConfigError, RedisJobStore
from asynctasq.drivers.redis_driver import maybe_await
from asynctasq.serializers import MsgspecSerializer
from asynctasq.tasks.services.executor import TaskExecutor

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
_SIGNING = SecretStr("11" * 32)


@dataclass
class _Gate:
    id: str = field(default_factory=lambda: uuid4().hex)
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: asyncio.Event = field(default_factory=asyncio.Event)


_GATES: dict[str, _Gate] = {}


class _Blocked(AsyncTask):
    gate: str
    suppress: bool

    async def execute(self) -> int:
        gate = _GATES[self.gate]
        gate.entered.set()
        try:
            await gate.release.wait()
        except asyncio.CancelledError:
            gate.interrupted.set()
            if not self.suppress:
                raise
        return self.current_attempt


class _Recover(AsyncTask):
    async def execute(self) -> int:
        if self.current_attempt == 1:
            await asyncio.sleep(60)
        return self.current_attempt


class _Thread(SyncTask):
    def execute(self) -> int:
        return 1


class _SyncProcess(SyncProcessTask):
    def execute(self) -> int:
        return 1


class _AsyncProcess(AsyncProcessTask):
    async def execute(self) -> int:
        return 1


@task
async def _async() -> int:
    return 1


@task
def _thread() -> int:
    return 1


@task(process=True)
def _process() -> int:
    return 1


@task(process=True)
async def _async_process() -> int:
    return 1


@dataclass
class _Backend:
    name: str
    config: Config
    store: PostgresJobStore | RedisJobStore

    def client(self) -> PostgresResultClient | RedisResultClient:
        client = PostgresResultClient if self.name == "postgres" else RedisResultClient
        return client(self.config, poll_interval=0.03)

    def worker(self, **kwargs) -> Worker:
        driver = DriverFactory.create(self.name, self.config)
        return Worker(driver, concurrency=1, config=self.config, **kwargs)


@pytest_asyncio.fixture(params=["postgres", "redis"])
async def backend(request: pytest.FixtureRequest) -> AsyncIterator[_Backend]:
    name = request.param
    namespace = f"test_controls_{uuid4().hex}"
    config = Config(driver=name, task_signing_key=_SIGNING)
    if name == "postgres":
        dsn = os.getenv("ASYNCTASQ_POSTGRES_DSN", "postgresql://test:test@127.0.0.1:5432/test_db")
        config.postgres = PostgresConfig(
            dsn=dsn, durable_table=namespace, min_pool_size=1, max_pool_size=3
        )
    else:
        url = os.getenv("ASYNCTASQ_REDIS_URL", "redis://127.0.0.1:6379")
        config.redis = RedisConfig(url=url, durable_namespace=namespace)
    driver = DriverFactory.create(name, config)
    store = durable_job_store(driver)
    assert store is not None
    try:
        if isinstance(store, PostgresJobStore):
            await store.migrate()
        await store.ready()
        yield _Backend(name, config, store)
    finally:
        if isinstance(store, PostgresJobStore):
            conn = await asyncpg.connect(config.postgres.dsn)
            try:
                schema = store.schema
                await conn.execute(
                    f"DROP TABLE IF EXISTS {schema.event_table}, {namespace}, {schema.worker_table}"
                )
                await conn.execute(f"DROP FUNCTION IF EXISTS {schema.event_function}()")
            finally:
                await conn.close()
        elif store._driver.client is not None:
            client = store._driver.client
            async for key in client.scan_iter(match=f"{store._prefix}:*"):
                await maybe_await(client.delete(key))
        await driver.disconnect()


@pytest.fixture
def gate() -> Iterator[_Gate]:
    gate = _Gate()
    _GATES[gate.id] = gate
    try:
        yield gate
    finally:
        del _GATES[gate.id]


@asynccontextmanager
async def _running(worker: Worker, gate: _Gate | None = None) -> AsyncIterator[asyncio.Task[None]]:
    runner = asyncio.create_task(worker.start(handle_signals=False))
    try:
        yield runner
    finally:
        if gate is not None:
            gate.release.set()
        worker._handle_shutdown()
        await asyncio.wait_for(runner, timeout=8)


async def _until(check: Callable[[], Awaitable[bool]], timeout: float = 6) -> None:
    async with asyncio.timeout(timeout):
        while not await check():
            await asyncio.sleep(0.03)


async def test_two_workers_renew_through_graceful_drain_and_lost_reply(
    backend: _Backend, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = backend.worker()
    competitor = backend.worker()
    owned_store = durable_job_store(owner.queue_driver)
    assert owned_store is not None
    real_lease = owned_store.lease
    response_lost = False
    confirmed = asyncio.Event()

    async def lose_renewal_reply(claim: JobClaim, *, renew: bool = False):
        nonlocal response_lost
        answer = await real_lease(claim, renew=renew)
        if renew and not response_lost:
            assert answer is not None and answer.deadline > claim.deadline
            response_lost = True
            raise ConnectionError("Lost the committed renewal response")
        if response_lost and not renew and answer is not None:
            confirmed.set()
        return answer

    monkeypatch.setattr(owned_store, "lease", lose_renewal_reply)
    async with backend.client() as client:
        handle = await client.submit(_Blocked(gate=gate.id, suppress=False).visibility_timeout(1))
        async with _running(owner, gate) as owner_run:
            # The first worker takes the initial claim, then keeps it during drain.
            await asyncio.wait_for(gate.entered.wait(), timeout=4)
            assert owner._tasks
            owner._handle_shutdown()
            async with _running(competitor):
                await asyncio.wait_for(confirmed.wait(), timeout=4)
                await asyncio.sleep(1.15)
                row = await client.inspect(handle.id)
                assert (row.status, row.current_attempt) == (TaskStatus.RUNNING, 1)
                assert not owner_run.done() and not competitor._tasks
                gate.release.set()
                assert await handle.result(timeout=3) == 1
                await asyncio.wait_for(owner_run, timeout=3)


async def test_unconfirmed_renewal_does_not_extend_local_ownership(
    backend: _Backend, gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = backend.worker()
    store = durable_job_store(owner.queue_driver)
    assert store is not None
    real_lease = store.lease

    async def lose_all_replies(claim: JobClaim, *, renew: bool = False):
        if renew:
            await real_lease(claim, renew=True)
        raise ConnectionError("Loss of the renewal and confirmation replies")

    monkeypatch.setattr(store, "lease", lose_all_replies)
    async with backend.client() as client:
        handle = await client.submit(_Blocked(gate=gate.id, suppress=True).visibility_timeout(1))
        async with _running(owner, gate):
            await asyncio.wait_for(gate.entered.wait(), timeout=4)
            owner._handle_shutdown()
            await asyncio.wait_for(gate.interrupted.wait(), timeout=3)
        assert await handle.status() is TaskStatus.RUNNING
        async with _running(backend.worker(), gate):
            # The replacement runs with the next numbered claim. The first result was discarded.
            assert await handle.result(timeout=4) == 2


async def test_cancel_queued_and_delayed_jobs_in_every_execution_mode(backend: _Backend) -> None:
    tasks = [
        (_Recover(), True),
        (_Thread(), False),
        (_SyncProcess(), False),
        (_AsyncProcess(), False),
        (_async(), True),
        (_thread(), False),
        (_process(), False),
        (_async_process(), False),
    ]
    async with backend.client() as client:
        for index, (task, cancellable) in enumerate(tasks):
            assert TaskExecutor.supports_cancellation(task) == cancellable
            handle = await client.submit(task, delay=3600 if index % 2 else 0)
            assert await handle.cancel() is TaskCancellation.CANCELLED
            assert await handle.cancel() is TaskCancellation.CANCELLED
            inspection = await client.inspect(handle.id)
            assert (inspection.status, inspection.current_attempt) == (TaskStatus.CANCELLED, 0)
            assert inspection.finished_at is not None
            with pytest.raises(TaskCancelledError, match=handle.id):
                await handle.result(timeout=1)
        assert await backend.store.claim("default") is None


async def test_running_async_cancel_during_drain_wins_even_if_coroutine_returns(
    backend: _Backend, gate: _Gate, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = backend.worker()
    async with backend.client() as client:
        handle = await client.submit(_Blocked(gate=gate.id, suppress=True).visibility_timeout(1))
        async with _running(worker, gate) as runner:
            await asyncio.wait_for(gate.entered.wait(), timeout=4)
            worker._handle_shutdown()
            capsys.readouterr()
            await run_tasks(
                argparse.Namespace(task_command="cancel", task_id=handle.id, driver=backend.name),
                backend.config,
            )
            assert json.loads(capsys.readouterr().out) == {
                "task_id": handle.id,
                "status": "requested",
            }
            await asyncio.wait_for(gate.interrupted.wait(), timeout=4)
            with pytest.raises(TaskCancelledError):
                await handle.result(timeout=3)
            await asyncio.wait_for(runner, timeout=3)
        assert await handle.status() is TaskStatus.CANCELLED


async def test_cancellation_and_settlement_follow_commit_order(backend: _Backend) -> None:
    store = backend.store
    async with backend.client() as client:
        for queue, cancellable, settle_first in (
            ("completed", True, True),
            ("retry", True, True),
            ("cancel_first", True, False),
            ("unsupported", False, False),
        ):
            handle = await client.submit(_Thread(), queue=queue)
            claim = await store.claim(queue)
            assert isinstance(claim, JobClaim)
            assert await store.start(claim, cancellable=cancellable) == 1
            if queue == "retry":
                assert await store.reschedule(claim, 3600) == "queued"
                assert await handle.cancel() is TaskCancellation.CANCELLED
                assert await store.claim(queue) is None
            elif settle_first:
                assert await store.finish(claim, result=b"result") == "succeeded"
                assert await handle.cancel() is TaskCancellation.ALREADY_FINISHED
            elif cancellable:
                assert await handle.cancel() is TaskCancellation.REQUESTED
                assert (await client.inspect(handle.id)).cancel_requested
                assert await store.reschedule(claim, 3600) == "cancelled"
            else:
                assert await handle.cancel() is TaskCancellation.UNSUPPORTED
                assert await store.finish(claim, result=b"result") == "succeeded"


async def test_cancel_concurrently_with_finish_or_retry(backend: _Backend) -> None:
    store = backend.store
    async with backend.client() as client:
        for operation in ("finish", "retry"):
            handle = await client.submit(_Recover(), queue=operation)
            claim = await store.claim(operation)
            assert isinstance(claim, JobClaim)
            assert await store.start(claim, cancellable=True) == 1
            settlement = (
                store.finish(claim, result=b"result")
                if operation == "finish"
                else store.reschedule(claim, 3600)
            )
            cancel, outcome = await asyncio.gather(handle.cancel(), settlement)
            if operation == "finish" and outcome == "succeeded":
                assert cancel is TaskCancellation.ALREADY_FINISHED
                assert await handle.status() is TaskStatus.SUCCEEDED
            else:
                assert cancel in (TaskCancellation.REQUESTED, TaskCancellation.CANCELLED)
                assert await handle.status() is TaskStatus.CANCELLED
                assert await store.claim(operation) is None


async def test_recovery_settles_pending_cancellation_before_another_attempt(
    backend: _Backend,
) -> None:
    store = backend.store
    async with backend.client() as client:
        handle = await client.submit(_Recover().max_attempts(2).visibility_timeout(1))
        claim = await store.claim("default")
        assert isinstance(claim, JobClaim)
        assert await store.start(claim, cancellable=True) == 1
        assert await handle.cancel() is TaskCancellation.REQUESTED
        await asyncio.sleep(1.06)
        terminal = await store.claim("default")
        assert isinstance(terminal, RecoveredJob) and terminal.failure is None
        assert terminal.attempts == 1
        assert await store.finish(claim, result=b"stale") is None
        assert await store.reschedule(claim, 0) is None
        with pytest.raises(TaskCancelledError):
            await handle.result(timeout=2)


def _worker_process(dsn: str, table: str) -> None:
    config = Config(
        driver="postgres",
        task_signing_key=_SIGNING,
        postgres=PostgresConfig(dsn=dsn, durable_table=table, min_pool_size=1, max_pool_size=3),
    )
    driver = DriverFactory.create("postgres", config)
    asyncio.run(
        Worker(
            driver, concurrency=1, worker_id="killed", heartbeat_interval=0.15, config=config
        ).start(handle_signals=False)
    )


@pytest.mark.parametrize("backend", ["postgres"], indirect=True)
async def test_postgres_worker_death_expires_health_and_recovers_renewed_claim(
    backend: _Backend,
) -> None:
    assert isinstance(backend.store, PostgresJobStore)
    config = backend.config
    table = config.postgres.durable_table
    assert table is not None
    observer = DriverFactory.create("postgres", config)
    monitor = MonitoringService(observer)
    process = get_context("spawn").Process(
        target=_worker_process, args=(config.postgres.dsn, table)
    )
    async with backend.client() as client:
        handle = await client.submit(_Recover().visibility_timeout(1).max_attempts(2))

        async def worker_active() -> bool:
            return any(
                w.worker_id == "killed" and w.active_tasks == 1 and w.queues == ("default",)
                for w in await monitor.get_worker_stats()
            )

        async def expired() -> bool:
            return all(w.worker_id != "killed" for w in await monitor.get_worker_stats())

        process.start()
        try:
            await _until(worker_active)
            await asyncio.sleep(1.15)
            assert await backend.store.claim("default") is None
            process.kill()
            await asyncio.to_thread(process.join, 5)
            assert not process.is_alive()
            await _until(expired)
            async with _running(backend.worker()):
                assert await handle.result(timeout=5) == 2
        finally:
            if process.is_alive():
                process.kill()
                await asyncio.to_thread(process.join, 5)
            await observer.disconnect()


@pytest.mark.parametrize("backend", ["postgres"], indirect=True)
async def test_postgres_heartbeat_failure_and_shutdown_are_independent_of_settlement(
    backend: _Backend,
    gate: _Gate,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker = backend.worker(worker_id="healthy", queues=("default", "low"), heartbeat_interval=0.15)
    store = durable_job_store(worker.queue_driver)
    assert isinstance(store, PostgresJobStore)
    observer = backend.store
    assert isinstance(observer, PostgresJobStore)
    original = store.health.heartbeat
    failed = False

    async def fail_first(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise ConnectionError("Heartbeat failed")
        await original(*args, **kwargs)

    async def draining() -> bool:
        rows = await observer.health.list()
        return any(row["status"] == "draining" and row["active_tasks"] == 1 for row in rows)

    monkeypatch.setattr(store.health, "heartbeat", fail_first)
    async with backend.client() as client:
        handle = await client.submit(_Blocked(gate=gate.id, suppress=False).visibility_timeout(1))
        async with _running(worker, gate) as runner:
            await asyncio.wait_for(gate.entered.wait(), timeout=4)
            worker._handle_shutdown()
            await _until(draining)
            capsys.readouterr()
            await run_tasks(argparse.Namespace(task_command="workers", limit=1), backend.config)
            [health] = json.loads(capsys.readouterr().out)["workers"]
            assert (health["queues"], health["active_tasks"], health["status"]) == (
                ["default", "low"],
                1,
                "draining",
            )
            gate.release.set()
            assert await handle.result(timeout=4) == 1
            await asyncio.wait_for(runner, timeout=3)
    assert failed and await observer.health.list() == []


@pytest.mark.parametrize("backend", ["postgres"], indirect=True)
async def test_postgres_queue_counts_report_bounded_retained_outcomes(backend: _Backend) -> None:
    assert isinstance(backend.store, PostgresJobStore)
    pool, table = await backend.store.ready()
    await pool.execute(
        f"""
        INSERT INTO {table} (task_id, queue_name, task_name, payload, status, available_at,
                              finished_at, max_attempts, visibility_timeout_seconds,
                              retry_delay_seconds, retry_strategy)
        SELECT gen_random_uuid(), 'default', 'report', ''::bytea, 'cancelled', clock_timestamp(),
               clock_timestamp(), 1, 60, 0, 'fixed'
        FROM generate_series(1, 1100)
        """
    )
    async with backend.client() as client:
        await client.submit(_Thread(), delay=30)
        await client.submit(_Thread())
    driver = DriverFactory.create("postgres", backend.config)
    try:
        counts = await MonitoringService(driver).get_queue_stats("default")
        assert counts.count_scope == "durable_retained" and counts.truncated
        assert (counts.depth, counts.processing, counts.cancelled_total) == (1, 0, 1001)
    finally:
        await driver.disconnect()


@pytest.mark.parametrize("backend", ["redis"], indirect=True)
async def test_redis_repairs_indexes_after_a_script_errors_after_a_write(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = backend.store
    assert isinstance(store, RedisJobStore)
    driver = store._driver
    original = driver._run_script
    error = "error('forced write error after a partial script')"
    submit_boundary = "redis.call('ZADD', ready, job.available, id)"
    finish_boundary = "redis.call('ZREM', ready, id)\n    return packed"

    async def fail_submit(script, num_keys, *args):
        if script == redis_scripts.SUBMIT:
            script = script.replace(submit_boundary, f"{submit_boundary}\n{error}")
        return await original(script, num_keys, *args)

    async def fail_finish(script, num_keys, *args):
        if script == redis_scripts.TRANSITION:
            script = script.replace(finish_boundary, f"{error}\n    {finish_boundary}")
        return await original(script, num_keys, *args)

    redis = await store.ready()
    ready_key = store._keys("default")[2]
    task = _Thread()
    async with backend.client() as client:
        # Use the fixture's connection for fault injection, the client for independent reads.
        from asynctasq.core.dispatcher import Dispatcher

        dispatcher = Dispatcher(driver, config=backend.config)
        with monkeypatch.context() as patch:
            patch.setattr(driver, "_run_script", fail_submit)
            with pytest.raises(ResponseError, match="forced write error"):
                await dispatcher.dispatch(task, idempotency_key="recover")
        assert await maybe_await(redis.zcard(ready_key)) == 1
        assert task._task_id is not None
        with pytest.raises(TaskNotFoundError):
            await client.inspect(task._task_id)
        assert await store.claim("default") is None
        assert await maybe_await(redis.zcard(ready_key)) == 0

        task_id = await dispatcher.dispatch(task, idempotency_key="recover")
        claim = await store.claim("default")
        assert isinstance(claim, JobClaim)
        assert await store.start(claim) == 1
        with monkeypatch.context() as patch:
            patch.setattr(driver, "_run_script", fail_finish)
            with pytest.raises(ResponseError, match="forced write error"):
                await store.finish(claim, result=MsgspecSerializer().serialize({"result": 10}))
        assert await client.handle(task_id).result(timeout=2) == 10
        assert await store.claim("default") is None
        assert await maybe_await(redis.zcard(ready_key)) == 0
        assert await dispatcher.dispatch(task, idempotency_key="recover") == task_id


@pytest.mark.parametrize("backend", ["redis"], indirect=True)
async def test_redis_ambiguous_submission_and_start_keep_one_attempt(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asynctasq.core.dispatcher import Dispatcher

    store = backend.store
    assert isinstance(store, RedisJobStore)
    driver = store._driver
    original = driver._run_script
    lost = set()

    async def drop_reply(script, num_keys, *args):
        answer = await original(script, num_keys, *args)
        if script in (redis_scripts.SUBMIT, redis_scripts.TRANSITION) and script not in lost:
            lost.add(script)
            raise RedisTimeoutError("Reply lost after the server ran the script")
        return answer

    monkeypatch.setattr(driver, "_run_script", drop_reply)
    dispatcher = Dispatcher(driver, config=backend.config)
    task = _Thread()
    with pytest.raises(ConnectionError):
        await dispatcher.dispatch(task, idempotency_key="lost")
    initial_id = task._task_id
    assert await dispatcher.dispatch(task, idempotency_key="lost") == initial_id
    claim = await store.claim("default")
    assert isinstance(claim, JobClaim)
    assert await store.start(claim) == 1
    assert await store.claim("default") is None
    row = await store.inspect(claim.task_id)
    assert row is not None and row["current_attempt"] == 1


@pytest.mark.parametrize("backend", ["redis"], indirect=True)
async def test_redis_preview_refuses_an_eviction_policy(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = backend.store
    assert isinstance(store, RedisJobStore)
    client = await store.ready()
    pipe = client.pipeline(transaction=False)
    execute = pipe.execute

    async def unsafe_settings():
        responses = await execute()
        for settings in responses:
            if "maxmemory-policy" in settings:
                settings["maxmemory-policy"] = "allkeys-lru"
        return responses

    monkeypatch.setattr(pipe, "execute", unsafe_settings)
    monkeypatch.setattr(client, "pipeline", lambda **kwargs: pipe)
    store._prepared = None
    with pytest.raises(RedisDurableConfigError, match="noeviction"):
        await store.ready()


@pytest.mark.parametrize("backend", ["redis"], indirect=True)
async def test_redis_prune_expires_a_cancelled_outcome_and_its_key(backend: _Backend) -> None:
    async with backend.client() as client:
        finished = await client.submit(_Thread(), idempotency_key="finished")
        delayed = await client.submit(_Thread(), delay=3600, idempotency_key="delayed")
        assert await finished.cancel() is TaskCancellation.CANCELLED
        assert await backend.store.prune(60, 1) == 0
        await asyncio.sleep(1.05)
        assert await backend.store.prune(1, 1) == 1
        with pytest.raises(TaskNotFoundError):
            await finished.status()
        assert (await client.submit(_Thread(), idempotency_key="finished")).id != finished.id
        assert (
            await client.submit(_Thread(), delay=3600, idempotency_key="delayed")
        ).id == delayed.id


@asynccontextmanager
async def _redis_process(executable: str, directory: Path) -> AsyncIterator[str]:
    socket = directory / "redis.sock"
    url = f"unix://{socket}"
    process = subprocess.Popen(
        [
            executable,
            "--port",
            "0",
            "--unixsocket",
            str(socket),
            "--unixsocketperm",
            "600",
            "--dir",
            str(directory),
            "--appendonly",
            "yes",
            "--appendfsync",
            "always",
            "--maxmemory-policy",
            "noeviction",
            "--save",
            "",
            "--logfile",
            str(directory / "redis.log"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        async with Redis.from_url(url) as redis, asyncio.timeout(5):
            while True:
                assert process.poll() is None, (directory / "redis.log").read_text()
                try:
                    if await maybe_await(redis.ping()):
                        break
                except RedisConnectionError:
                    await asyncio.sleep(0.03)
        yield url
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.wait, 5)


async def test_redis_aof_recovers_acknowledged_jobs_after_abrupt_server_restart() -> None:
    executable = shutil.which("redis-server")
    if executable is None or os.name != "posix":
        pytest.skip("Install redis-server on a POSIX host for the standalone AOF crash test")

    with TemporaryDirectory(prefix="aq-redis-", dir="/tmp") as temporary:
        directory = Path(temporary)
        async with _redis_process(executable, directory) as url:
            config = Config(
                driver="redis",
                task_signing_key=_SIGNING,
                redis=RedisConfig(url=url, durable_namespace="restart"),
            )
            driver = DriverFactory.create("redis", config)
            store = durable_job_store(driver)
            assert isinstance(store, RedisJobStore)
            try:
                async with RedisResultClient(config) as client:
                    settled = await client.submit(_Thread(), idempotency_key="retained")
                    worker = Worker(driver, concurrency=1, max_tasks=1, config=config)
                    await asyncio.wait_for(worker.start(handle_signals=False), timeout=6)
                    assert await settled.result(timeout=2) == 1
                    ready = [
                        await client.submit(_Thread(), idempotency_key=f"ready-{i}")
                        for i in range(32)
                    ]
                    pending = await client.submit(
                        _Recover().max_attempts(2).visibility_timeout(1), queue="recovery"
                    )
                    claim = await store.claim("recovery")
                    assert isinstance(claim, JobClaim)
                    assert await store.start(claim) == 1
                    assert await store.lease(claim, renew=True) is not None
                    delayed = await client.submit(_Thread(), delay=3600, idempotency_key="later")
            finally:
                await driver.disconnect()

        async with _redis_process(executable, directory), RedisResultClient(config) as client:
            recovered = await client.submit(_Thread(), idempotency_key="retained")
            assert recovered.id == settled.id and await recovered.result(timeout=2) == 1
            for index, handle in enumerate(ready):
                same = await client.submit(_Thread(), idempotency_key=f"ready-{index}")
                assert same.id == handle.id and await same.status() is TaskStatus.QUEUED
            assert (
                await client.submit(_Thread(), delay=3600, idempotency_key="later")
            ).id == delayed.id
            driver = DriverFactory.create("redis", config)
            worker = Worker(
                driver,
                queues=("recovery", "default"),
                concurrency=4,
                max_tasks=len(ready) + 1,
                config=config,
            )
            await asyncio.wait_for(worker.start(handle_signals=False), timeout=10)
            assert await client.handle(pending.id).result(timeout=2) == 2
            assert all(
                value == 1
                for value in await asyncio.gather(
                    *(client.handle(handle.id).result(timeout=2) for handle in ready)
                )
            )
