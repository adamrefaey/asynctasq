# Function-based task example

Use a decorated function for a task that needs a callable and a dispatch configuration. This example enqueues async and CPU-bound work on the same queue.

Install the [Redis extra](../installation.md) and start a local Redis server. Save the following as `report_tasks.py`.

```python
from math import isqrt

from asynctasq import task


@task(queue="reports", retry_delay=15, timeout=30)
async def summarize(report_id: str) -> None:
    print(f"Processing {report_id}", flush=True)


@task(queue="reports", process=True, timeout=30)
def count_primes(limit: int) -> None:
    count = sum(
        all(value % divisor for divisor in range(2, isqrt(value) + 1))
        for value in range(2, limit + 1)
    )
    print(f"{count} primes through {limit}", flush=True)
```

`summarize` runs on the worker loop. `count_primes` runs in a child process. A synchronous function decorated without `process=True` runs in a thread and suits blocking I/O.

Save the producer as `produce_reports.py`.

```python
from asynctasq import init, run

from report_tasks import count_primes, summarize


async def main() -> None:
    init()
    print(await summarize("daily").delay(1).dispatch())
    print(await count_primes(10_000).dispatch())


if __name__ == "__main__":
    run(main())
```

Start a worker and run the producer in another terminal from the same directory.

```sh
uv run python -m asynctasq worker --task-module report_tasks --queues reports
```

```sh
uv run python produce_reports.py
```

The producer prints two task IDs. The worker prints `Processing daily` and `1229 primes through 10000` when the jobs run. Use the same Redis connection settings in both processes.

Choose a [class-based task](class-based-tasks.md) when you need to customize `should_retry()` or `failed()`. See [task definitions](../task-definitions.md) for dispatch settings and execution modes.
