"""Shared event loop and database migration fixtures."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import logging
import os

import pytest

from asynctasq.utils.loop import _accelerated_loop_factory

logger = logging.getLogger(__name__)


def pytest_asyncio_loop_factories() -> dict[str, Callable[[], asyncio.AbstractEventLoop]]:
    factory = _accelerated_loop_factory() or asyncio.new_event_loop
    return {factory.__module__.split(".")[0]: factory}


@pytest.fixture
def event_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """Provide a managed loop for synchronous fixtures that run coroutines."""
    with asyncio.Runner(loop_factory=_accelerated_loop_factory()) as runner:
        yield runner.get_loop()


@pytest.fixture(scope="session", autouse=True)
def ensure_migrations(request: pytest.FixtureRequest) -> None:
    """Prepare the SQL queues when a session includes integration tests."""
    import subprocess
    import sys

    integration_dir = request.config.rootpath / "tests" / "integration"
    if not os.path.exists("src/asynctasq") or not any(
        item.path.is_relative_to(integration_dir) for item in request.session.items
    ):
        return

    logger.info("🚀 Running database migrations for test infrastructure...")

    # PostgreSQL migration
    try:
        result = subprocess.run(
            [sys.executable, "-m", "asynctasq", "migrate", "--driver", "postgres"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            logger.info("✅ PostgreSQL migration completed")
        else:
            # Log but don't fail - tests might not need postgres
            logger.warning(f"⚠️  PostgreSQL migration skipped or failed: {result.stderr}")
    except Exception as e:
        logger.warning(f"⚠️  PostgreSQL migration failed: {e}")

    # MySQL migration
    try:
        result = subprocess.run(
            [sys.executable, "-m", "asynctasq", "migrate", "--driver", "mysql"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            logger.info("✅ MySQL migration completed")
        else:
            # Log but don't fail - tests might not need mysql
            logger.warning(f"⚠️  MySQL migration skipped or failed: {result.stderr}")
    except Exception as e:
        logger.warning(f"⚠️  MySQL migration failed: {e}")

    logger.info("✅ Migration setup complete")
