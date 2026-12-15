# PostgreSQL durable job lifecycle

This contract defines opt-in durable PostgreSQL mode. An accepted job has one
public task ID and at most one committed terminal outcome. A worker crash can still repeat user code
or external effects. The queue-only PostgreSQL path uses the existing delivery and retry contract.
[Existing retry behavior](error-handling-architecture.md) · [PostgreSQL driver](queue-drivers.md#postgresql-driver)

## Enable durable jobs

Set `ASYNCTASQ_DRIVER=postgres` and `ASYNCTASQ_POSTGRES_DURABLE_TABLE=report_jobs` on the
producer and the worker. Point both at the same database and use matching task modules and signing
configuration. Run
`python -m asynctasq migrate --driver postgres` before starting either process. The migration
and worker commands also accept `--postgres-durable-table report_jobs`. Use the same current
PostgreSQL schema for migration, producers, workers, and readers. AsyncTasQ qualifies durable
table references in that schema. Keep `search_path` limited to schemas your application trusts.
Use database grants to restrict who can inspect or change jobs and results.
[PostgreSQL schemas and privileges](https://www.postgresql.org/docs/current/ddl-schemas.html)

For programmatic setup, set `PostgresConfig(durable_table="report_jobs")` and run
`PostgresDriver.init_schema()` through the configured driver before starting workers.

Submit with the existing `await task.dispatch()` or supply `idempotency_key="report-2026-12-13"`
to retry a submission safely. Both forms return the job ID as a string. Use a dedicated table for
each application. For a custom serializer, keyed submissions use its encoded bytes to compare
inputs and settings, so equivalent values need deterministic encoding.

Use [`PostgresResultClient` and `TaskHandle`](examples/postgres-results.md) to read a job from
another process. Run `python -m asynctasq tasks inspect TASK_ID` for JSON metadata that omits the
task inputs and result. The durable table retains terminal outcomes, with a 64 KiB limit on
encoded results. PostgreSQL checks that size on reads before sending the result to the client.
Use [bounded retention cleanup](cli-reference.md#task-retention) to expire
finished jobs.
Low-level queue methods use a queue-only driver.

## The retry crash window in v2.0.3

On a retryable failure, the worker inserts a replacement delivery with the same task ID and an
updated attempt count, then acknowledges the original delivery in a separate database operation.
If the worker exits between the two, the replacement is ready when its delay elapses. The original
remains leased and can be claimed again after expiry. This creates two independently claimable
deliveries for one logical job. The durable retry transition updates the existing delivery and
releases its claim in one transaction. [Worker retry path](../src/asynctasq/core/worker.py) ·
[Queue inserts and claims](../src/asynctasq/drivers/postgres_driver.py)

## State and ownership

One row stores the original task envelope, execution and retry settings, attempt count,
availability time, claim, and terminal outcome. A job can have at most one runnable delivery.

| State | Meaning |
| --- | --- |
| `queued` | The job is eligible at `available_at`. Delayed jobs and scheduled retries use this state. A worker can hold a claim while validating the input. |
| `running` | The current claim has recorded the start of an execution attempt. |
| `succeeded` | Final. The committed result can contain `None`. |
| `failed` | Final. The record contains a sanitized failure code and summary. |
| `cancelled` | Final. The job has no result and its delivery is settled. |

Assign a fresh claim token on every acquisition, including after lease expiry. Scope mutations
to the job ID and require the matching token, expected state, and a live deadline under the row
lock. A deadline equal to the database clock is expired. Workers renew active claims with the
same token from preparation through settlement, including while draining. A task's execution
timeout and the worker heartbeat have independent deadlines. Use
`clock_timestamp()` after acquiring the lock for time-sensitive checks. PostgreSQL's `now()`
returns the transaction start time and can predate time spent waiting on the lock. Claim ready
rows with `FOR UPDATE SKIP LOCKED` and release the transaction before task execution. Ready
time is the later of the scheduled time and any lease deadline. A partial expression index
orders active jobs by that time and lets a poll find ready work without walking live leases.
[PostgreSQL row locking](https://www.postgresql.org/docs/current/sql-select.html) ·
[Expression indexes](https://www.postgresql.org/docs/current/indexes-expressional.html) ·
[PostgreSQL clock functions](https://www.postgresql.org/docs/current/functions-datetime.html#FUNCTIONS-DATETIME-CURRENT)

## Lifecycle transactions

| Operation | State change | Transaction and attempt rules |
| --- | --- | --- |
| Submit | New → queued | Persist the job, the delivery, and any submission key together. Start the attempt count at zero. Return the task ID after commit. |
| Claim | Queued → queued with a claim | Select an eligible job with an available or expired claim. Set the token and deadline using the database clock. The attempt count stays at its current value. |
| Start | Claimed queued → running | Validate the envelope and task reference before starting. Commit a one-time increment under the live claim, then invoke task code with that stored attempt number. |
| Renew | Claimed queued or running → same state | Extend a live lease under the current token using the database clock. Preserve the attempt count and token. |
| Retry | Running → queued | The current owner applies the retry policy and remaining budget. Set the next availability time and clear the claim on the same delivery. Retain the original inputs and counted attempt. |
| Finish | Running → succeeded, failed, or cancelled | Commit the outcome and settle the delivery together. A committed cancellation request takes precedence over a retry or result. |
| Recover | Expired running → claimed queued, failed, or cancelled | Settle pending cancellation first. With budget remaining, replace the expired token. With budget exhausted, record a lost final attempt. Recovery preserves the count until the next start commits. |

Reject a permanently invalid envelope before start and settle it as failed using the job's stored
identity. A transient error before start can defer the delivery with backoff without spending an
execution attempt. Keep the existing queue-bound signing and task resolution checks in the managed
worker. [Envelope validation](../src/asynctasq/tasks/services/serializer.py)

The start transaction is the point at which an attempt is spent. A crash immediately after that
commit consumes the attempt even if the task never entered user code. Reclaiming a lease whose
owner died before start leaves the budget intact. Preserve the effective legacy setting of one
execution without retries when a task sets `max_attempts=0`. After a started attempt loses its
lease, the recovery worker either starts the next numbered attempt or marks the job failed.

After a lost database response, read the job in a separate statement. Compare the ID assigned
to that write so a different transition by the same claim cannot be mistaken for its commit.
If the original write commits after that read, a retry can find that the state has already
changed. Confirm the same transition again before treating the claim as lost.
Repeat a settlement write only while the same claim still owns a live attempt. A committed retry,
terminal outcome, or replacement claim remains authoritative. For a lost start response, the
original worker can continue only if it can confirm its live claim and knows it has yet to invoke
task code. A restarted process acquires its own claim. An established worker backs off polling
when PostgreSQL temporarily rejects connections.

Workers usually renew after one third of the visibility interval. After an ambiguous renewal,
the worker keeps its last confirmed deadline and may confirm the same token before that deadline.
After losing ownership, the worker stops settling the claim and asks native asyncio work to stop.
Thread and shared-process work may continue until it returns. Size the visibility interval for
expected pauses and database latency.

Treat a deterministic result encoding or size failure as terminal because the task may already
have produced effects. Run any best-effort failure hook after the winning terminal transaction
commits. The hook and task code can make external calls outside the transaction. Use an
application-level idempotency key for effects that must be safe to repeat.

## Cancel a job

Call `await handle.cancel()`, `await client.cancel(task_id)`, or
`python -m asynctasq tasks cancel TASK_ID`. Authorize cancellation in the application that owns
the durable table. The request and a racing retry or completion serialize on the job row.

| Outcome | Meaning |
| --- | --- |
| `cancelled` | A queued or delayed job was settled immediately, an expired claim was cancelled, or the job was already cancelled. A scheduled retry uses the same queued state. |
| `requested` | The live owner is running a native asyncio task. The worker checks for the request while the task runs and asks the coroutine to stop. |
| `unsupported` | A live thread, shared-process task, or custom executor handles the current attempt. |
| `already_finished` | The job already committed success or failure. |

`TaskStatus.CANCELLED` is terminal. `TaskHandle.result()` raises `TaskCancelledError` for that
outcome. A missing ID raises `TaskNotFoundError`. Cancellation is cooperative and effects that
already ran can persist. A coroutine that catches cancellation and returns still settles as
cancelled when its request won the row lock.

## Replay job history

PostgreSQL records submission, attempt start, retry, lease loss on reclaim, cancellation
requests, and terminal outcomes in the transaction that writes the job state. An attempt
can publish a percentage with `await report_progress(percentage)`. Use integers from 0 to 100.
Report progress from managed native asyncio tasks. Each progress write checks the running
claim and the database clock. The call returns `False` if ownership or cancellation prevents
the update. Repeating the current percentage for a live attempt succeeds without writing a new
job version or event.

```python
from asynctasq import JobEventCursorExpiredError, PostgresResultClient


async def read_progress(task_id: str, last_cursor: int = 0) -> None:
    async with PostgresResultClient() as client:
        try:
            page = await client.handle(task_id).read_events(after=last_cursor)
        except JobEventCursorExpiredError as error:
            print(f"History now starts at event {error.oldest_cursor}")
            return
        for event in page.events:
            print(event.cursor, event.kind, event.attempt, event.percent)
        print(page.next_cursor)
```

Cursors increase in commit order within a job. Use `page.next_cursor` only after consuming the
page. `has_more` indicates another page is available and `complete` indicates the job is terminal
and its history has been read. A read accepts up to 100 events. A zero cursor starts at the
oldest retained event. A positive cursor that would skip a pruned event raises
`JobEventCursorExpiredError`. A cursor ahead of the job's history raises `ValueError`.

The database retains at most 128 events per job and removes them with the job during pruning.
Event bodies have fixed fields for the cursor, kind, attempt, timestamp, progress percentage,
and failure code. Migrated jobs begin recording history with their first transition after
the upgrade. Their existing results remain available. Readers can poll in bounded pages
without keeping a database connection checked out. [Reconnect from FastAPI](examples/fastapi-progress.md)

## Worker health

Durable workers write a separate health record per worker session. It includes their queue
coverage, active count, and draining state. Records expire after three heartbeat intervals.
Readers ignore expired records, and heartbeats remove them in bounded batches. A graceful
worker removes its record after settling active deliveries. A failed heartbeat leaves task
ownership and settlement independent. [Monitoring](monitoring.md#durable-postgresql-worker-health)

## Submission keys and retention

Scope an optional submission key to the application, queue, and stable task name. Store its
association and input fingerprint in the submission transaction. An equivalent request returns the
existing task ID, including after a lost submit response. Conflicting reuse raises
`TaskSubmissionConflictError`, a `ValueError`.
Compare effective inputs and execution options, excluding generated IDs and bookkeeping timestamps.
Use a database uniqueness constraint to arbitrate concurrent submissions. After a conflicting insert,
read the winning record with a fresh statement under `READ COMMITTED` before returning it.
[PostgreSQL transaction isolation](https://www.postgresql.org/docs/current/transaction-iso.html#XACT-READ-COMMITTED)

Active work retains its submission key until settlement. Choose a prune age that covers the
minimum result and keyed retry window your application advertises. Each prune deletes a bounded
batch of terminal rows and their keys together. A later submission can reuse a key after its row
is pruned. Reading an expired handle raises `TaskNotFoundError`. A stored successful `None`
returns `None`.

## Rollout and recovery

1. Pause durable intake and let older durable workers finish their active attempts before
   applying the versioned migration. Earlier durable tables upgrade in place and retain queued
   jobs, outcomes, and submission keys. The v2.3 migration adds history without scanning rows
   for the new progress constraint. Use `migrate --dry-run` to preview the job and worker
   tables, history triggers, and indexes. A durable worker verifies the version before
   polling.
2. Start v2.3-compatible workers and readers before resuming durable intake. Give the worker role
   `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on the worker health table. Grant observer roles
   `SELECT` there and include `cancel_requested` when granting column-level job inspection.
   History readers need `SELECT` on the history table and access to the job's ID and status.
   Producers need `INSERT` on the history table. Worker and cancellation roles need `SELECT`, `INSERT`,
   and `DELETE` there to record transitions and enforce retention. The migration plan lists the names
   of the generated tables.
   Queue-only deployments can keep using their separate tables with the existing signing settings.
3. To roll back, stop durable intake and leave compatible workers available to drain outstanding
   durable jobs. Keep v2.3 readers available for retained results and history. Route rollback traffic to the
   separate queue-only tables as needed.

The [durable integration tests](../tests/integration/drivers/test_postgres_durable_jobs_integration.py)
exercise competing claims, worker exits before and after start, lost commit responses,
schema upgrades, and bounded retention. The [ownership and cancellation suite](../tests/integration/drivers/test_durable_job_controls.py)
exercises renewal, cancellation races, and worker expiry against real services.

## v2.3 candidate upgrade verification

The installed 2.3.0 wheel migrated a populated PostgreSQL table created by the published 2.2.0
wheel. Running the migration again preserved the existing result and submission keys. The new
worker executed queued jobs, a delayed job, and a pending retry after their schedules became due.
Both wheels read signed and unsigned task envelopes produced by the other version.

PostgreSQL 14.25 and 19.0 passed the installed-wheel result and history checks. Separate producer,
worker, and observer roles exercised history writes, bounded retention, and metadata-only reads.
The FastAPI example used the installed wheel and passed an HTTP disconnect and replay with a
separate worker.
[FastAPI example](examples/fastapi-progress.md) · [Installed-wheel checks](../tests/infrastructure/README.md)

## v2.2 candidate upgrade verification

The installed 2.2.0 candidate migrated a populated database created by the released 2.1.0 wheel.
The migration reran successfully. A fresh reader returned the retained signed result, repeating
submissions with the same keys returned their original IDs, and a new worker executed the pending job.
The operator CLI cancelled an outstanding delayed job. Separate producer, worker, and reader
processes verified both ordinary settlement and cancellation. [Installed-wheel checks](../tests/infrastructure/README.md)

## v2.1 candidate compatibility

All ten hosted jobs passed on 2026-12-14 for the `2.1.0` candidate at `d58fb1d`, using Python 3.12
and 3.15 on each target. Every job tested the installed wheel with asyncio and the platform's
accelerated loop. [GitHub Actions release checks](https://github.com/adamrefaey/asynctasq/actions/runs/49270479573)

| Hosted target | Tests passed per Python version | Accelerated loop |
| --- | ---: | --- |
| Ubuntu 24.04 x64 | 2,056 unit and integration tests | uvloop |
| Ubuntu 24.04 arm64 | 2,056 unit and integration tests | uvloop |
| macOS 26 arm64 | 1,680 unit tests | uvloop |
| Windows Server 2025 x64 | 1,680 unit tests | Winloop |
| Windows 11 arm64 | 1,680 unit tests | Winloop |

The Linux jobs used the digest-pinned Redis, PostgreSQL, MySQL, RabbitMQ, and Moto integration
services. SQS coverage used Moto. Every Linux job also ran the installed PostgreSQL wheel with
separate producer, worker, and result reader processes. The locked dependency audit found no
known vulnerabilities or adverse project statuses across 135 dependencies. [Integration services](../tests/infrastructure/docker-compose.yml)

Local macOS arm64 validation also passed 1,680 unit tests each on Python 3.13 and 3.14, the
isolated asyncio and uvloop wheel checks on Python 3.12 through 3.15, and 115 PostgreSQL driver
and durable job tests against PostgreSQL 19.0. The production and TestPyPI wheel and source
distributions passed strict Twine checks. The production source distribution rebuilt the same
wheel contents with the release workflow's pinned `uv`. Both installed variants reported version
`2.1.0`. All five driver extras and the FastAPI, monitoring, SQLAlchemy, Django, and Tortoise
extras passed isolated installation and import checks.

The rolling-upgrade check populated legacy tables with ready and delayed jobs using the wheel
built from the `v2.0.3` tag. With signed and unsigned traffic, v2.1.0 consumed those jobs after
migration reruns and drained durable jobs alongside legacy traffic. Legacy workers consumed
queue-only submissions from v2.1.0 after rollback, and the v2.1.0 result client could still read
retained outcomes. Earlier candidate checks also verified that durable results and submission
keys survived a wheel upgrade and that a restricted database role could inspect metadata while
PostgreSQL denied it access to inputs, results, and deletion.

Tortoise ORM timestamp tests require the IANA time-zone database. Install the operating system's
time-zone data or use Python's `tzdata` package when a minimal worker image lacks that database.
[Python time-zone data sources](https://docs.python.org/3/library/zoneinfo.html#data-sources)

## Reproduce the existing crash window

With the [PostgreSQL test service](../tests/infrastructure/README.md) running, use the integration
test below. It exits a separate worker process at acknowledgment, expires the original lease
directly in PostgreSQL, and claims both deliveries with the same public task ID. This test
characterizes the queue-only path. The durable-mode tests assert a single recoverable job at the
corresponding fault boundary.

```sh
uv run --locked --all-extras python -m pytest \
  tests/integration/drivers/test_postgres_driver_integration.py \
  -k retry_crash_after_publish -o addopts='' -q
```
