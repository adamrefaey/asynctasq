# Running workers

A worker consumes tasks from the backend selected in its [configuration](environment-variables.md). Install the same task code and import its modules on the worker before accepting work.

## CLI workers

Set the backend and task modules in the process environment or in `.env`.

```dotenv
ASYNCTASQ_DRIVER=redis
ASYNCTASQ_REDIS_URL=redis://localhost:6379
ASYNCTASQ_TASK_MODULES=["myapp.tasks"]
```

Start the worker from your project directory. Running the CLI as a Python module makes task files in that directory importable.

```sh
uv run python -m asynctasq worker --queues high,default --concurrency 10
```

Use repeatable `--task-module MODULE` flags to replace the configured list for that invocation. Include modules defining tasks and ORM models, or make sure the listed modules import those definitions. [CLI reference](cli-reference.md#worker-command)

The worker checks queues in order each time it has an available execution slot. A busy first queue can delay later queues. Run separate worker processes and assign them separate queues when workloads need independent capacity. A worker that listens to one SQS queue uses a one-second receive wait to reduce empty polling.

## Programmatic workers

Pass a driver and the matching `Config` to `Worker`. This script consumes the `app_tasks` task from the [README quick start](../README.md#quick-start) and exits after one terminal task outcome.

```python
from asynctasq import Config, DriverFactory, Worker, init, run


async def main() -> None:
    init({"task_modules": ("app_tasks",)})
    config = Config.get()
    worker = Worker(
        queue_driver=DriverFactory.create(config.driver, config),
        queues=["default"],
        concurrency=1,
        max_tasks=1,
        config=config,
    )
    await worker.start()


if __name__ == "__main__":
    run(main())
```

| Option | Default and behavior |
| --- | --- |
| `queues` | `["default"]`, in polling order |
| `concurrency` | 10, positive |
| `max_tasks` | `None` for continuous polling. Counts completed outcomes, cancellations settled by this worker, and invalid messages rejected before execution. Requeued deliveries leave the count unchanged. Zero skips polling. |
| `heartbeat_interval` | 60 seconds, positive and finite |
| `worker_id` | Generated identifier |
| `serializer` | `MsgspecSerializer`. Use a compatible serializer on the producer. |
| `process_pool_size`, `process_pool_max_tasks_per_child` | Optional overrides for the worker's process pools. [Pool sizing and limits](configuration.md#process-pool-configuration) |

The worker connects its driver and releases resources when it exits. `worker.get_health_status()` reports its current task counts and process-pool state. Use [monitoring](monitoring.md) to observe workers from another process.

## Shutdown and recovery

Use Ctrl+C for a foreground worker. In production, use a supervisor that restarts workers and gives them time to drain. On the main thread with a loop that supports signal handlers, the worker handles SIGINT and SIGTERM.

For embedded workers, run `worker.start(handle_signals=False)` in the host event loop. On application shutdown, cancel and await the worker task so it can return a delivery claimed during shutdown, settle running tasks, and flush buffered events. Allow time for those operations before the supervisor kills the process. [Event-loop integration](event-loop-integration.md)

Retries, visibility leases, and terminal failures depend on the backend. [Retry lifecycle](error-handling-architecture.md) · [Driver recovery](queue-drivers.md)

Durable PostgreSQL and standalone Redis preview workers keep renewing live claims during drain
until their deliveries settle. The execution timeout still controls the task separately. Loss of
the lease stops fenced settlement and asks native asyncio work to stop. A durable PostgreSQL
worker keeps reporting its draining state until its in-flight jobs settle. [Durable lifecycle](postgres-job-lifecycle.md#state-and-ownership)
