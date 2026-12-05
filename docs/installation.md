# Installation

AsyncTasQ requires Python 3.12 or later. Install the extra for the queue backend you use on both producers and workers. For the default Redis backend, add `redis` and provide a running Redis server.

```sh
uv add "asynctasq[redis]"
```

With pip, run the equivalent command in your virtual environment.

```sh
python -m pip install "asynctasq[redis]"
```

## Extras

| Extra | What it installs |
| --- | --- |
| `redis`, `postgres`, `mysql`, `rabbitmq`, `sqs` | Client dependencies for the corresponding [queue driver](queue-drivers.md) |
| `sqlalchemy`, `django`, `tortoise` | Integration with the corresponding [ORM](orm-integrations.md). Install its database client separately if needed. |
| `fastapi` | [FastAPI integration](framework-integrations.md). Install an ASGI server separately. |
| `monitor` | Redis client for [event publication](monitoring.md) when using another backend |
| `fast-loop` | uvloop on Linux and macOS or Winloop on Windows, on CPython. AsyncTasQ's runner uses standard asyncio when the accelerator is absent. |
| `all` | All extras, including `fast-loop` on supported platforms |

Combine the extras you need in one requirement, for example `uv add "asynctasq[postgres,fastapi]"`. Add `fast-loop` to opt into acceleration for [AsyncTasQ-managed loops](event-loop-integration.md).

After installing, [configure your backend](environment-variables.md), [define a task](task-definitions.md), and [start a worker](running-workers.md). For a tested end-to-end Redis example, see the [quick start](../README.md#quick-start).
