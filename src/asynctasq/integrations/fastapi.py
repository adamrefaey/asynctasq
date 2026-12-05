"""FastAPI integration for asynctasq.

Provides seamless integration with FastAPI applications through lifespan management
and dependency injection.
"""

from contextlib import asynccontextmanager
import logging
from typing import TYPE_CHECKING, Any

from asynctasq.config import Config
from asynctasq.core.dispatcher import Dispatcher
from asynctasq.core.driver_factory import DriverFactory
from asynctasq.drivers.base_driver import BaseDriver

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


logger = logging.getLogger(__name__)


class AsyncTasQIntegration:
    """Manage a driver and dispatcher with the FastAPI lifespan.

    Pass the integration's lifespan to FastAPI and inject its get_dispatcher
    dependency into routes that enqueue tasks. See docs/framework-integrations.md
    for a working app and worker example.
    """

    def __init__(
        self,
        config: Config | None = None,
        driver: BaseDriver | None = None,
    ) -> None:
        """Initialize FastAPI integration.

        Args:
            config: Optional configuration. If None, uses global config or loads from environment.
            driver: Optional driver instance. If provided, uses this driver instead of creating one.

        Note:
            If both `config` and `driver` are provided, `driver` takes precedence.
            If neither is provided, loads configuration from environment variables.
        """
        self._config = config
        self._driver = driver
        self._dispatcher: Dispatcher | None = None
        self._initialized = False

    @asynccontextmanager
    async def lifespan(self, app: Any) -> "AsyncGenerator[None, None]":
        """FastAPI lifespan context manager.

        Handles startup and shutdown of queue drivers:
        - Startup: Initializes configuration, creates driver, connects to backend
        - Shutdown: Disconnects driver and cleans up resources

        Args:
            app: FastAPI application instance

        Yields:
            None (control returns to FastAPI during app lifetime)
        """
        # Startup
        await self._startup()

        try:
            yield
        finally:
            # Shutdown
            await self._shutdown()

    async def _startup(self) -> None:
        """Initialize driver and dispatcher on FastAPI startup."""
        if self._initialized:
            return

        try:
            # Determine configuration
            if self._driver is not None:
                # Use provided driver instance
                driver = self._driver
            elif self._config is not None:
                # Use provided config to create driver
                driver = DriverFactory.create(self._config.driver, self._config)
            else:
                # Use global config or load from environment
                config = Config.get()
                driver = DriverFactory.create(config.driver, config)

            # Connect driver
            await driver.connect()
            logger.info(f"Connected to queue driver: {driver.__class__.__name__}")

            # Create dispatcher
            self._dispatcher = Dispatcher(driver, config=self._config)
            self._initialized = True
            logger.info("FastAPI integration initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize FastAPI integration: {e}", exc_info=True)
            raise

    async def _shutdown(self) -> None:
        """Cleanup driver and dispatcher on FastAPI shutdown."""
        if not self._initialized or self._dispatcher is None:
            return

        try:
            # Disconnect driver
            await self._dispatcher.driver.disconnect()
            logger.info("Disconnected from queue driver")
        except Exception as e:
            logger.error(f"Error during FastAPI integration shutdown: {e}", exc_info=True)
        finally:
            self._dispatcher = None
            self._initialized = False

    def get_dispatcher(self) -> Dispatcher:
        """Return the integration's dispatcher inside the app lifespan.

        Use this dependency to dispatch through the managed connection.
        Calling a task's own dispatch() uses the default dispatcher cache.
        """
        if not self._initialized or self._dispatcher is None:
            raise RuntimeError(
                "AsyncTasQIntegration not initialized. "
                "Ensure FastAPI app has started (lifespan context entered)."
            )
        return self._dispatcher

    def get_driver(self) -> BaseDriver:
        """Return the integration's driver inside the app lifespan."""
        if not self._initialized or self._dispatcher is None:
            raise RuntimeError(
                "AsyncTasQIntegration not initialized. "
                "Ensure FastAPI app has started (lifespan context entered)."
            )
        return self._dispatcher.driver
