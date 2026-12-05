# Event-loop integration

AsyncTasQ dispatches and runs embedded workers in the caller's event loop. Use the runner that owns your application's lifecycle.

## Standalone scripts and CLI

Use `asynctasq.run(main())` in a standalone script. The CLI uses the same runner. It selects Winloop on Windows or uvloop on Linux and macOS when installed, otherwise it uses standard asyncio. Install the [`fast-loop` extra](installation.md#extras) to get the platform's accelerator on supported CPython builds. Import errors in an installed accelerator surface at startup.

`run()` releases AsyncTasQ resources before closing its loop. See the [README quick start](../README.md#quick-start) for a complete producer.

For a standard asyncio or custom-loop script, await `cleanup()` in your lifecycle so dispatchers and event clients close on the loop that created them. Python's runner accepts a `loop_factory` for custom event loops. [Python runner documentation](https://docs.python.org/3/library/asyncio-runner.html)

```python
import asyncio

from asynctasq import cleanup, init

from app_tasks import greet


async def main() -> None:
    init()
    try:
        await greet("Ada").dispatch()
    finally:
        await cleanup()


if __name__ == "__main__":
    asyncio.run(main())
```

## Existing event loop

In an ASGI app, a notebook, or an async test, await task dispatch directly. Embedded workers also run on the existing loop. Use the host's own startup and shutdown mechanism, for example the [FastAPI lifespan integration](framework-integrations.md).

AsyncTasQ registers a loop-close callback when possible. In long-running hosts, call `await cleanup()` explicitly when the application or test that owns those resources shuts down. The callback uses the same cleanup path as a fallback.

## Connection ownership

- Dispatchers returned by `asynctasq.core.dispatcher.get_dispatcher()` are cached per running loop and driver. Use them and run `cleanup()` on that loop. Create a separate driver for another active loop.
- When constructing `Dispatcher(driver)` directly, manage the primary driver's connection yourself. Cleanup releases owned dispatcher drivers and any overrides the dispatcher created.
- A cached dispatcher and a worker on the same loop can share a driver. The last owner to release it closes the connection.
- For a bound worker, wait for worker shutdown before tearing down caller-owned services such as ORM engines.
