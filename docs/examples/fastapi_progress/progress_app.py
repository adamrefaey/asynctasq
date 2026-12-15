"""Run a tenant-authorized PostgreSQL report API with resumable SSE."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
import re
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from progress_tasks import report
from pydantic import BaseModel, Field

from asynctasq import (
    Config,
    JobEventCursorExpiredError,
    JobEventPage,
    PostgresResultClient,
    TaskCancelledError,
    TaskFailedError,
    TaskInspection,
    TaskNotFoundError,
    TaskResultTimeoutError,
    TaskSubmissionConflictError,
)

_PAGE_SIZE = 16
_POLL_SECONDS = 0.5
_KEEPALIVE_SECONDS = 15.0
_SLUG = re.compile(r"[a-z0-9_-]{1,32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
_BEARER = HTTPBearer(auto_error=False)
_KEY = Annotated[str | None, Header(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
_VALUE = Annotated[int, Field(strict=True, ge=-1_000_000, le=1_000_000)]


class ReportInput(BaseModel):
    values: list[_VALUE] = Field(min_length=1, max_length=100)


def _credentials(tokens: Mapping[str, str]) -> dict[bytes, str]:
    if not 1 <= len(tokens) <= 32:
        raise ValueError("Configure between 1 and 32 demo tenants")
    queues: dict[bytes, str] = {}
    for tenant, token in tokens.items():
        if (
            not isinstance(tenant, str)
            or not _SLUG.fullmatch(tenant)
            or not isinstance(token, str)
            or not _TOKEN.fullmatch(token)
        ):
            raise ValueError(
                "Use a tenant slug and a URL-safe bearer token of 32 to 256 characters"
            )
        digest = sha256(token.encode()).digest()
        if digest in queues:
            raise ValueError("Use a different bearer token for each tenant")
        queues[digest] = f"reports_{tenant}"
    return queues


def _missing() -> HTTPException:
    return HTTPException(status_code=404, detail="Report not found")


def _result_client(request: Request) -> PostgresResultClient:
    return request.app.state.result_client


def _tenant_queue(
    request: Request, auth: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)]
) -> str:
    queue = None
    if auth is not None and len(auth.credentials) <= 256:
        queue = request.app.state.tenant_queues.get(sha256(auth.credentials.encode()).digest())
    if queue is None:
        raise HTTPException(
            status_code=401,
            detail="Valid bearer credentials required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return queue


_Client = Annotated[PostgresResultClient, Depends(_result_client)]
_Queue = Annotated[str, Depends(_tenant_queue)]


async def _owned_report(task_id: UUID, client: _Client, queue: _Queue) -> TaskInspection:
    try:
        info = await client.inspect(str(task_id))
    except TaskNotFoundError:
        raise _missing() from None
    if info.queue != queue:
        raise _missing()
    return info


_Owned = Annotated[TaskInspection, Depends(_owned_report)]


def _frame(kind: str, data: object, cursor: int | None = None) -> str:
    sequence = f"id: {cursor}\n" if cursor is not None else ""
    payload = json.dumps(jsonable_encoder(data), separators=(",", ":"))
    return f"{sequence}event: {kind}\ndata: {payload}\n\n"


async def _stream(
    client: PostgresResultClient, task_id: str, page: JobEventPage
) -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    ping_at = loop.time() + _KEEPALIVE_SECONDS
    try:
        while True:
            for event in page.events:
                yield _frame(event.kind, event, event.cursor)
                ping_at = loop.time() + _KEEPALIVE_SECONDS
            if page.complete:
                return
            if not page.has_more:
                if loop.time() >= ping_at:
                    yield ": keep-alive\n\n"
                    ping_at = loop.time() + _KEEPALIVE_SECONDS
                await asyncio.sleep(_POLL_SECONDS)
            page = await client.read_events(task_id, after=page.next_cursor, limit=_PAGE_SIZE)
    except JobEventCursorExpiredError as error:
        yield _frame("cursor_expired", {"oldest_cursor": error.oldest_cursor})
    except TaskNotFoundError:
        yield _frame("report_expired", {})


def create_app(config: Config, tokens: Mapping[str, str]) -> FastAPI:
    queues = _credentials(tokens)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with PostgresResultClient(config) as client:
            app.state.result_client = client
            yield

    app = FastAPI(lifespan=lifespan)
    app.state.tenant_queues = queues

    @app.post("/reports", status_code=202)
    async def submit(
        request: ReportInput, client: _Client, queue: _Queue, idempotency_key: _KEY = None
    ) -> dict[str, str]:
        try:
            handle = await client.submit(
                report(request.values), queue=queue, idempotency_key=idempotency_key
            )
        except TaskSubmissionConflictError:
            raise HTTPException(
                status_code=409, detail="Submission key is already in use"
            ) from None
        return {"id": handle.id}

    @app.get("/reports/{task_id}")
    async def status(info: _Owned) -> dict[str, object]:
        return {
            "id": info.task_id,
            "status": info.status,
            "attempt": info.current_attempt,
            "cancel_requested": info.cancel_requested,
        }

    @app.get("/reports/{task_id}/result")
    async def result(info: _Owned, client: _Client) -> JSONResponse:
        try:
            value = await client.handle(info.task_id).result(timeout=1)
        except TaskResultTimeoutError:
            return JSONResponse({"status": "pending"}, status_code=202)
        except TaskFailedError as error:
            raise HTTPException(status_code=409, detail={"code": error.code}) from None
        except TaskCancelledError:
            raise HTTPException(status_code=409, detail={"code": "cancelled"}) from None
        except TaskNotFoundError:
            raise _missing() from None
        return JSONResponse({"result": value})

    @app.post("/reports/{task_id}/cancel")
    async def cancel(info: _Owned, client: _Client) -> dict[str, str]:
        try:
            outcome = await client.cancel(info.task_id)
        except TaskNotFoundError:
            raise _missing() from None
        return {"status": outcome}

    @app.get("/reports/{task_id}/events")
    async def events(
        info: _Owned,
        client: _Client,
        last_event_id: Annotated[int, Header(ge=0, le=2**63 - 1)] = 0,
    ) -> StreamingResponse:
        try:
            page = await client.read_events(info.task_id, after=last_event_id, limit=_PAGE_SIZE)
        except JobEventCursorExpiredError as error:
            raise HTTPException(
                status_code=410,
                detail={"code": "cursor_expired", "oldest_cursor": error.oldest_cursor},
            ) from None
        except TaskNotFoundError:
            raise _missing() from None
        except ValueError:
            raise HTTPException(status_code=400, detail={"code": "invalid_cursor"}) from None
        return StreamingResponse(
            _stream(client, info.task_id, page),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return app


def from_environment() -> FastAPI:
    tokens = json.loads(os.environ["ASYNCTASQ_PROGRESS_TOKENS"])
    if not isinstance(tokens, dict):
        raise ValueError("ASYNCTASQ_PROGRESS_TOKENS must map tenants to bearer tokens")
    return create_app(Config.get(), tokens)
