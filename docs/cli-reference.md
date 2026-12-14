# CLI reference

Run these commands from your project directory using the Python environment where you installed AsyncTasQ. In a uv project, prefix them with `uv run`. The `asynctasq` console command also works for task modules already installed in that environment.

```sh
python -m asynctasq --help
python -m asynctasq worker --help
python -m asynctasq migrate --help
python -m asynctasq tasks inspect --help
python -m asynctasq tasks prune --help
python -m asynctasq publish --help
```

## Worker command

```sh
python -m asynctasq worker --task-module myapp.tasks --queues high,default --concurrency 10
```

| Option | Behavior |
| --- | --- |
| `--driver DRIVER` | Overrides `ASYNCTASQ_DRIVER`. Defaults to Redis when the setting is absent. |
| `--task-module MODULE` | Imports a module before consuming. Repeat for multiple modules. These arguments replace `ASYNCTASQ_TASK_MODULES` for this worker. |
| `--queues NAME[,NAME...]` | Queues in polling order. Defaults to `default`. |
| `--concurrency N` | Maximum concurrent task executions. Must be positive. Defaults to 10. |
| `--repository-keep-completed-tasks` | Retains completed records on drivers that support retention. |
| `--task-defaults-retry-strategy fixed\|exponential` | Overrides retry strategy in the worker. |

Use the environment for credentials, signing, and event emitters. The command help lists connection and driver overrides. Use task settings for execution and visibility timeouts. To customize process pools, pass the settings to a programmatic worker. [Environment variables](environment-variables.md) · [Task configuration](task-definitions.md#task-configuration) · [Process pools](configuration.md#process-pool-configuration)

## Migrate command

Run this command once before using a new PostgreSQL or MySQL queue database. Set the matching DSN in the environment.

```sh
python -m asynctasq migrate --driver postgres
python -m asynctasq migrate --driver mysql --dry-run
```

- Choose the backend with `--driver`. The migration default is always `postgres`.
- `--dry-run` connects to the selected database and prints schema statements without applying them.
- `--force` runs schema setup even when the initial check passes.
- With `ASYNCTASQ_POSTGRES_DURABLE_TABLE` set, the command applies the versioned durable schema in the current PostgreSQL schema. [Durable lifecycle](postgres-job-lifecycle.md#enable-durable-jobs)

See [SQL schema setup](queue-drivers.md#sql-schema-setup) for table names, DSN format, and TLS.

## Task inspection

Set the same PostgreSQL DSN and durable table your producer uses, then pass the UUID returned
by `dispatch()` or `TaskHandle.id`.

```sh
python -m asynctasq tasks inspect "$task_id"
```

The command prints JSON with the task state, queue, attempt counts, timestamps, and any sanitized
failure summary. Unknown task IDs produce an error and exit status 1. Use the result client to
retrieve a task's return value. [Durable PostgreSQL example](examples/postgres-results.md)

## Task retention

Prune finished durable jobs when their results and submission keys have served their retention
window. This command removes up to 1,000 rows completed at least seven days ago and reports the
deleted count as JSON.

```sh
python -m asynctasq tasks prune --older-than 604800 --limit 1000
```

Set `--older-than` in seconds and repeat the command for additional batches. Running, queued,
and delayed jobs stay eligible. A submission key becomes reusable when its job is pruned.
Grant the maintenance role `USAGE` on the schema and `SELECT` and `DELETE` on the durable table.
[Durable lifecycle](postgres-job-lifecycle.md#submission-keys-and-retention)

## Publish command

```sh
python -m asynctasq publish
python -m asynctasq publish --output-dir ./config
```

The command writes `.env.example` in the current directory or in `--output-dir`. Use `--force` to replace an existing template. Copy the template to `.env` in the directory where you will run AsyncTasQ and edit the values.
