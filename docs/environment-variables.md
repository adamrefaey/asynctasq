# Environment variables

Run `python -m asynctasq publish` to write an editable `.env.example`, or create a `.env` in the directory where the process starts. AsyncTasQ reads that file directly. Process environment variables override it. Keep credentials in a secret store or inject them into the process environment. [Configuration precedence](configuration.md#configuration-functions)

All names below begin with `ASYNCTASQ_`. The [packaged template](../src/asynctasq/.env.example) contains sample values.

## Core settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `ASYNCTASQ_DRIVER` | `redis` | Select `redis`, `postgres`, `mysql`, `rabbitmq`, or `sqs`. |
| `ASYNCTASQ_TASK_MODULES` | `[]` | JSON array of importable module names, for example `["myapp.tasks", "myapp.models"]`. The worker imports them at startup. |
| `ASYNCTASQ_TELEMETRY_ENABLED` | `false` | Enable the optional OpenTelemetry instrumentation with the application's providers. [Telemetry setup](monitoring.md#opentelemetry) |

### Task message settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `ASYNCTASQ_TASK_SIGNING_KEY` | Unset | HMAC key. Generate 32 random bytes and encode them as 64 hexadecimal characters. |
| `ASYNCTASQ_MAX_TASK_PAYLOAD_BYTES` | `16777216` (16 MiB) | Positive maximum encoded task size, including the signature. Choose a value within the broker's message limit after transport encoding. |

Configure all parties that write or decode queued tasks consistently. Drain the affected queues before changing signing settings. [Queue security](best-practices.md#queue-security)

## Redis

| Variable | Default |
| --- | --- |
| `ASYNCTASQ_REDIS_URL` | `redis://localhost:6379` |
| `ASYNCTASQ_REDIS_PASSWORD` | Unset |
| `ASYNCTASQ_REDIS_DB` | `0` |
| `ASYNCTASQ_REDIS_MAX_CONNECTIONS` | `100` |
| `ASYNCTASQ_REDIS_WARMUP_CONNECTIONS` | `0` |
| `ASYNCTASQ_REDIS_DELAYED_TASK_INTERVAL` | `1.0` seconds |
| `ASYNCTASQ_REDIS_DURABLE_NAMESPACE` | Unset. Enables the standalone durable preview when set. |

Use a database number from 0 to 15. A database selected in the URL takes precedence over `ASYNCTASQ_REDIS_DB`. Use `rediss://` for a TLS endpoint. [Redis driver](queue-drivers.md#redis-driver) · [Durable preview requirements](redis-durable-preview.md)

## PostgreSQL and MySQL

Use the `ASYNCTASQ_POSTGRES_` or `ASYNCTASQ_MYSQL_` prefix.

| Suffix | Default |
| --- | --- |
| `DSN` | `postgresql://test:test@localhost:5432/test_db` or `mysql://test:test@localhost:3306/test_db` |
| `QUEUE_TABLE` | `task_queue` |
| `DEAD_LETTER_TABLE` | `dead_letter_queue` |
| `MIN_POOL_SIZE` | `10` |
| `MAX_POOL_SIZE` | `10` |
| `WARMUP_CONNECTIONS` | `0` |

Set the DSN explicitly outside local tests. Both pool sizes must be positive and the minimum must be at most the maximum. [SQL setup and TLS](queue-drivers.md#sql-schema-setup)

Set `ASYNCTASQ_POSTGRES_DURABLE_TABLE` to opt in to durable PostgreSQL jobs. It defaults to unset. Use a dedicated table name and the same setting on the producer, migration command, and worker. [Durable PostgreSQL jobs](postgres-job-lifecycle.md#enable-durable-jobs)

## RabbitMQ

| Variable | Default |
| --- | --- |
| `ASYNCTASQ_RABBITMQ_URL` | `amqp://guest:guest@localhost:5672/` |
| `ASYNCTASQ_RABBITMQ_EXCHANGE_NAME` | `asynctasq` |
| `ASYNCTASQ_RABBITMQ_PREFETCH_COUNT` | `1` |
| `ASYNCTASQ_RABBITMQ_DELAYED_TASK_INTERVAL` | `1.0` seconds |

AsyncTasQ workers fetch messages with `basic.get`. Set worker concurrency to control concurrent execution. [RabbitMQ driver](queue-drivers.md#rabbitmq-driver)

## Amazon SQS

| Variable | Default | Purpose |
| --- | --- | --- |
| `ASYNCTASQ_SQS_REGION` | `us-east-1` | AWS region. |
| `ASYNCTASQ_SQS_QUEUE_URL_PREFIX` | Unset | Optional account URL such as `https://sqs.us-east-1.amazonaws.com/123456789012`. The driver appends the queue name. |
| `ASYNCTASQ_SQS_ENDPOINT_URL` | Unset | Custom service endpoint. Use HTTPS or local HTTP on loopback. |
| `ASYNCTASQ_SQS_AWS_ACCESS_KEY_ID` | Unset | Explicit access key ID when needed. |
| `ASYNCTASQ_SQS_AWS_SECRET_ACCESS_KEY` | Unset | Explicit secret access key when needed. |

Leave both explicit credential settings unset to use the AWS SDK credential chain, for example a workload role. [SQS driver](queue-drivers.md#aws-sqs-driver)

## Runtime settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `ASYNCTASQ_TASK_DEFAULTS_QUEUE` | `default` | Queue for class tasks without a queue override. Set worker queues with `--queues`. |
| `ASYNCTASQ_TASK_DEFAULTS_MAX_ATTEMPTS` | `3` | Default total attempts for class tasks, including the first execution. |
| `ASYNCTASQ_TASK_DEFAULTS_RETRY_DELAY` | `60` seconds | Default base delay for class task retries and SQL driver requeues. |
| `ASYNCTASQ_TASK_DEFAULTS_RETRY_STRATEGY` | `exponential` | Worker retry policy. Also accepts `fixed`. |
| `ASYNCTASQ_EVENTS_ENABLE_ALL` | `false` | Enable event emission. |
| `ASYNCTASQ_EVENTS_ENABLE_EVENT_EMITTER_REDIS` | `false` | Publish events to Redis when event emission is enabled. |
| `ASYNCTASQ_EVENTS_REDIS_URL` | Unset | Event publisher URL. Falls back to `ASYNCTASQ_REDIS_URL`. Supply Redis event credentials in the URL. |
| `ASYNCTASQ_EVENTS_CHANNEL` | `asynctasq:events` | Pub/Sub channel. |
| `ASYNCTASQ_REPOSITORY_KEEP_COMPLETED_TASKS` | `false` | Retain completed records on Redis, PostgreSQL, MySQL, and RabbitMQ. |
| `ASYNCTASQ_PROCESS_POOL_SIZE` | Unset | Value for `Config.process_pool.size`. Apply it through the `Worker` constructor. |
| `ASYNCTASQ_PROCESS_POOL_MAX_TASKS_PER_CHILD` | Unset | Value for `Config.process_pool.max_tasks_per_child`. Apply it through the `Worker` constructor. |
| `ASYNCTASQ_TORTOISE_ORM` | Unset | Optional JSON object for [worker-managed Tortoise setup](orm-integrations.md#tortoise-orm). |

Execution and visibility timeouts are [per-task settings](task-definitions.md#task-configuration). See the [process pool guide](configuration.md#process-pool-configuration) for effective defaults and platform limits.
