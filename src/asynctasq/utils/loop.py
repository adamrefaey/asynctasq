"""Run a coroutine with a managed event loop and AsyncTasQ cleanup."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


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
    """Run coroutine using a new event loop with uvloop optimization.

    Creates a new event loop (uvloop if available, asyncio otherwise) and runs
    the coroutine to completion. This follows asyncio.run() semantics with
    automatic uvloop support and proper cleanup sequence.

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
    try:
        import uvloop
    except ImportError:
        logger.debug("Using asyncio.Runner (uvloop not available)")
        runner = asyncio.Runner()
    else:
        logger.debug("Using asyncio.Runner with uvloop")
        runner = asyncio.Runner(loop_factory=uvloop.new_event_loop)

    with runner as active_runner:
        try:
            return active_runner.run(coro)
        finally:
            try:
                active_runner.run(_cleanup_asynctasq())
            except Exception as error:
                logger.debug("AsyncTasQ cleanup completed with warnings: %s", error)
