# PostgreSQL durable job lifecycle

This contract defines opt-in durable PostgreSQL mode for v2.1. An accepted job has one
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

Assign a fresh claim token on every acquisition, including after lease expiry. Scope mutations
to the job ID and require the matching token, expected state, and a live deadline under the row
lock. A deadline equal to the database clock is expired. Start with fixed leases sized for task
execution and settlement. A task's execution timeout remains a separate deadline. Use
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
| Retry | Running → queued | The current owner applies the retry policy and remaining budget. Set the next availability time and clear the claim on the same delivery. Retain the original inputs and counted attempt. |
| Finish | Running → succeeded or failed | Store the result or failure on the job row and settle its delivery in the same commit. |
| Recover | Expired running → claimed queued or failed | With budget remaining, replace the expired token and take a new claim. With budget exhausted, commit a failure for the lost final attempt and settle the delivery. Lease recovery preserves the count until the next start commits. |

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

Treat a deterministic result encoding or size failure as terminal because the task may already
have produced effects. Run any best-effort failure hook after the winning terminal transaction
commits. The hook and task code can make external calls outside the transaction. Use an
application-level idempotency key for effects that must be safe to repeat.

## Submission keys and retention

Scope an optional submission key to the application, queue, and stable task name. Store its
association and input fingerprint in the submission transaction. An equivalent request returns the
existing task ID, including after a lost submit response. Conflicting reuse returns a conflict.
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

1. Apply the additive, versioned schema migration through the same definition used by CLI and
   programmatic setup. Place durable jobs in a dedicated queue table. A durable worker verifies
   the expected schema and table before polling. An existing version 1 durable table upgrades
   in place and keeps its jobs and results. Apply that index migration during a pause in durable
   writes on busy installations.
2. Start compatible workers on that table before enabling durable submissions. Keep v2.0.3
   producers and workers on their queue-only tables with their existing signing configuration.
   Run the candidate in queue-only mode to consume work already in those tables.
3. To roll back, stop durable intake and leave compatible workers available to drain outstanding
   durable jobs. Keep retained outcomes readable through their expiry. Queue-only traffic can run
   throughout the drain.

The [durable integration tests](../tests/integration/drivers/test_postgres_durable_jobs_integration.py)
exercise competing claims, worker exits before and after start, lost commit responses,
version 1 upgrades, and bounded retention.

## v2.1 candidate compatibility

The initial local release checks on 2026-12-13 and 2026-12-14 used a wheel and source distribution
built from the v2.1 working tree with the existing `2.0.3` package metadata. The production and TestPyPI
candidate distributions passed strict Twine checks. Rebuilding from the production source
distribution produced identical wheel contents. The installed TestPyPI wheel reported its
distribution version. All five driver extras and the FastAPI, monitoring, SQLAlchemy, Django, and
Tortoise extras passed isolated installation and import checks.

| Target | Python | Result |
| --- | --- | --- |
| macOS 27.2.1 arm64 | 3.12, 3.13, 3.14, 3.15 | 1,680 unit tests passed per version. Isolated asyncio and uvloop wheel checks passed on all four. |
| macOS arm64 integration | 3.12 | 248 driver, process, and ORM integration tests passed with PostgreSQL 19.0, MySQL 26.10.0, and Redis 8.12.2. All 45 SQS tests passed against Moto 5.2.6. |
| Ubuntu 24.04 arm64 | 3.12, 3.15 | All 2,051 tests passed per version. Isolated asyncio, uvloop, and durable PostgreSQL wheel checks passed. |
| Ubuntu 24.04 x86-64 via Rosetta | 3.12, 3.15 | All 2,051 tests passed per version. Isolated asyncio, uvloop, and durable PostgreSQL wheel checks passed. |
| Windows x64 and arm64 | 3.12, 3.15 | Binary dependency resolution passed for the candidate wheel with the Winloop extra. The Windows runtime and unit tests still need native runners. |

The Ubuntu runs used the digest-pinned Redis, PostgreSQL, MySQL, RabbitMQ, and Moto images from
the integration stack. The x86-64 test process ran under Rosetta on an arm64 host in a separate
service network. SQS integration coverage used the Moto emulator. [Integration services](../tests/infrastructure/docker-compose.yml)

On PostgreSQL 19.0, installed-wheel checks used separate producer, worker, and reader
processes on Python 3.12 and 3.15. For the rolling-upgrade check, the wheel built from the
`v2.0.3` tag populated legacy tables with ready and delayed jobs. With signed and unsigned
traffic, the candidate consumed those jobs after migration reruns, durable jobs drained
alongside legacy traffic, and legacy workers continued consuming after rollback. Retained
durable outcomes remained readable. Ruff and Pyright passed, and the locked dependency audit
reported no known vulnerabilities.

Tortoise ORM timestamp tests required the IANA time-zone database in the minimal Ubuntu x86-64
container. Install the operating system's time-zone data or use Python's `tzdata` package when
the worker image lacks that database. [Python time-zone data sources](https://docs.python.org/3/library/zoneinfo.html#data-sources)

The follow-up audit on 2026-12-14 reran 1,806 unit, PostgreSQL, and ORM tests on Python 3.12 and
1,680 unit tests on Python 3.15. The rebuilt wheel passed separate-process PostgreSQL checks on
both versions. It reused signed submission keys, read a retained result, and completed a queued
job from the earlier durable wheel. A restricted role could inspect metadata while PostgreSQL
denied it access to inputs, results, and deletion. The rebuilt production and TestPyPI
distributions passed strict Twine checks, and the production source distribution rebuilt the
same wheel contents using the release workflow's pinned `uv`.

The Ubuntu results above cover the earlier candidate build. The hosted release matrix,
including the native Windows x64 and arm64 runs, remains pending. [Release workflow](../.github/workflows/release-checks.yml)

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
