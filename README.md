# AsyncTasQ

[![Tests](https://raw.githubusercontent.com/adamrefaey/asynctasq/refs/heads/codex/ci-badges/tests.svg)](https://github.com/adamrefaey/asynctasq/actions/workflows/ci.yml)
[![Coverage](https://raw.githubusercontent.com/adamrefaey/asynctasq/refs/heads/codex/ci-badges/coverage.svg)](https://github.com/adamrefaey/asynctasq/actions/workflows/ci.yml)
[![Python Version](https://raw.githubusercontent.com/adamrefaey/asynctasq/main/.github/python-version.svg)](https://www.python.org/downloads/)
[![PyPI Version](https://img.shields.io/pypi/v/asynctasq)](https://pypi.org/project/asynctasq/)

AsyncTasQ is an asyncio task queue for Python 3.12 and later. Define tasks as functions or classes and run them in a worker backed by Redis, PostgreSQL, MySQL, RabbitMQ, or Amazon SQS.

- Run async I/O on the worker loop, blocking I/O in threads, and CPU-bound tasks in subprocesses.
- Schedule delayed jobs and configure retries and failure handling.
- Use FastAPI lifespan integration, ORM references for SQLAlchemy, Django, and Tortoise, and optional Redis Pub/Sub monitoring.

## Quick start

Start a local Redis server on port 6379. [Redis installation](https://redis.io/docs/latest/install/install-stack/)

In a uv project, add AsyncTasQ with the command below. Run `uv init` first for a new project. With pip, install using `python -m pip install "asynctasq[redis]"`, then run the Python commands in that environment without the `uv run` prefix.

```sh
uv add "asynctasq[redis]"
```

Save a task in `app_tasks.py`. Both the producer and worker must be able to import this module.

```python
from asynctasq import task


@task
async def greet(name: str) -> None:
    print(f"Hello, {name}!", flush=True)
```

Save the producer in `producer.py`.

```python
from asynctasq import init, run

from app_tasks import greet


async def main() -> None:
    init()
    task_id = await greet("Ada").dispatch()
    print(f"Queued {task_id}")


if __name__ == "__main__":
    run(main())
```

Start the worker from the project directory. It imports `app_tasks` before listening on `default`.

```sh
uv run python -m asynctasq worker --task-module app_tasks
```

Run the producer in a second terminal from the same directory. It prints a dispatch ID, and the worker prints the greeting.

```sh
uv run python producer.py
```

The example uses the default Redis URL, `redis://localhost:6379`. Run `uv run python -m asynctasq publish` to create an editable `.env.example`. [Environment variables](https://github.com/adamrefaey/asynctasq/blob/main/docs/environment-variables.md)

## Documentation

| Topic | Guides |
| --- | --- |
| Setup | [Installation](https://github.com/adamrefaey/asynctasq/blob/main/docs/installation.md), [configuration](https://github.com/adamrefaey/asynctasq/blob/main/docs/configuration.md), [environment variables](https://github.com/adamrefaey/asynctasq/blob/main/docs/environment-variables.md), [queue drivers](https://github.com/adamrefaey/asynctasq/blob/main/docs/queue-drivers.md) |
| Tasks | [Task definitions](https://github.com/adamrefaey/asynctasq/blob/main/docs/task-definitions.md), [function examples](https://github.com/adamrefaey/asynctasq/blob/main/docs/examples/function-based-tasks.md), [class examples](https://github.com/adamrefaey/asynctasq/blob/main/docs/examples/class-based-tasks.md) |
| Durable PostgreSQL jobs | [Submission and results](https://github.com/adamrefaey/asynctasq/blob/main/docs/examples/postgres-results.md), [replay progress with FastAPI](https://github.com/adamrefaey/asynctasq/blob/main/docs/examples/fastapi-progress.md), [lifecycle and upgrade guide](https://github.com/adamrefaey/asynctasq/blob/main/docs/postgres-job-lifecycle.md) |
| Workers | [Running workers](https://github.com/adamrefaey/asynctasq/blob/main/docs/running-workers.md), [CLI reference](https://github.com/adamrefaey/asynctasq/blob/main/docs/cli-reference.md), [event loops](https://github.com/adamrefaey/asynctasq/blob/main/docs/event-loop-integration.md) |
| Integrations | [FastAPI](https://github.com/adamrefaey/asynctasq/blob/main/docs/framework-integrations.md), [ORMs](https://github.com/adamrefaey/asynctasq/blob/main/docs/orm-integrations.md), [monitoring](https://github.com/adamrefaey/asynctasq/blob/main/docs/monitoring.md) |
| Production | [Deployment practices](https://github.com/adamrefaey/asynctasq/blob/main/docs/best-practices.md), [retries and failures](https://github.com/adamrefaey/asynctasq/blob/main/docs/error-handling-architecture.md) |

Upgrading from 1.x? Review the [v2.0.0 breaking changes and upgrade steps](https://github.com/adamrefaey/asynctasq/releases/tag/v2.0.0) before deploying new producers and workers.

## Contributing

See the [contributor guide](https://github.com/adamrefaey/asynctasq/blob/main/CONTRIBUTING.md) for development setup and testing. Report bugs and request features in [GitHub Issues](https://github.com/adamrefaey/asynctasq/issues).

AsyncTasQ is maintained by [Adam Refaey](https://github.com/adamrefaey) and licensed under the [MIT License](https://github.com/adamrefaey/asynctasq/blob/main/LICENSE).
