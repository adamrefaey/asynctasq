# Retrieve task results from PostgreSQL

This example submits a report in one process, runs it in a worker, and retrieves its stored return
value in another process. Use the PostgreSQL extra from a wheel built with durable jobs support.
The [test service](../../tests/infrastructure/README.md) provides the local database used below.

From [the example directory](postgres_results/), configure both terminals with these settings.
Use the same Python installation in both.

```sh
export ASYNCTASQ_DRIVER=postgres
export ASYNCTASQ_POSTGRES_DSN=postgresql://test:test@127.0.0.1:5432/test_db
export ASYNCTASQ_POSTGRES_DURABLE_TABLE=report_jobs_demo
```

Migrate and start a worker in the first terminal.

```sh
python -m asynctasq migrate
python -m asynctasq worker --task-module report_tasks
```

In the second terminal, submit a job, retrieve its result, and inspect its metadata.

```sh
task_id=$(python demo.py submit --key sample-report 2 3 5)
python demo.py result "$task_id"
python -m asynctasq tasks inspect "$task_id"
```

The result is `{"count": 3, "total": 10}`. Keep the task ID and rerun the result command
after stopping or restarting the worker to read the same stored outcome. Repeating the
submission with the same key and inputs returns the same ID. Run `python demo.py submit`
without any values to see how a failed report is returned to the reader.

## Use the Python API

```python
from report_tasks import build_report

from asynctasq import PostgresResultClient


async def submit_report() -> str:
    async with PostgresResultClient() as client:
        handle = await client.submit(build_report([2, 3, 5]), idempotency_key="sample-report")
        return handle.id


async def read_report(task_id: str) -> dict[str, int]:
    async with PostgresResultClient() as client:
        handle = client.handle(task_id)
        return await handle.result(timeout=15)
```

`submit()` targets the client's configured PostgreSQL table. `handle.status()` reads a
`TaskStatus` value and `client.inspect(task_id)` returns a metadata snapshot. Both work before
the task finishes. A fresh client can reopen the UUID using the same table and serializer.

- A successful task returns the stored value, including `None`.
- A failed task raises `TaskFailedError` with `code` and `summary`.
- An invalid or unavailable task ID raises `TaskNotFoundError`.
- A wait deadline raises `TaskResultTimeoutError`. The worker can still finish the task.
- A result the configured codec cannot decode raises `TaskResultDecodeError`.

Use an async context manager or call `await client.aclose()` to release the PostgreSQL pool.
[Durable lifecycle and rollout](../postgres-job-lifecycle.md)
