# Best Practices

## Table of Contents

- [Best Practices](#best-practices)
  - [Table of Contents](#table-of-contents)
  - [Task Design](#task-design)
  - [Queue Organization](#queue-organization)
  - [Error Handling](#error-handling)
  - [Performance](#performance)
  - [Production Deployment](#production-deployment)
  - [Queue Security](#queue-security)

## Task Design

✅ **Do:**

- Keep tasks small and focused (single responsibility principle)
- Make tasks idempotent when possible (safe to run multiple times with same result)
- **⚠️ Configure `visibility_timeout` properly** - See [Configuration - Visibility Timeout Warning](configuration.md#visibility-timeout-warning) to prevent duplicate processing
- Use timeouts for long-running tasks to prevent resource exhaustion
- Implement custom `failed()` handlers for cleanup, logging, and alerting
- Use `should_retry()` for intelligent retry logic based on exception type
- Pass ORM models directly as parameters - they're automatically serialized as lightweight references and re-fetched with fresh data when the task executes (Supported ORMs: SQLAlchemy, Django ORM, Tortoise ORM)
- Use type hints on task parameters for better IDE support and documentation
- Name tasks descriptively (class name or function name should explain purpose)
- Use `correlation_id` for distributed tracing and tracking related tasks across systems
- For async CPU-bound tasks (`AsyncProcessTask`), initialize warm event loops in production for better performance (see [Configuration docs](configuration.md#warm-event-loops-for-asyncprocesstask))

❌ **Don't:**

- Include blocking I/O in async tasks (use `SyncTask` with thread pool for sync I/O, or `SyncProcessTask` for CPU-bound work)
- Share mutable state between tasks (each task execution should be isolated)
- Perform network calls without timeouts (always use `timeout` parameter)
- Store large objects in task parameters (serialize references instead, e.g., database IDs)
- Use reserved parameter names (`config`, `run`, `execute`, `dispatch`, `failed`, `should_retry`, `on_queue`, `delay`, `retry_after`, `max_attempts`, `timeout`)
- Start parameter names with underscore (reserved for internal use)
- Create new database connections in subprocesses without using proper ORM patterns (see [ORM Integrations - Best Practices](orm-integrations.md#best-practices-for-all-orms) for SQLAlchemy/Django/Tortoise best practices)

## Queue Organization

✅ **Do:**

- Use separate queues for different priorities (high/default/low)
- Isolate slow tasks in dedicated queues
- Group related tasks by queue (emails, reports, notifications)
- Consider worker capacity when designing queues
- Use descriptive queue names

**Example Worker Configuration:**

```bash
# Configure in .env file first:
# ASYNCTASQ_DRIVER=redis
# ASYNCTASQ_REDIS_URL=redis://localhost:6379

# Worker 1: Critical tasks
uv run asynctasq worker --queues critical --concurrency 20

# Worker 2: Normal tasks
uv run asynctasq worker --queues default --concurrency 10

# Worker 3: Background tasks
uv run asynctasq worker --queues low-priority,batch --concurrency 5
```

For complete worker deployment patterns, CLI options, and production deployment strategies, see [Running Workers](running-workers.md).

## Error Handling

✅ **Do:**

- Log errors comprehensively in `failed()` method
- Use retry limits to prevent infinite loops
- Monitor dead-letter queues regularly
- Implement alerting for critical failures
- Add context to exception messages

```python
class ProcessPayment(AsyncTask):
    async def failed(self, exception: Exception) -> None:
        # Log with context (ensure `logger` is defined/imported in your module)
        logger.error(
            f"Payment failed for user {self.user_id}",
            extra={
                "task_id": self._task_id,
                "current_attempt": self._current_attempt,
                "user_id": self.user_id,
                "amount": self.amount,
            },
            exc_info=exception,
        )
        # Alert on critical failures
        await notify_admin(exception)
```

## Performance

✅ **Do:**

- Tune worker concurrency based on task characteristics
  - I/O-bound tasks: High concurrency (20-50)
  - CPU-bound tasks: Low concurrency (number of CPU cores)
- Use connection pooling (configured automatically)
- Monitor queue sizes and adjust worker count accordingly
- Consider task batching for high-volume operations
- **Prefer Redis for general use** or **PostgreSQL/MySQL for ACID guarantees**. See [Queue Drivers - Driver Comparison](queue-drivers.md#driver-comparison) for complete comparison.

## Production Deployment

✅ **Do:**

- **Use Redis for high-throughput** or **PostgreSQL/MySQL for ACID guarantees** in production
- **⚠️ Configure visibility_timeout properly** - Default is 3600s (1 hour). Set to (expected_duration × 2) + buffer for each task to prevent duplicate processing on crashes.
- **Configure proper retry delays** to avoid overwhelming systems during outages (exponential backoff recommended)
- **Set up monitoring and alerting** for queue sizes, worker health, failed tasks, and retry rates
- **Use environment variables** for configuration (never hardcode credentials)
- **Deploy multiple workers** for high availability and load distribution across queues
- **Use process managers** (systemd, supervisor, Kubernetes) for automatic worker restarts
- **Monitor dead-letter queues** to catch permanently failed tasks and trigger alerts
- **Set appropriate timeouts** to prevent tasks from hanging indefinitely (use `timeout` in TaskConfig)
- **Test thoroughly** before deploying to production (unit tests + integration tests)
- **Use structured logging** with context (task_id, worker_id, queue_name, current_attempt)
- **Enable event streaming** (Redis Pub/Sub) for real-time monitoring and observability
- **Configure process pools** for CPU-bound tasks (use `ProcessPoolConfig` with `size` and `max_tasks_per_child` options)
- **Set task retention policy** (`keep_completed_tasks=False` by default to save memory)

**Example Production Setup:**

```python
from asynctasq import init, RedisConfig, TaskDefaultsConfig, EventsConfig, ProcessPoolConfig, Worker, DriverFactory, Config

# Configuration - See configuration.md for complete options
init()  # Loads from .env file (recommended) or environment variables

# See configuration.md and queue-drivers.md for driver config details
```

**Deployment Recommendations:**

For complete worker deployment patterns including systemd, Docker, Kubernetes, and other process managers, see [Running Workers](running-workers.md).

## Queue Security

Restrict broker access to trusted application identities. Give producers publish permissions and give workers only the access needed to consume, acknowledge, and retry their queues. Protect monitoring endpoints, arguments, and exception details with application authentication and authorization. Store secrets in a secret manager and pass references in task arguments.

Set `ASYNCTASQ_TASK_SIGNING_KEY` on producers, workers, and monitoring processes to authenticate task messages with HMAC-SHA-256. Use a secret generated from 32 random bytes and encoded as 64 hexadecimal characters. Use separate keys for each deployment. The signature covers the task contents and destination queue. Use TLS for confidentiality, and make side-effecting tasks idempotent because brokers can redeliver valid messages.

Import task and ORM model definitions at worker startup through `--task-module`, `ASYNCTASQ_TASK_MODULES`, or application imports. Define queued functions with `@task` at module scope. Move tasks that previously depended on a producer script's `__main__` file path into importable modules and re-dispatch those jobs. Set `ASYNCTASQ_MAX_TASK_PAYLOAD_BYTES` to a size that fits your tasks and backend. The default is 16 MiB, including the signature.

Before enabling signing or rotating its key, pause producers and drain queues with workers using the current configuration. Change the key on producers, workers, and monitoring processes together before resuming delivery. A worker with a signing key rejects unsigned messages and messages signed with a different key.

Use `rediss://` and `amqps://` for remote Redis and RabbitMQ. For remote PostgreSQL, use `sslmode=verify-full` and configure the CA with `sslrootcert`. Remote MySQL uses certificate and hostname verification by default. Set `ssl_ca` in its DSN when using a private CA. Use IAM roles and HTTPS for SQS, and enforce transport encryption and access controls in the queue policy. [Amazon SQS security best practices](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-security-best-practices.html)
