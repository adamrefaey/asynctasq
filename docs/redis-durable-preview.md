# Redis durable jobs preview

Enable the preview with `ASYNCTASQ_REDIS_DURABLE_NAMESPACE` or `RedisConfig(durable_namespace=...)`.
Use a dedicated namespace per application and configure producers, workers, and result readers
with the same namespace, database, task modules, serializer, and signing key. The existing
`queue:<name>` lists use a separate key space and can drain with queue-only workers.

## Redis setup

Use one standalone Redis primary with persistent storage. The preview checks these settings
when it first uses a connection pool and after a durable command loses its connection:

```conf
appendonly yes
appendfsync always
no-appendfsync-on-rewrite no
maxmemory-policy noeviction
```

Keep the namespace on that primary throughout processing. Size memory and disk for queued work
and retained outcomes. A full server can reject writes. Retry an ambiguous submission with the
same submission key. The worker leaves an unconfirmed claim to expire and keeps the last
confirmed deadline after an ambiguous renewal. [Redis persistence](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) · [Redis eviction policies](https://redis.io/docs/latest/develop/reference/eviction/)

Install `asynctasq[redis]` and set the following values on the producer and worker:

```dotenv
ASYNCTASQ_DRIVER=redis
ASYNCTASQ_REDIS_URL=redis://127.0.0.1:6379
ASYNCTASQ_REDIS_DURABLE_NAMESPACE=reports
```

The worker accepts `--redis-durable-namespace`. Use `rediss://` for a remote endpoint with a
trusted certificate that matches the hostname. Use a dedicated Redis instance for each trust
boundary and configure named ACL users. Restrict the application's key access to its namespace
and grant the script commands, plus `INFO` and `CONFIG GET` for the preflight. `CONFIG GET`
allows reading server-wide configuration. A role that can read the namespace hash can also
read its inputs and results. Enforce per-job authorization at your application boundary.
[Job scripts](../src/asynctasq/drivers/_redis_job_scripts.py) · [Redis ACLs](https://redis.io/docs/latest/management/security/acl/)

## Submit and operate

```python
from asynctasq import RedisResultClient
from myapp.tasks import build_report


async def submit_report() -> str:
    async with RedisResultClient() as client:
        handle = await client.submit(build_report([2, 3, 5]), idempotency_key="report-1")
        return handle.id
```

Start a worker that imports `myapp.tasks`. Use the public ID to reopen the handle with
`client.handle(task_id)` and call `status()`, `result(timeout=...)`, or `cancel()`.

```sh
python -m asynctasq worker --task-module myapp.tasks
python -m asynctasq tasks inspect --driver redis "$task_id"
python -m asynctasq tasks cancel --driver redis "$task_id"
python -m asynctasq tasks prune --driver redis --older-than 604800 --limit 1000
```

The [runnable report example](examples/postgres_results/) also accepts `--driver redis`.

Results have a 64 KiB encoded limit. Terminal outcomes and submission keys are retained until
pruned, in batches of up to 1,000. Cancellation follows the same live-claim rules as PostgreSQL.
Worker-health records and retained queue statistics are PostgreSQL capabilities in v2.2.
[Cancellation outcomes](postgres-job-lifecycle.md#cancel-a-job) · [Task retention](cli-reference.md#task-retention)

## Recovery evidence

The preview stores job state, inputs, results, and submission keys together in a Redis hash.
Sorted sets locate ready and finished jobs. Writes order index changes so a partial script can
leave an early or orphaned entry that a bounded claim or prune repairs. The job record remains
authoritative for ownership, cancellation, and settlement.

On Redis 8.12.2, a standalone AOF restart test killed the server after it acknowledged 35 jobs.
It recovered all 35 associations and states, including a retained result, a delayed job, and a
running job whose expired claim recovered as attempt two. Separate tests forced Redis script
errors after writes and lost the replies to committed submissions and starts. These checks cover
process loss on the configured single server. The same preview passed the Redis lifecycle
scenarios and installed-wheel smoke check on Redis 6.2.24. [Redis and PostgreSQL durability tests](../tests/integration/drivers/test_durable_job_controls.py)
