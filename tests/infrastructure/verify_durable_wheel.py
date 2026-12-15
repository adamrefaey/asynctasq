"""Run the durable results example from an installed wheel in separate processes."""

import argparse
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import distribution
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asynctasq
from asynctasq.drivers._postgres_job_schema import PostgresJobSchema

_PYTHON = (sys.executable, "-E", "-s")
_CLI = ("-m", "asynctasq")
_EXAMPLE = Path(__file__).resolve().parents[2] / "docs" / "examples" / "postgres_results"


def run_child(
    directory: Path, env: dict[str, str], *args: str, expect: int = 0
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        [*_PYTHON, *args],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == expect, (args, completed.stdout, completed.stderr)
    return completed


@contextmanager
def running_worker(directory: Path, env: dict[str, str]) -> Iterator[None]:
    log = directory / "worker.log"
    with log.open("w", encoding="utf-8") as output:
        worker = subprocess.Popen(
            [*_PYTHON, *_CLI, "worker", "--task-module", "report_tasks", "--concurrency", "1"],
            cwd=directory,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            yield
        except Exception:
            print(log.read_text(encoding="utf-8"), file=sys.stderr)
            raise
        finally:
            if worker.poll() is None:
                worker.terminate()
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
                raise
    assert worker.returncode == 0, log.read_text(encoding="utf-8")


def verify_jobs(directory: Path, env: dict[str, str], backend: str) -> None:
    demo = ("demo.py", "--driver", backend)
    submit = (*demo, "submit", "--key", "wheel-report", "2", "3", "5")
    success_id = str(UUID(run_child(directory, env, *submit).stdout.strip()))
    assert run_child(directory, env, *submit).stdout.strip() == success_id
    inspect = (*_CLI, "tasks", "inspect", "--driver", backend)
    queued = json.loads(run_child(directory, env, *inspect, success_id).stdout)
    assert (queued["task_id"], queued["status"], queued["current_attempt"]) == (
        success_id,
        "queued",
        0,
    )
    with running_worker(directory, env):
        reader = run_child(directory, env, *demo, "result", success_id)
        assert json.loads(reader.stdout) == {"count": 3, "total": 10}
        if backend == "postgres":
            verify_worker_health(directory, env)

    cancelled_id = str(UUID(run_child(directory, env, *demo, "submit", "10").stdout.strip()))
    cancellation = run_child(
        directory, env, *_CLI, "tasks", "cancel", "--driver", backend, cancelled_id
    )
    assert json.loads(cancellation.stdout) == {"task_id": cancelled_id, "status": "cancelled"}
    cancelled = run_child(directory, env, *demo, "result", cancelled_id, expect=1)
    assert "was cancelled" in cancelled.stderr

    failed_id = str(UUID(run_child(directory, env, *demo, "submit").stdout.strip()))
    with running_worker(directory, env):
        failure = run_child(directory, env, *demo, "result", failed_id, expect=1)
        assert "execution_error" in failure.stderr

    # A fresh reader can reopen the first result after the worker restart and shutdown.
    reopened = run_child(directory, env, *demo, "result", success_id)
    assert json.loads(reopened.stdout) == {"count": 3, "total": 10}
    if backend == "postgres":
        verify_postgres_history(directory, env, success_id)
    inspected = json.loads(run_child(directory, env, *inspect, failed_id).stdout)
    assert (inspected["status"], inspected["error_code"]) == ("failed", "execution_error")
    assert set(inspected) == {
        "task_id",
        "task_name",
        "queue",
        "status",
        "current_attempt",
        "max_attempts",
        "created_at",
        "available_at",
        "finished_at",
        "error_code",
        "error_message",
    }
    missing = run_child(directory, env, *inspect, str(uuid4()), expect=1)
    assert not missing.stdout and "Unknown durable task ID" in missing.stderr


def verify_worker_health(directory: Path, env: dict[str, str]) -> None:
    deadline = monotonic() + 5
    while True:
        report = json.loads(run_child(directory, env, *_CLI, "tasks", "workers").stdout)
        if report["workers"]:
            [worker] = report["workers"]
            assert worker["queues"] == ["default"]
            return
        assert monotonic() < deadline, "Worker heartbeat did not become visible"
        sleep(0.1)


def verify_postgres_history(directory: Path, env: dict[str, str], task_id: str) -> None:
    run_child(
        directory,
        env,
        "-c",
        """
import asyncio
import sys
from asynctasq import PostgresResultClient

async def main():
    async with PostgresResultClient() as client:
        first = await client.read_events(sys.argv[1], limit=1)
        assert [event.kind for event in first.events] == ["submitted"]
        resumed = await client.handle(sys.argv[1]).read_events(after=first.next_cursor)
        assert [event.kind for event in resumed.events] == ["started", "succeeded"]
        assert resumed.complete

asyncio.run(main())
""",
        task_id,
    )


async def drop_postgres_fixture(dsn: str, table: str) -> None:
    import asyncpg

    connection = await asyncpg.connect(dsn, timeout=10)
    try:
        schema = PostgresJobSchema(table, "task_queue", "dead_letter_queue")
        await connection.execute(
            f'DROP TABLE IF EXISTS "{schema.event_table}", "{table}", "{schema.worker_table}"',
            timeout=10,
        )
        await connection.execute(f'DROP FUNCTION IF EXISTS "{schema.event_function}"()', timeout=10)
    finally:
        await connection.close(timeout=10)


async def drop_redis_fixture(url: str, namespace: str) -> None:
    from redis.asyncio import Redis

    async with Redis.from_url(url) as client:
        async for key in client.scan_iter(match=f"asynctasq:durable:v1:{namespace}:*"):
            await client.delete(key)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", choices=("postgres", "redis"))
    backend = parser.parse_args().backend
    installed = distribution("asynctasq")
    origin = json.loads(installed.read_text("direct_url.json") or "{}")
    assert "archive_info" in origin and urlsplit(origin["url"]).path.endswith(".whl"), origin
    assert asynctasq.__file__ is not None
    assert (
        Path(asynctasq.__file__).resolve()
        == Path(str(installed.locate_file("asynctasq/__init__.py"))).resolve()
    )

    fixture = f"wheel_smoke_{uuid4().hex}"
    env = {
        **os.environ,
        "ASYNCTASQ_DRIVER": backend,
        "ASYNCTASQ_TASK_DEFAULTS_QUEUE": "default",
        "ASYNCTASQ_TASK_SIGNING_KEY": "11" * 32,
        "ASYNCTASQ_EVENTS_ENABLE_ALL": "false",
    }
    if backend == "postgres":
        dsn = os.getenv("ASYNCTASQ_POSTGRES_DSN", "postgresql://test:test@127.0.0.1:5432/test_db")
        env.update(
            ASYNCTASQ_POSTGRES_DSN=dsn,
            ASYNCTASQ_POSTGRES_DURABLE_TABLE=fixture,
            ASYNCTASQ_POSTGRES_MIN_POOL_SIZE="1",
            ASYNCTASQ_POSTGRES_MAX_POOL_SIZE="2",
        )
    else:
        url = os.getenv("ASYNCTASQ_REDIS_URL", "redis://127.0.0.1:6379")
        env.update(ASYNCTASQ_REDIS_URL=url, ASYNCTASQ_REDIS_DURABLE_NAMESPACE=fixture)

    with TemporaryDirectory(prefix="asynctasq-wheel-") as temp:
        directory = Path(temp)
        for filename in ("demo.py", "report_tasks.py"):
            shutil.copyfile(_EXAMPLE / filename, directory / filename)
        try:
            if backend == "postgres":
                run_child(directory, env, *_CLI, "migrate")
            verify_jobs(directory, env, backend)
        finally:
            if backend == "postgres":
                asyncio.run(drop_postgres_fixture(env["ASYNCTASQ_POSTGRES_DSN"], fixture))
            else:
                asyncio.run(drop_redis_fixture(env["ASYNCTASQ_REDIS_URL"], fixture))
    print(f"Verified {backend} producer, worker, and reader processes from the installed wheel")


if __name__ == "__main__":
    main()
