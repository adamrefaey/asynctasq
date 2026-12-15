# Framework integrations

The [FastAPI progress example](examples/fastapi-progress.md) uses durable PostgreSQL jobs with
tenant authorization, cancellation, and resumable server-sent events.

## FastAPI integration

Install the FastAPI and broker extras plus an ASGI server. This example uses Redis and the `greet` task from the [README quick start](../README.md#quick-start).

```sh
uv add "asynctasq[fastapi,redis]" uvicorn
```

Save the following as `api.py` alongside `app_tasks.py`.

```python
from typing import Annotated

from fastapi import Depends, FastAPI, status

from asynctasq import AsyncTasQIntegration, Dispatcher

from app_tasks import greet

integration = AsyncTasQIntegration()
app = FastAPI(lifespan=integration.lifespan)


@app.post("/greetings/{name}", status_code=status.HTTP_202_ACCEPTED)
async def queue_greeting(
    name: str,
    dispatcher: Annotated[Dispatcher, Depends(integration.get_dispatcher)],
) -> dict[str, str]:
    task_id = await dispatcher.dispatch(greet(name))
    return {"task_id": task_id}
```

Start the API and worker in separate terminals. Both use the same [backend settings](environment-variables.md).

```sh
uv run uvicorn api:app
```

```sh
uv run python -m asynctasq worker --task-module app_tasks
```

```sh
curl -X POST http://127.0.0.1:8000/greetings/Ada
```

The route returns HTTP 202 with a task ID. The worker prints the greeting. Protect dispatch routes with your application's authorization before exposing them to other users.

The integration connects its driver when the lifespan starts and disconnects it at shutdown. It uses an explicit `driver=` first, then a driver built from `config=`, then the global configuration. Use the injected dispatcher to reuse that connection. Calling a task's own `dispatch()` uses the default dispatcher cache.

When the app has its own lifespan, enter `integration.lifespan(app)` as an async context manager within it. To enable producer events, call `init()` at startup and `await cleanup()` during shutdown on the same loop. For tests, install `httpx` and use `TestClient(app)` as a context manager so lifespan hooks execute. [FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/) · [Testing lifespan](https://fastapi.tiangolo.com/advanced/testing-events/)

If FastAPI 0.165.1 returns HTTP 500 from OpenTelemetry's `get_logger()` with `opentelemetry-api==1.46.0`, upgrade the OpenTelemetry API in your project's lockfile. Version 1.46.1 restores the logging call used by FastAPI. [OpenTelemetry 1.46.1 release](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.46.1)
