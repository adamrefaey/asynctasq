"""Run a coroutine with a managed event loop and AsyncTasQ cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from importlib import import_module
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)


def _accelerated_loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    name = "winloop" if sys.platform == "win32" else "uvloop"
    try:
        return import_module(name).new_event_loop
    except ModuleNotFoundError as error:
        if error.name != name:
            raise
        return None


async def _cleanup_asynctasq():
    """Cleanup AsyncTasQ resources if initialized."""
    try:
        from asynctasq.core.dispatcher import cleanup

        await cleanup()
    except TimeoutError:
        logger.warning("AsyncTasQ cleanup timed out")
    except Exception:
        # Ignore cleanup errors
        pass

    # Cleanup user-supplied SQLAlchemy engine
    try:
        from sqlalchemy.ext.asyncio import AsyncEngine

        from asynctasq.config import Config

        config = Config.get()
        if config.sqlalchemy_engine and isinstance(config.sqlalchemy_engine, AsyncEngine):
            try:
                await config.sqlalchemy_engine.dispose()
            except Exception:
                pass
    except ImportError:
        pass
    except Exception:
        pass


def run(coro: Any):
    """Run a coroutine with the installed accelerator or standard asyncio.

    Creates an event loop with Winloop on Windows or uvloop on other
    platforms when the module is installed. AsyncTasQ resources are
    released on that loop before it closes.

    Args:
        coro: The coroutine to run

    Returns:
        The result of the coroutine

    Raises:
        RuntimeError: If called from within a running event loop

    In an existing async context, await the coroutine directly.

    Example:
        >>> from asynctasq.utils.loop import run
        >>> async def main():
        ...     await some_async_task()
        >>> run(main())
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "asynctasq.utils.loop.run() cannot be called from a running event loop. "
            "Use 'await' directly instead. For automatic cleanup in running loops, "
            "call asynctasq.init() to register cleanup hooks."
        )
    with asyncio.Runner(loop_factory=_accelerated_loop_factory()) as runner:
        try:
            return runner.run(coro)
        finally:
            try:
                runner.run(_cleanup_asynctasq())
            except Exception as error:
                logger.debug("AsyncTasQ cleanup completed with warnings: %s", error)
