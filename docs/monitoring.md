# Monitoring

AsyncTasQ exposes queue snapshots and optional lifecycle events. Queue metrics come from the driver. Events describe activity as it happens.

## Lifecycle events

Enable event emission on the producer and worker. The logging emitter writes INFO-level records. For Redis Pub/Sub, install the `monitor` extra or the `redis` extra and enable the Redis emitter as well.

```dotenv
ASYNCTASQ_EVENTS_ENABLE_ALL=true
ASYNCTASQ_EVENTS_ENABLE_EVENT_EMITTER_REDIS=true
ASYNCTASQ_EVENTS_REDIS_URL=redis://localhost:6379
ASYNCTASQ_EVENTS_CHANNEL=asynctasq:events
```

Call `init()` at application startup. The CLI worker initializes its event registry from the environment. Subscribe to the configured channel and decode each message's `data` with `msgspec.msgpack.decode()`. The event contains a string `event_type` and an ISO 8601 `timestamp`.

| Source | Events | Fields |
| --- | --- | --- |
| Producer and task execution | `task_enqueued`, `task_started`, `task_completed`, `task_reenqueued`, `task_failed`, `task_cancelled` | `task_id`, `task_name`, `queue`, `worker_id`, `attempt`, and optional duration or error details |
| Worker lifecycle | `worker_online`, `worker_heartbeat`, `worker_offline` | `worker_id`, `hostname`, and event-specific fields such as queues, active count, and processed count |

Use heartbeats to estimate worker liveness. They default to 60 seconds. A completion event describes task execution and can precede acknowledgment of the delivery.

Pub/Sub delivers to connected subscribers. Each AsyncTasQ event loop buffers up to 1,024 pending events and can drop excess events if emitters fall behind. Shutdown flushes the buffer within a bounded wait. Use durable application records for any history you must retain, and restrict access to event channels because failure records can contain exceptions and tracebacks.

To publish elsewhere, implement the async `emit()` and `close()` methods of `EventEmitter`. Register the emitter with `init(event_emitters=[...])` in an application that has event emission enabled. [Environment settings](environment-variables.md#runtime-settings)

## OpenTelemetry

Install `asynctasq[telemetry]` and set `ASYNCTASQ_TELEMETRY_ENABLED=true`, or pass
`Config(telemetry_enabled=True)`. Configure your application's OpenTelemetry tracer and meter
providers with its SDK or agent. AsyncTasQ uses those providers for single-job `send` and
`process` spans. Producers with task signing enabled include a W3C version 00 `traceparent`
in the authenticated envelope. Each attempt creates a consumer span with a link to that trace.
The worker validates the envelope before using tracing fields. It forwards only `traceparent`
from the OpenTelemetry context.

Use `get_task_context()` inside managed execution to read the task ID, queue, attempt number,
and optional correlation ID. A task can supply `TaskConfig["correlation_id"]` with up to 128
printable ASCII characters. New child submissions inherit an active attempt's correlation ID
when they have none of their own. Use task signing to authenticate producer-supplied metadata.
Correlation IDs and trace headers are excluded from keyed submission fingerprints. Thread tasks
receive the active context through `asyncio.to_thread()`.
The worker measures process-based attempts in the parent process. Their child processes own
their own telemetry providers and execution context. [Messaging span conventions](https://opentelemetry.io/docs/specs/semconv/messaging/messaging-spans/)

| Metric | Meaning |
| --- | --- |
| `messaging.process.duration` | Seconds spent executing a managed attempt. |
| `asynctasq.queue.wait.duration` | Seconds from eligibility to claim using the PostgreSQL or Redis durable store clock. |
| `asynctasq.job.retries` | Execution retries successfully scheduled by the worker. |
| `asynctasq.job.lease_losses` | Claims a durable worker abandoned after observing loss of ownership. |
| `asynctasq.queue.oldest_ready.age` | Age in seconds of the oldest ready PostgreSQL job seen in a heartbeat sample of up to 64 configured queues. |

Metric attributes use backend and operation names plus bounded error codes. Spans omit task
inputs, results, queue names, and exception text. [Messaging metrics](https://opentelemetry.io/docs/specs/semconv/messaging/messaging-metrics/)

## Queue statistics

```python
from asynctasq import Config, DriverFactory, MonitoringService, run


async def main() -> None:
    config = Config.get()
    driver = DriverFactory.create(config.driver, config)
    await driver.connect()
    try:
        stats = await MonitoringService(driver, config=config).get_queue_stats("default")
        print(f"{stats.name}: depth={stats.depth}, processing={stats.processing}")
    finally:
        await driver.disconnect()


if __name__ == "__main__":
    run(main())
```

Use `get_all_queue_stats()` or `get_global_stats()` for wider snapshots. RabbitMQ depth includes delayed tasks, and its processing count covers deliveries held by that driver instance. SQS counts are approximate. A zero historical counter may be a placeholder. Use heartbeat events for worker liveness across backends.

Redis and the SQL drivers support per-task inspection with `get_task_infos(queue=..., limit=..., offset=...)` and `get_task_info_by_id(task_id)`. For SQL dead-letter history, query the configured dead-letter table. SQL administrative operations such as `retry_task()` and `delete_task()` take database row IDs as decimal strings. Restrict these operations to authorized operators. Use the same signing key and serializer as the producer when inspecting signed task records. [Driver behavior](queue-drivers.md)

For durable PostgreSQL, `get_queue_stats(name)` reports ready depth, live claims, and retained
successful, failed, and cancelled outcomes. It reads up to 1,001 active rows and 1,001 retained
outcomes for that queue. `count_scope` is `durable_retained`, and `truncated` marks a sample that
reached its bound. Use `PostgresResultClient.inspect()` for individual durable jobs by public ID.

For the Redis durable preview, use `RedisResultClient.inspect()` for individual jobs. Aggregate
monitoring and task lists are queue-only operations in Redis. Global statistics and task lists
are also queue-only operations in PostgreSQL.

## Durable PostgreSQL worker health

Point an observer at the workers' database, current schema, and durable table. Call
`MonitoringService(driver).get_worker_stats(limit=100)` or run `asynctasq tasks workers`.
Each live session reports `worker_id`, `session_id`, `queues`, `active_tasks`, `tasks_processed`,
`last_heartbeat`, `expires_at`, and status (`idle`, `active`, or `draining`). Results are bounded
to the requested limit, up to 1,000. Expiry uses the database clock and remains independent of
job leases and event emitters. [Worker health records](postgres-job-lifecycle.md#worker-health)
