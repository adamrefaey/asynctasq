# Task definitions

Define tasks at module scope in a module such as `myapp.tasks` that both the producer and worker can import. List it in `ASYNCTASQ_TASK_MODULES`, pass `--task-module`, or import it in the worker application. Keep the producer entry point separate. [Worker setup](running-workers.md)

## Function-based tasks

Decorate a function with `@task`. Calling the decorated function builds a task instance. Await its `dispatch()` method to enqueue it. The return value of `dispatch()` is a task ID.

```python
from asynctasq import task


@task(queue="reports", max_attempts=3, timeout=30)
async def summarize(report_id: str) -> None:
    print(f"Processing {report_id}", flush=True)
```

With the task imported, call `await summarize("daily").dispatch()` from your producer. The worker must listen on `reports`. [Complete function example](examples/function-based-tasks.md)

## Class-based tasks

Subclass a task type and implement `execute()`. Keyword arguments to the inherited constructor become task attributes. Configure class defaults with a `TaskConfig` dictionary.

```python
from asynctasq import AsyncTask, TaskConfig


class SummarizeReport(AsyncTask):
    config: TaskConfig = {"queue": "reports", "timeout": 30}
    report_id: str

    async def execute(self) -> None:
        print(f"Processing {self.report_id}", flush=True)
```

Dispatch it with `await SummarizeReport(report_id="daily").dispatch()`. A custom constructor must accept the task's serialized public attributes as keyword arguments. Pass the inputs to `super().__init__()` and keep derived scratch values private so the worker can recompute them. [Complete class example](examples/class-based-tasks.md)

## Task types and execution modes

| Workload | Decorated function | Class | Execution |
| --- | --- | --- | --- |
| Async I/O | `async def` with `@task` | `AsyncTask` | Worker event loop |
| Blocking I/O | `def` with `@task` | `SyncTask` | Thread pool |
| CPU-bound synchronous code | `def` with `@task(process=True)` | `SyncProcessTask` | Process pool |
| CPU-bound code with an async API | `async def` with `@task(process=True)` | `AsyncProcessTask` | Event loop in a child process |

Use public keyword names that leave task methods and attributes available. For example, use `report_id` and `request_timeout`, since `config` and `timeout` are reserved. Pass serializable inputs such as IDs and small value objects. Initialize clients needed by process tasks in the child process. Keep task outputs picklable when crossing a process boundary. Retain task outputs with the opt-in PostgreSQL results client or a durable store in your application. [Durable PostgreSQL results](examples/postgres-results.md)

## Task configuration

Class tasks inherit global defaults for `queue`, `max_attempts`, and `retry_delay`. A class's `config` overrides those values. Function tasks use the defaults in the decorator signature. Set decorator arguments or chain task methods to change them. Chaining overrides both forms for a single dispatch.

| Setting | Default | Override |
| --- | --- | --- |
| `queue` | `default` | `on_queue(name)` |
| `max_attempts` | `3` total attempts | `max_attempts(n)`. Use 1 to disable automatic task retries. |
| `retry_delay` | 60 seconds | `retry_after(seconds)` |
| `timeout` | Unset | `timeout(seconds)`, or `None` for no execution timeout |
| `visibility_timeout` | 3,600 seconds | `visibility_timeout(seconds)` |
| `driver` | Global driver | Set `driver` in the class config or decorator. Choose a backend name or a driver on the same loop. |
| Initial dispatch delay | 0 seconds | `delay(seconds)` |

This producer enqueues the task in `reports` with an initial delay of 15 seconds and automatic task retries disabled.

```python
async def enqueue_report() -> str:
    return await summarize("daily").delay(15).max_attempts(1).dispatch()
```

Worker settings choose the retry strategy (`exponential` or `fixed`). The task's encoded settings carry its delay and attempt limits. Include identifiers for application-level tracing as task arguments so they reach the worker. [Retry lifecycle](error-handling-architecture.md)

### Visibility timeout

Redis, PostgreSQL, MySQL, and SQS may redeliver an unsettled task after the visibility timeout. Leave enough time for execution, cancellation, and settlement. Code in a thread or subprocess can keep running after an execution timeout. Keep side effects idempotent. [Execution timeouts](error-handling-architecture.md#execution-timeout-and-redelivery) · [Driver recovery](queue-drivers.md)
