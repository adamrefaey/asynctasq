# Configuration

Set the driver and connection settings through [environment variables](environment-variables.md) or a `.env` in the working directory of each producer and worker. Both must point to the same backend and use compatible task message settings.

## Configuration functions

Use `init()` once during application startup. It loads the global configuration and initializes the event emitters. Pass overrides when the application needs to set a value in code.

```python
from asynctasq import RedisConfig, TaskDefaultsConfig, init

init(
    {
        "driver": "redis",
        "redis": RedisConfig(url="redis://localhost:6379", db=2),
        "task_defaults": TaskDefaultsConfig(max_attempts=4, retry_delay=15),
    }
)
```

Explicit values take precedence over process environment variables, then the local `.env`, then defaults. When overriding only part of a settings group, use its settings class, such as `RedisConfig(db=2)`, so its other fields can still load environment values.

`Config.get()` returns the process-wide configuration, loading it on first access. An `init(config_overrides=...)` call with overrides replaces that configuration. Apply overrides before creating dispatchers or workers. Use a separate `Config(...)` when constructing a worker or driver for a specific application. Pass the same object to `DriverFactory.create(config.driver, config)` and `Worker(config=config, ...)`. [Programmatic workers](running-workers.md#programmatic-workers)

## Settings groups

| Group | Settings class | Use |
| --- | --- | --- |
| `redis`, `postgres`, `mysql`, `rabbitmq`, `sqs` | `RedisConfig`, `PostgresConfig`, `MySQLConfig`, `RabbitMQConfig`, `SQSConfig` | Connection, TLS, and backend tuning. [Queue drivers](queue-drivers.md) |
| `task_defaults` | `TaskDefaultsConfig` | Default queue, max attempts, retry delay, and strategy. [Task configuration](task-definitions.md#task-configuration) |
| `events` | `EventsConfig` | Enable logging and optionally publish events to Redis. [Monitoring](monitoring.md) |
| `repository` | `RepositoryConfig` | Keep completed records on Redis, PostgreSQL, MySQL, and RabbitMQ when `keep_completed_tasks=True`. The default removes completed deliveries. |
| `process_pool` | `ProcessPoolConfig` | Holds pool settings. Pass them explicitly to `Worker` to apply them. [Process pool configuration](#process-pool-configuration) |

Use `task_modules` to specify importable task modules on the worker. Use `task_signing_key` and `max_task_payload_bytes` consistently on producers, workers, and monitoring processes. [Task message settings](environment-variables.md#task-message-settings)

For an application-managed SQLAlchemy engine or a worker-managed Tortoise context, see [ORM integrations](orm-integrations.md).

## Process pool configuration

The CLI worker uses the default process pools. To customize them, pass `process_pool_size` and `process_pool_max_tasks_per_child` when constructing `Worker`. If you load settings from `ASYNCTASQ_PROCESS_POOL_*`, pass `config.process_pool.size` and `config.process_pool.max_tasks_per_child` to those parameters.

The sync and async pools are separate. Each uses available CPU count by default, capped at 61 on Windows. On Windows an explicit size must be between 1 and 61. Async child processes reuse a loop created by the pool initializer.

The effective recycling default is 100 tasks per child when supported. AsyncTasQ disables recycling limits above one on CPython 3.12, 3.13 before 3.13.15, and 3.14 before 3.14.7. Pool health reports `recycling_enabled`. [CPython issue 115634](https://github.com/python/cpython/issues/115634)
