# CLI reference

Run these commands from your project directory using the Python environment where you installed AsyncTasQ. In a uv project, prefix them with `uv run`. The `asynctasq` console command also works for task modules already installed in that environment.

```sh
python -m asynctasq --help
python -m asynctasq worker --help
python -m asynctasq migrate --help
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
- `--force` runs the creation statements even when the schema check passes. This is a schema initializer. For changes to existing tables, use your database migration tooling.

See [SQL schema setup](queue-drivers.md#sql-schema-setup) for table names, DSN format, and TLS.

## Publish command

```sh
python -m asynctasq publish
python -m asynctasq publish --output-dir ./config
```

The command writes `.env.example` in the current directory or in `--output-dir`. Use `--force` to replace an existing template. Copy the template to `.env` in the directory where you will run AsyncTasQ and edit the values.
