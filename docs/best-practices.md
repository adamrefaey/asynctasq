# Production practices

## Design tasks for redelivery

- Make side effects idempotent. Use a stable application-level identifier with a database uniqueness constraint or the receiving service's idempotency mechanism. Retrying a message or replaying a request can execute the same business operation again.
- Dispatch database references after commit so the worker can load the records. If a database write and queue publication must succeed together, use an application outbox and a relay that can retry delivery.
- Pass small arguments and references to large objects. Configure per-task execution and visibility timeouts, and set timeouts in the clients a task calls. [Task configuration](task-definitions.md#task-configuration)
- Retry transient failures with bounded attempts. Record terminal failures and make replay an explicit application action. [Retries and failures](error-handling-architecture.md)

## Size and observe workers

- Use async tasks for nonblocking I/O, threads for blocking I/O, and processes for CPU-bound work. Benchmark the workload before increasing concurrency. Match it to broker connections, database capacity, and downstream rate limits.
- Assign critical and bulk workloads to separate worker processes when they need independent capacity. Set supervisor shutdown grace periods to allow active work to settle.
- Monitor oldest job age or queue lag alongside queue depth, terminal failures, and worker health. Queue size is a snapshot, and some backends report estimates. Event emission can drop under load. [Monitoring](monitoring.md)
- Test app shutdown, retries, and redelivery against your backend before rollout. [Queue drivers](queue-drivers.md)

## Queue security

Use a dedicated backend account or IAM role with access only to the queues and operations it needs. Protect broker traffic with TLS, and keep credentials, secrets, and sensitive documents out of task arguments and telemetry. Restrict access to monitoring data, which may include IDs, exceptions, and tracebacks. [Driver TLS and access settings](queue-drivers.md)

Set `ASYNCTASQ_TASK_SIGNING_KEY` to authenticate task messages with HMAC-SHA-256. Use a secret generated from 32 random bytes and encoded as 64 hexadecimal characters. The signature binds a message to its destination queue. Protect messages in transit with TLS.

Before enabling signing or rotating the key, pause producers and drain queues with workers using the existing configuration. Export completed or dead-letter records you need to inspect later, because retained payloads still use the old signing configuration. Change signing settings together on producers, workers, and monitoring processes before resuming. [Task message settings](environment-variables.md#task-message-settings)

Load task and ORM definitions through trusted application imports or worker task modules. Size `ASYNCTASQ_MAX_TASK_PAYLOAD_BYTES` for the expected payloads and the backend limit. [Worker setup](running-workers.md) · [Driver delivery behavior](queue-drivers.md)
