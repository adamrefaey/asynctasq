# Running Workers

## Table of Contents

- [Running Workers](#running-workers)
  - [Table of Contents](#table-of-contents)
  - [CLI Workers (Recommended)](#cli-workers-recommended)
  - [Programmatic Workers](#programmatic-workers)
  - [Multiple Workers for Different Queues](#multiple-workers-for-different-queues)
  - [Graceful Shutdown](#graceful-shutdown)
  - [Error Handling \& Reliability](#error-handling--reliability)

Workers continuously poll queues and execute tasks. Run workers via CLI (recommended) or programmatically.

## CLI Workers (Recommended)

**Basic Usage:**

Configure AsyncTasQ using a `.env` file (recommended) or environment variables:

```bash
# .env file
ASYNCTASQ_DRIVER=redis
ASYNCTASQ_REDIS_URL=redis://localhost:6379
ASYNCTASQ_TASK_MODULES=["myapp.tasks"]
```

```bash
# Start worker - configuration loaded from .env automatically
python -m asynctasq worker --queues default

# Or with uv
uv run asynctasq worker --queues default
```

**Multiple Queues with Priority:**

```bash
# Process queues in priority order: high → default → low
# Worker uses .env configuration automatically
uv run asynctasq worker --queues high,default,low --concurrency 20
```

**Advanced Options:**

```bash
# Worker with process pool for CPU-bound tasks
# Configuration from .env, only specify worker-specific options
uv run asynctasq worker \
    --queues default \
    --concurrency 10 \
    --process-pool-size 4 \
    --process-pool-max-tasks-per-child 100
```

**Note:** For all driver-specific configuration options and CLI reference, see [CLI Reference](cli-reference.md#worker-command). The CLI supports inline configuration arguments for testing, but **production deployments should use `.env` files** for cleaner command signatures and better configuration management.

List every module that defines the worker's tasks or imports task and ORM model definitions. You can also repeat `--task-module myapp.tasks` on the command line. A programmatic worker can import the modules directly or pass `Config(task_modules=("myapp.tasks",))` to `Worker(config=...)`.

For complete CLI options and parameters, see [CLI Reference](cli-reference.md#worker-command).

**Quick Start:**

---

## Programmatic Workers

For custom worker implementations or embedding workers in applications:

```python
from asynctasq import Config, DriverFactory, RedisConfig, Worker

async def main():
    # Create configuration
    config = Config(
        driver='redis',
        redis=RedisConfig(url='redis://localhost:6379'),
        task_modules=('myapp.tasks',),
    )

    # Create driver and connect
    driver = DriverFactory.create('redis', config)
    await driver.connect()

    try:
        # Create and start worker
        worker = Worker(
            queue_driver=driver,
            queues=['high-priority', 'default', 'low-priority'],
            concurrency=10,
            config=config,
        )

        # Start worker (blocks until SIGTERM/SIGINT)
        await worker.start()
    finally:
        # Cleanup
        await driver.disconnect()

if __name__ == "__main__":
    from asynctasq import run

    run(main())
```

**Worker Parameters:**

| Parameter                          | Type             | Default             | Description                                       |
| ---------------------------------- | ---------------- | ------------------- | ------------------------------------------------- |
| `queue_driver`                     | `BaseDriver`     | -                   | Queue driver instance                             |
| `queues`                           | `list[str]`      | `["default"]`       | Queue names to process (priority order)           |
| `concurrency`                      | `int`            | `10`                | Maximum concurrent tasks                          |
| `max_tasks`                        | `int \| None`    | `None`              | Process N tasks then exit (None = run forever)    |
| `serializer`                       | `BaseSerializer` | `MsgspecSerializer` | Custom serializer                                 |
| `worker_id`                        | `str \| None`    | auto                | Custom worker identifier (auto-generated if None) |
| `heartbeat_interval`               | `float`          | `60.0`              | Seconds between heartbeat events                  |
| `process_pool_size`                | `int \| None`    | `None`              | Process pool size for CPU-bound tasks             |
| `process_pool_max_tasks_per_child` | `int \| None`    | `None`              | Recycle worker processes after N tasks            |

**Worker Behavior:**

Workers check queues in the given order, starting with the highest priority on each fetch. They claim work only when an execution slot is available. With `max_tasks` set, the worker reserves enough slots to stay within the terminal task limit. Only terminal outcomes count toward the limit. A limit of zero skips polling.

Workers pause briefly when queues are empty. Workers subscribed to a single SQS queue also wait up to one second per receive, so newly available work can arrive during that request.

**Testing/Batch Mode:**

```python
# Exit after 10 tasks reach a terminal outcome
worker = Worker(
    queue_driver=driver,
    queues=['default'],
    concurrency=5,
    max_tasks=10  # Exit after 10 tasks
)
await worker.start()
```

---

## Multiple Workers for Different Queues

Run multiple worker processes for different queue priorities:

```bash
# Terminal 1: High-priority queue with high concurrency
# Configuration from .env file
uv run asynctasq worker --queues high-priority --concurrency 20

# Terminal 2: Default queue with moderate concurrency
uv run asynctasq worker --queues default --concurrency 10

# Terminal 3: Low-priority and batch jobs with low concurrency
uv run asynctasq worker --queues low-priority,batch --concurrency 5
```

**Benefits:**

- Isolate critical tasks from low-priority work
- Prevent slow tasks from blocking fast tasks
- Scale different queues independently
- Dedicate resources based on queue importance

---

## Graceful Shutdown

Workers on the main thread handle `SIGTERM` and `SIGINT` for clean shutdown. Embedded applications that manage their own signals can use `await worker.start(handle_signals=False)` and cancel the worker task during application shutdown. Cancellation gives an in-progress fetch up to five seconds to return and settle its delivery before the worker drains active tasks.

**Shutdown Process:**

1. Stop claiming work and return any delivery claimed while shutdown was starting.
2. Wait for in-flight tasks to settle.
3. Flush buffered monitoring events and close worker-owned resources.

**Trigger Shutdown:**

```bash
# Send SIGTERM for graceful shutdown
kill -TERM <worker_pid>

# Or use Ctrl+C for SIGINT (same behavior)
```

**Production Deployment:**

Use process managers that send SIGTERM for clean shutdowns:

- **systemd:** Sends SIGTERM by default
- **supervisor:** Configure `stopasgroup=true`
- **Kubernetes:** Sends SIGTERM before SIGKILL (grace period)
- **Docker:** `docker stop` sends SIGTERM

**Example systemd service:**

```ini
[Unit]
Description=AsyncTasQ Worker
After=network.target

[Service]
Type=simple
User=www-data
WorkingDirectory=/app
EnvironmentFile=/app/.env
ExecStart=/usr/bin/python -m asynctasq worker --queues default
Restart=always
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

---

## Error Handling & Reliability

**Automatic Retry:**

Workers retry failed tasks with exponential backoff by default. Set `retry_strategy` in `task_defaults` to use a fixed delay.

```python
from asynctasq import task

@task(max_attempts=5, retry_delay=30)
async def process_order(order_id: int):
    # Five total attempts with retry delays of 30s, 60s, 120s, and 240s.
    pass
```

**Dead Letter Queue:**

After exceeding `max_attempts`, failed tasks move to a dead letter queue (PostgreSQL/MySQL only). This prevents poison messages from blocking queue processing.

**Crash Recovery (Visibility Timeout):**

Redis, PostgreSQL, MySQL, and SQS make expired deliveries eligible for redelivery after the [visibility timeout](configuration.md#visibility-timeout-warning). If RabbitMQ settlement fails, the worker tries to requeue the delivery on the open channel. RabbitMQ requeues unacknowledged jobs when the consumer's channel or connection closes.

**Task Timeout:**

An execution timeout limits how long the worker waits for a task. Code already running in a thread or subprocess may continue after the wait times out. Retries may overlap that work, so make its side effects idempotent.

```python
@task(timeout=300)  # 5 minutes
async def api_call():
    # Task raises TimeoutError if exceeds 5 minutes
    pass
```

**Health Monitoring:**

Workers emit events for monitoring. Task events use a buffer of 1,024 pending events per event loop. Excess events are dropped when an emitter falls behind. Queue delivery and settlement continue.

- `worker_online` - Worker started
- `worker_heartbeat` - Periodic health check (default: every 60s)
- `worker_offline` - Worker shutdown
- `task_enqueued` - Task added to queue
- `task_started` - Task execution began
- `task_completed` - Task finished successfully
- `task_failed` - Task failed with error
- `task_retrying` - Task being retried

Enable Redis event emission for real-time monitoring:

```bash
# Configure in .env file:
# ASYNCTASQ_EVENTS_ENABLE_EVENT_EMITTER_REDIS=true
# ASYNCTASQ_EVENTS_REDIS_URL=redis://localhost:6379
# ASYNCTASQ_EVENTS_CHANNEL=asynctasq:events

# Then run worker with clean command signature
uv run asynctasq worker --queues default
```
