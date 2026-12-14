# Queue drivers

Install the [extra](installation.md#extras) that matches `ASYNCTASQ_DRIVER`. Configure producers and workers with the same backend, queue names, and message settings. Delivery and recovery behavior varies by backend.

| Driver | Provisioning | Recovery for an unsettled delivery | Terminal task failures |
| --- | --- | --- | --- |
| [Redis](#redis-driver) | Writable Redis endpoint | Visibility lease expires | Removes delivery and increments failure counter |
| [PostgreSQL](#postgresql-driver) | Database and queue schema | Delivery lease expires | Stores failed payload in dead-letter table |
| [MySQL](#mysql-driver) | Database and queue schema | Delivery lease expires | Stores failed payload in dead-letter table |
| [RabbitMQ](#rabbitmq-driver) | Broker and permissions for exchange/queue declarations | Broker requeues when channel or connection closes | Acknowledges delivery |
| [Amazon SQS](#aws-sqs-driver) | Pre-created standard queues | Message visibility expires | Deletes delivery |

Tasks can execute more than once. With the low-level driver API, pass the original bytes object returned by `dequeue()` back to the same driver and queue for `ack()`, `nack()`, or `mark_failed()`. The delivery identity can differ even when task payload bytes match.

## Redis driver

Set `ASYNCTASQ_REDIS_URL` to a single writable Redis 6.2+ endpoint. Use `rediss://` for TLS, with a trusted certificate that matches the hostname. AsyncTasQ uses RESP3 and a bounded connection pool. When the pool is full, concurrent commands wait for a slot. [Redis settings](environment-variables.md#redis)

Redis claims jobs and tracks per-delivery visibility leases atomically with Lua. A claim can also promote due jobs and recover expired leases in bounded batches. The server clock controls deadlines. For ACLs, allow `EVALSHA`, `EVAL`, and the commands the [driver](../src/asynctasq/drivers/redis_driver.py) and [lease scripts](../src/asynctasq/drivers/_redis_leases.py) use on the authorized queue keys.

Queues use the `queue:<name>` key prefix. Reserve suffixes `:delayed`, `:leased`, `:leases`, `:processing`, `:completed`, `:dead`, `:stats:completed`, and `:stats:failed` for the driver's internal keys.

Set `ASYNCTASQ_REDIS_DURABLE_NAMESPACE` to enable the opt-in v2.2 preview on a persistent
standalone Redis primary. It uses a separate key space for transactional job state, renewable
claims, retained results, and cancellation. [Redis durable preview](redis-durable-preview.md)

### Upgrading Redis queues

Stop 1.x workers before v2 producers send delayed tasks or tasks with custom visibility timeouts. V2 reads the legacy Redis storage format for ready and delayed entries. Check that their task references and signing settings are compatible before consuming them. [v2.0.0 upgrade steps](https://github.com/adamrefaey/asynctasq/releases/tag/v2.0.0)

After the older workers stop, recover abandoned deliveries from legacy `queue:<name>:processing` lists. Return compatible tasks to the ready list and account for any side effects that already ran. Legacy processing entries have no visibility deadline.

## PostgreSQL driver

Use a supported PostgreSQL release and set `ASYNCTASQ_POSTGRES_DSN` to a `postgresql://` connection URL. Remote connections default to `verify-full` when the DSN and `PGSSLMODE` leave the TLS mode unset. Use `sslmode=verify-full` with `sslrootcert` for a private CA. [PostgreSQL support policy](https://www.postgresql.org/support/versioning/)

Set `ASYNCTASQ_POSTGRES_DURABLE_TABLE` to enable transactional retries, renewable claims,
cancellation, and retained outcomes in a dedicated table. [Durable PostgreSQL setup](postgres-job-lifecycle.md#enable-durable-jobs) · [Runnable results example](examples/postgres-results.md)

## MySQL driver

Use a supported MySQL release with InnoDB and `SKIP LOCKED`. Set `ASYNCTASQ_MYSQL_DSN` to a `mysql://` connection URL. Remote connections verify TLS and hostname by default. Set `ssl_ca=/path/to/ca.pem` in the DSN query for a private CA. The pool uses autocommit. Use an explicit transaction when grouping statements on a connection you acquire directly.

## SQL schema setup

Set the matching [DSN and table names](environment-variables.md#postgresql-and-mysql), then run the migration for that backend.

```sh
python -m asynctasq migrate --driver postgres
```

For MySQL, substitute `--driver mysql`. The migration connects to an existing database and creates the queue table, lookup index, and dead-letter table. Table names must be unqualified ASCII identifiers of up to 63 characters. Start them with a letter or underscore and use short names that leave space for derived index names.

Both drivers use transactional claims with `FOR UPDATE SKIP LOCKED`. Pool sizing is per driver instance. Budget connections across all producer and worker processes.

## AWS SQS driver

Provision the **standard queues** in AWS before starting producers or workers. Set `ASYNCTASQ_SQS_REGION` and optionally `ASYNCTASQ_SQS_QUEUE_URL_PREFIX`. Without a prefix, the driver calls `GetQueueUrl` and caches the result. Use an IAM role for AWS credentials. Custom endpoints and prefixes use HTTPS outside loopback. [SQS settings](environment-variables.md#amazon-sqs)

Grant producers `sqs:SendMessage`. Workers also need `sqs:ReceiveMessage`, `sqs:ChangeMessageVisibility`, and `sqs:DeleteMessage` to consume and retry. Grant `sqs:GetQueueUrl` if using URL discovery. Monitoring uses `sqs:GetQueueAttributes` and `sqs:ListQueues` for counts and discovery.

- Dispatch delays above 900 seconds raise `ValueError`. The worker caps automatic retry delays at 900 seconds.
- SQS visibility is limited to 12 hours from receipt. The driver uses 3,600 seconds when the message's visibility attribute is missing or out of range. [SQS visibility API](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ChangeMessageVisibility.html)
- Task bytes are Base64-encoded. Allow for the larger body and message attributes within your queue's size limit. Queue counts are approximate. [AWS message quotas](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/quotas-messages.html)
- SQS redrive policy applies to repeated broker receives. AsyncTasQ acknowledges exhausted application failures by deleting the message. Capture them with [failure hooks or events](error-handling-architecture.md#terminal-failure).

## RabbitMQ driver

Set `ASYNCTASQ_RABBITMQ_URL` to the broker and virtual host. Use `amqps://` with certificate and hostname verification on remote connections. AsyncTasQ declares a durable direct exchange and queues and publishes persistent messages. [RabbitMQ settings](environment-variables.md#rabbitmq)

- Workers poll with `basic.get`. Set worker `concurrency` to limit parallel tasks. RabbitMQ prefetch applies to push consumers. [RabbitMQ prefetch and polling](https://www.rabbitmq.com/docs/confirms#prefetch-and-polling-consumers)
- Delayed work uses a separate `<queue>_delayed` queue and a bounded scan of up to 128 messages per pass. Allow more polling intervals for deep delayed backlogs. Existing queues must match the declared properties, including the delayed queue's dead-letter exchange and routing key. [Queue declaration equivalence](https://www.rabbitmq.com/docs/queues#property-equivalence)
- On RabbitMQ 4.0–4.2, polling requeues can count toward quorum delivery limits. Use a virtual host with classic queues as the default for new delayed queues on those versions. Check existing queues before changing the virtual host because queue type is fixed at declaration. [Delivery limits](https://www.rabbitmq.com/docs/quorum-queues#poison-message-handling) · [Default queue type](https://www.rabbitmq.com/docs/vhosts#default-queue-type)
