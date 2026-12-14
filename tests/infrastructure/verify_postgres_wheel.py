"""Run the durable PostgreSQL example from an installed wheel in separate processes."""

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
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg

import asynctasq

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


def verify_jobs(directory: Path, env: dict[str, str]) -> None:
    submit = ("demo.py", "submit", "--key", "wheel-report", "2", "3", "5")
    success_id = str(UUID(run_child(directory, env, *submit).stdout.strip()))
    assert run_child(directory, env, *submit).stdout.strip() == success_id
    queued = json.loads(run_child(directory, env, *_CLI, "tasks", "inspect", success_id).stdout)
    assert (queued["task_id"], queued["status"], queued["current_attempt"]) == (
        success_id,
        "queued",
        0,
    )
    with running_worker(directory, env):
        reader = run_child(directory, env, "demo.py", "result", success_id)
        assert json.loads(reader.stdout) == {"count": 3, "total": 10}

    failed_id = str(UUID(run_child(directory, env, "demo.py", "submit").stdout.strip()))
    with running_worker(directory, env):
        failure = run_child(directory, env, "demo.py", "result", failed_id, expect=1)
        assert "execution_error" in failure.stderr

    # A fresh reader can reopen the first result after the worker restart and shutdown.
    reopened = run_child(directory, env, "demo.py", "result", success_id)
    assert json.loads(reopened.stdout) == {"count": 3, "total": 10}
    inspected = json.loads(run_child(directory, env, *_CLI, "tasks", "inspect", failed_id).stdout)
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
    missing = run_child(directory, env, *_CLI, "tasks", "inspect", str(uuid4()), expect=1)
    assert not missing.stdout and "Unknown durable task ID" in missing.stderr


async def drop_fixture(dsn: str, table: str) -> None:
    connection = await asyncpg.connect(dsn, timeout=10)
    try:
        await connection.execute(f'DROP TABLE IF EXISTS "{table}"', timeout=10)
    finally:
        await connection.close(timeout=10)


def main() -> None:
    installed = distribution("asynctasq")
    origin = json.loads(installed.read_text("direct_url.json") or "{}")
    assert "archive_info" in origin and urlsplit(origin["url"]).path.endswith(".whl"), origin
    assert asynctasq.__file__ is not None
    assert (
        Path(asynctasq.__file__).resolve()
        == Path(str(installed.locate_file("asynctasq/__init__.py"))).resolve()
    )

    dsn = os.getenv("ASYNCTASQ_POSTGRES_DSN", "postgresql://test:test@127.0.0.1:5432/test_db")
    table = f"wheel_smoke_{uuid4().hex}"
    env = {
        **os.environ,
        "ASYNCTASQ_DRIVER": "postgres",
        "ASYNCTASQ_POSTGRES_DSN": dsn,
        "ASYNCTASQ_POSTGRES_DURABLE_TABLE": table,
        "ASYNCTASQ_POSTGRES_MIN_POOL_SIZE": "1",
        "ASYNCTASQ_POSTGRES_MAX_POOL_SIZE": "2",
        "ASYNCTASQ_TASK_DEFAULTS_QUEUE": "default",
        "ASYNCTASQ_TASK_SIGNING_KEY": "11" * 32,
        "ASYNCTASQ_EVENTS_ENABLE_ALL": "false",
    }
    with TemporaryDirectory(prefix="asynctasq-wheel-") as temp:
        directory = Path(temp)
        for filename in ("demo.py", "report_tasks.py"):
            shutil.copyfile(_EXAMPLE / filename, directory / filename)
        run_child(directory, env, *_CLI, "migrate")
        try:
            verify_jobs(directory, env)
        finally:
            asyncio.run(drop_fixture(dsn, table))
    print(
        "Verified installed wheel with separate PostgreSQL producer, worker, and reader processes"
    )


if __name__ == "__main__":
    main()
