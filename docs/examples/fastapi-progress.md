# Replay a report's progress with FastAPI

The [example application](fastapi_progress/) sends reports to durable PostgreSQL jobs. Each
tenant has a bearer credential and a server-assigned queue. Every task route checks the job's
queue before serving its status, result, cancellation, or history. A task ID from another tenant
returns HTTP 404.

## Run the example

From a checkout with PostgreSQL running, install the project with `uv sync --locked --all-extras`
and change to `docs/examples/fastapi_progress`. Set the same database settings and signing key on
the API and worker. Use a dedicated table for the example.

```sh
export ASYNCTASQ_DRIVER=postgres
export ASYNCTASQ_POSTGRES_DSN=postgresql://test:test@127.0.0.1:5432/test_db
export ASYNCTASQ_POSTGRES_DURABLE_TABLE=progress_demo
export ASYNCTASQ_TASK_SIGNING_KEY="$(uv run python -c 'import secrets; print(secrets.token_hex(32))')"
uv run python -m asynctasq migrate --driver postgres
```

In a terminal with those settings, start the worker for the `blue` tenant. The worker imports
the same task definitions as the API.

```sh
uv run python -m asynctasq worker --task-module progress_tasks --queues reports_blue
```

In the API terminal, generate a separate bearer token for that tenant and start the server.
Keep the token available to the caller in `REPORT_TOKEN`.

```sh
export REPORT_TOKEN="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export ASYNCTASQ_PROGRESS_TOKENS="{\"blue\":\"$REPORT_TOKEN\"}"
uv run --with uvicorn uvicorn progress_app:from_environment --factory --host 127.0.0.1
```

## Submit and reconnect

```sh
report_id=$(curl -fsS http://127.0.0.1:8000/reports \
  -H "Authorization: Bearer $REPORT_TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: report-1' -d '{"values":[2,3,5]}' |
  uv run python -c 'import json,sys; print(json.load(sys.stdin)["id"])')

curl -NsS "http://127.0.0.1:8000/reports/$report_id/events" \
  -H "Authorization: Bearer $REPORT_TOKEN"
```

Each SSE `id` is a cursor for this report. Keep the last ID you consumed and send it as
`Last-Event-ID` on reconnect. A browser client can use a fetch-based SSE reader to send the bearer
header. Status is available at `GET /reports/{id}` and the stored result at `GET /reports/{id}/result`.
Use `POST /reports/{id}/cancel` to cancel or request cancellation.

The stream sends one bounded page at a time and releases its database connection between reads.
An expired cursor receives HTTP 410 with `oldest_cursor`. If the gap opens after the stream starts,
the API sends a `cursor_expired` event and closes the stream. Fetch status and reconnect without
an old cursor to replay the available history. Submit `{"values":[0]}` to exercise a failed
report. Status, results, and history expose a failure code without the task's exception text.

The demo uses a dedicated table, static tenant credentials, and a loopback listener. In an
application, use its identity provider and TLS, and keep bearer credentials out of URLs.
[PostgreSQL progress contract](../postgres-job-lifecycle.md#replay-job-history)
