# Integration test infrastructure

Run from the repository root with Docker and the Compose plugin. The [Compose file](docker-compose.yml) defines the same services as the Linux CI jobs.

```sh
uv sync --locked --all-extras --group dev
docker compose -f tests/infrastructure/docker-compose.yml up --wait --wait-timeout 150
uv run --locked --all-extras python -m pytest tests/integration -o addopts='' -q
docker compose -f tests/infrastructure/docker-compose.yml down
```

For both unit and integration tests, run `just ci` while the services are up. To diagnose a service startup failure, run `docker compose -f tests/infrastructure/docker-compose.yml logs SERVICE` with a service name from the table.

| Service | Loopback port | Test access |
| --- | --- | --- |
| `redis` | 6379 | Default local Redis URL |
| `postgres` | 5432 | Database `test_db`, user and password `test` |
| `mysql` | 3306 | Database `test_db`, user and password `test` |
| `rabbitmq` | 5672 (AMQP), 15672 (management) | User and password `test` |
| `sqs` | 4566 | Moto SQS endpoint with test credentials |

The session fixture in [`tests/conftest.py`](../conftest.py) runs the PostgreSQL and MySQL queue migrations when integration tests are collected. The database images load the [PostgreSQL](postgres-init/orm-tables.sql) and [MySQL](mysql-init/orm-tables.sql) ORM fixtures on first initialization. Use `down --volumes` only to reset the local test data and rerun database initialization.

The Redis AOF crash test starts a private server on a Unix socket so it can kill and restart the
process without touching the Compose service. Install `redis-server` on a POSIX test host to run
that case. The Linux release workflow provides the binary.

[`verify_release_install.py`](verify_release_install.py) checks the wheel's version, event loop, architecture, and basic client behavior in the release workflow.

With PostgreSQL and Redis running, use [`verify_durable_wheel.py`](verify_durable_wheel.py) to
test durable results from a built wheel. Replace the path below with the wheel produced by
`uv build --wheel`. Each run isolates its jobs in a temporary table or namespace and starts
the producer, worker, and result reader as separate processes.

```sh
uv run --no-project --isolated --no-build --with "/path/to/asynctasq.whl[postgres]" \
  python -I tests/infrastructure/verify_durable_wheel.py postgres
uv run --no-project --isolated --no-build --with "/path/to/asynctasq.whl[redis]" \
  python -I tests/infrastructure/verify_durable_wheel.py redis
```
