"""Verify the FastAPI example against PostgreSQL and a bounded ASGI connection."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import import_module
import os
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest
import pytest_asyncio
from starlette.types import Message

from asynctasq import Config, DriverFactory, PostgresConfig, Worker
from asynctasq.drivers._postgres_job_schema import EVENT_RETENTION
from asynctasq.drivers._postgres_jobs import PostgresJobClaim, postgres_job_store
from asynctasq.serializers import MsgspecSerializer

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
_TOKENS = {"blue": "blue-test-" + "b" * 32, "amber": "amber-test-" + "a" * 32}


def _headers(tenant: str = "blue") -> dict[str, str]:
    return {"Authorization": f"Bearer {_TOKENS[tenant]}"}


@pytest_asyncio.fixture
async def demo(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[FastAPI, Config]]:
    example = Path(__file__).resolve().parents[2] / "docs" / "examples" / "fastapi_progress"
    monkeypatch.syspath_prepend(str(example))
    create_app = import_module("progress_app").create_app

    dsn = os.getenv("ASYNCTASQ_POSTGRES_DSN", "postgresql://test:test@127.0.0.1:5432/test_db")
    schema = f"fastapi_progress_{uuid4().hex}"
    admin = await asyncpg.connect(dsn)
    await admin.execute(f"CREATE SCHEMA {schema}")
    separator = "&" if "?" in dsn else "?"
    config = Config(
        driver="postgres",
        task_signing_key=SecretStr("22" * 32),
        postgres=PostgresConfig(
            dsn=f"{dsn}{separator}search_path={schema}",
            durable_table="reports",
            min_pool_size=1,
            max_pool_size=3,
        ),
    )
    driver = DriverFactory.create("postgres", config)
    store = postgres_job_store(driver)
    assert store is not None
    try:
        await store.migrate()
        app = create_app(config, _TOKENS)
        async with app.router.lifespan_context(app):
            yield app, config
    finally:
        await driver.disconnect()
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


async def _run_worker(config: Config) -> None:
    worker = Worker(
        DriverFactory.create("postgres", config),
        queues=["reports_blue"],
        concurrency=1,
        max_tasks=1,
        config=config,
    )
    await asyncio.wait_for(worker.start(handle_signals=False), 8)


@asynccontextmanager
async def _stream(
    app: FastAPI, path: str, *, last_id: int | None = None
) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
    # A one-message buffer models an ASGI server applying backpressure to the app.
    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
    disconnect = asyncio.Event()
    first = True
    headers = _headers()
    if last_id is not None:
        headers["Last-Event-ID"] = str(last_id)

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 1),
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
    }

    async def send(message: Message) -> None:
        await messages.put(dict(message))

    connection = asyncio.create_task(app(scope, receive, send))
    try:
        yield messages
    finally:
        disconnect.set()
        await asyncio.wait_for(connection, 5)


async def _get(messages: asyncio.Queue[dict[str, Any]]) -> dict[str, Any]:
    return await asyncio.wait_for(messages.get(), 5)


async def _submit(
    client: AsyncClient, values: list[int], *, tenant: str = "blue", key: str | None = None
) -> str:
    headers = _headers(tenant)
    if key is not None:
        headers["Idempotency-Key"] = key
    response = await client.post("/reports", headers=headers, json={"values": values})
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def test_each_route_authorizes_tenant_and_redacts_task_failure(demo) -> None:
    app, config = demo
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        anonymous = await client.post("/reports", json={"values": [1]})
        assert anonymous.status_code == 401
        assert anonymous.headers["WWW-Authenticate"] == "Bearer"
        report = await _submit(client, [1], key="same")
        assert await _submit(client, [1], key="same") == report
        other = await _submit(client, [1], tenant="amber", key="same")
        assert other != report
        conflict = await client.post(
            "/reports",
            headers={**_headers(), "Idempotency-Key": "same"},
            json={"values": [2]},
        )
        assert conflict.status_code == 409

        path = f"/reports/{report}"
        for method, suffix in [
            ("GET", ""),
            ("GET", "/result"),
            ("GET", "/events"),
            ("POST", "/cancel"),
        ]:
            response = await client.request(method, path + suffix, headers=_headers("amber"))
            assert response.status_code == 404
            assert response.json() == {"detail": "Report not found"}
        pending = await client.get(path + "/result", headers=_headers())
        assert pending.status_code == 202
        cancelled = await client.post(path + "/cancel", headers=_headers())
        assert cancelled.json() == {"status": "cancelled"}
        assert (await client.get(path + "/result", headers=_headers())).json() == {
            "detail": {"code": "cancelled"},
        }
        failure = await _submit(client, [0])
        await _run_worker(config)
        failure_path = f"/reports/{failure}"
        result = await client.get(failure_path + "/result", headers=_headers())
        assert result.status_code == 409 and result.json() == {
            "detail": {"code": "execution_error"}
        }
        events = await client.get(failure_path + "/events", headers=_headers())
        assert '"failure_code":"execution_error"' in events.text
        assert "nonzero" not in events.text and "traceback" not in events.text


async def test_stream_reconnect_reads_only_after_last_event_id(demo) -> None:
    app, config = demo
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        report = await _submit(client, [2, 3, 5])
        path = f"/reports/{report}"
        async with _stream(app, path + "/events") as messages:
            start = await _get(messages)
            assert start["status"] == 200
            assert (b"cache-control", b"no-store") in start["headers"]
            assert (await _get(messages))["body"].startswith(b"id: 1\nevent: submitted\n")
        await _run_worker(config)
        response = await client.get(path + "/events", headers={**_headers(), "Last-Event-ID": "1"})
        assert response.status_code == 200
        assert response.text.startswith("id: 2\nevent: started\n")
        assert "event: submitted" not in response.text
        assert '"percent":100' in response.text and "event: succeeded" in response.text
        result = await client.get(path + "/result", headers=_headers())
        assert result.json() == {"result": {"count": 3, "total": 10}}


async def test_slow_stream_and_expired_cursor_receive_gap_signals(demo) -> None:
    app, config = demo
    driver = DriverFactory.create("postgres", config)
    store = postgres_job_store(driver)
    assert store is not None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            report = await _submit(client, [1])
            path = f"/reports/{report}/events"
            async with _stream(app, path) as messages:
                assert (await _get(messages))["status"] == 200
                claim = await store.claim("reports_blue")
                assert isinstance(claim, PostgresJobClaim) and claim.task_id == UUID(report)
                assert await store.start(claim) == 1
                for progress in range(EVENT_RETENTION + 24):
                    assert await store.report_progress(claim, progress % 101)
                result = MsgspecSerializer().serialize({"result": 1})
                assert await store.finish(claim, result=result) == "succeeded"

                chunks = []
                while (message := await _get(messages)).get("more_body"):
                    chunks.append(message["body"])
                assert b"event: cursor_expired" in b"".join(chunks)

            gone = await client.get(path, headers={**_headers(), "Last-Event-ID": "1"})
            assert gone.status_code == 410
            assert gone.json()["detail"]["code"] == "cursor_expired"
            future = await client.get(path, headers={**_headers(), "Last-Event-ID": "1000"})
            assert future.status_code == 400
            latest = await client.get(path, headers=_headers())
            assert latest.status_code == 200 and "event: succeeded" in latest.text
    finally:
        await driver.disconnect()
