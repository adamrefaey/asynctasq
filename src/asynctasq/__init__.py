"""AsyncTasQ - Modern async-first task queue for Python."""

import asyncio
import importlib.metadata
import logging
from typing import Any
from weakref import WeakSet

try:
    __version__ = importlib.metadata.version("asynctasq")
except importlib.metadata.PackageNotFoundError:
    try:
        __version__ = importlib.metadata.version("asynctasq-test")
    except importlib.metadata.PackageNotFoundError:
        __version__ = "0.0.0"

# Configuration
from asynctasq.config import (
    Config,
    EventsConfig,
    MySQLConfig,
    PostgresConfig,
    ProcessPoolConfig,
    RabbitMQConfig,
    RedisConfig,
    RepositoryConfig,
    SQSConfig,
    TaskDefaultsConfig,
)

# Core
from asynctasq.core.dispatcher import Dispatcher, cleanup
from asynctasq.core.driver_factory import DriverFactory
from asynctasq.core.worker import Worker

# Integrations
from asynctasq.integrations.fastapi import AsyncTasQIntegration

# Monitoring
from asynctasq.monitoring import (
    EventEmitter,
    EventRegistry,
    EventType,
    LoggingEventEmitter,
    MonitoringService,
    RedisEventEmitter,
    TaskEvent,
    WorkerEvent,
)

# Serializers - only user-facing classes for custom type hooks
from asynctasq.serializers import (
    AsyncTypeHook,
    BaseSerializer,
    DateHook,
    DatetimeHook,
    DecimalHook,
    DjangoOrmHook,
    HookRegistry,
    MsgspecSerializer,
    SerializationPipeline,
    SetHook,
    SqlalchemyOrmHook,
    TortoiseOrmHook,
    TypeHook,
    UUIDHook,
    create_default_registry,
    create_worker_session_factory,
    register_orm_hooks,
)

# Tasks
from asynctasq.tasks import (
    AsyncProcessTask,
    AsyncTask,
    BaseTask,
    FunctionTask,
    ProcessPoolManager,
    SyncProcessTask,
    SyncTask,
    TaskConfig,
    TaskExecutor,
    TaskFunction,
    TaskRepository,
    TaskSerializer,
    task,
)

# Utils
from asynctasq.utils.console import Console, Panel, Syntax, Table, console, print
from asynctasq.utils.loop import run

logger = logging.getLogger(__name__)

_cleanup_registered_loops: WeakSet[asyncio.AbstractEventLoop] = WeakSet()


def _register_cleanup_hooks(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Register cleanup once for the current running event loop."""
    try:
        if loop is None:
            loop = asyncio.get_running_loop()
        if loop in _cleanup_registered_loops:
            return

        from asynctasq.utils.cleanup_hooks import register

        register(cleanup, loop=loop)
        _cleanup_registered_loops.add(loop)
    except RuntimeError:
        # The first async dispatch will register cleanup in its loop.
        return
    except Exception:
        logger.debug("Could not register cleanup hooks", exc_info=True)


async def ensure_cleanup_registered() -> None:
    """Attach cleanup when the application first dispatches from an event loop."""
    _register_cleanup_hooks()


def init(
    config_overrides: dict[str, Any] | None = None,
    event_emitters: list[EventEmitter] | None = None,
    tortoise_config: dict | None = None,
) -> None:
    """Initialize AsyncTasQ with configuration and event emitters.

    This function must be called before using any AsyncTasQ functionality.
    It is recommended to call it as early as possible in your main script.

    Configuration can be provided in three ways (in order of precedence):
    1. Constructor arguments via config_overrides (highest priority)
    2. Environment variables with ASYNCTASQ_ prefix
    3. .env file in the current directory

    This function automatically registers cleanup hooks that work with any
    event loop (asyncio, uvloop, or custom):
    - If called from within a running event loop, cleanup is attached to
      that loop's close() method
    - If called outside an event loop, the first dispatch registers cleanup in its loop

    Args:
        config_overrides: Optional dictionary of configuration overrides.
            Keys can include: driver, redis, sqs, postgres, mysql, rabbitmq,
            events, task_defaults, process_pool, repository.
            Values passed here override environment variables.

            Examples:
                # Simple driver selection
                init({'driver': 'redis'})

                # Override specific settings
                init({
                    'driver': 'redis',
                    'redis': {'url': 'redis://localhost:6379', 'db': 1}
                })

                # Or use full config objects
                init({
                    'driver': 'postgres',
                    'postgres': PostgresConfig(dsn='postgresql://localhost/db')
                })

        event_emitters: Optional list of additional event emitters to register
            for monitoring and logging task/worker events

        tortoise_config: Optional Tortoise ORM configuration dictionary.
            When provided, Tortoise will be automatically initialized when
            lazy ORM proxies are resolved in the worker. This allows tasks
            to use ORM models without manual initialization.

            Example:
                tortoise_config={
                    "db_url": "postgres://user:pass@localhost/db",
                    "modules": {"models": ["myapp.models"]}
                }

    Environment Variables:
        Configuration can be set via environment variables with ASYNCTASQ_ prefix.
        See Config class documentation for full list of available variables.

        Example .env file:
            ASYNCTASQ_DRIVER=redis
            ASYNCTASQ_REDIS_URL=redis://localhost:6379
            ASYNCTASQ_REDIS_DB=1
            ASYNCTASQ_TASK_DEFAULTS_QUEUE=my_queue
            ASYNCTASQ_TASK_DEFAULTS_MAX_ATTEMPTS=5

    Note:
        AsyncTasQ now works seamlessly with any event loop:
        - Use `asyncio.run()` or `asynctasq.utils.loop.run()` for scripts
        - Use `await` directly in FastAPI, Jupyter, or other async contexts
        - Cleanup happens automatically when the event loop closes

    Example:
        >>> from asynctasq import init
        >>> import asyncio
        >>>
        >>> # Initialize with Redis driver
        >>> init({'driver': 'redis'})
        >>>
        >>> # Or with environment variables in .env:
        >>> # ASYNCTASQ_DRIVER=redis
        >>> # ASYNCTASQ_REDIS_URL=redis://localhost:6379
        >>> init()  # Loads from .env
        >>>
        >>> # Works with any event loop
        >>> async def main():
        ...     # Your async code here
        ...     pass
        >>>
        >>> # Option 1: Use standard asyncio
        >>> asyncio.run(main())
        >>>
        >>> # Option 2: Use AsyncTasQ's runner (with uvloop support)
        >>> from asynctasq import run
        >>> run(main())
        >>>
        >>> # Option 3: In FastAPI/running loop - just await directly
        >>> # Cleanup happens automatically when the loop closes
    """
    # Apply configuration overrides
    if config_overrides:
        Config.set(**config_overrides)
    else:
        # Ensure config is initialized even without overrides
        Config.get()

    # Store Tortoise config if provided (separate from config_overrides)
    if tortoise_config is not None:
        config = Config.get()
        config.tortoise_orm = tortoise_config
        logger.debug("Registered Tortoise ORM configuration for automatic initialization")

    # Initialize default event emitters based on config
    EventRegistry.init()

    # Add any additional event emitters
    if event_emitters:
        for emitter in event_emitters:
            EventRegistry.add(emitter)

    # Register cleanup hooks for the current event loop context
    _register_cleanup_hooks()


__all__ = [
    # Version
    "__version__",
    # Configuration
    "Config",
    "RedisConfig",
    "SQSConfig",
    "PostgresConfig",
    "MySQLConfig",
    "RabbitMQConfig",
    "EventsConfig",
    "TaskDefaultsConfig",
    "ProcessPoolConfig",
    "RepositoryConfig",
    # Core
    "Dispatcher",
    "DriverFactory",
    "Worker",
    "cleanup",
    "init",
    # Task Types
    "AsyncTask",
    "SyncTask",
    "AsyncProcessTask",
    "SyncProcessTask",
    "FunctionTask",
    "BaseTask",
    "task",
    "TaskFunction",
    # Task Configuration and Services
    "TaskConfig",
    "TaskExecutor",
    "TaskSerializer",
    "TaskRepository",
    "ProcessPoolManager",
    # Monitoring
    "EventEmitter",
    "LoggingEventEmitter",
    "RedisEventEmitter",
    "EventRegistry",
    "EventType",
    "TaskEvent",
    "WorkerEvent",
    "MonitoringService",
    # Serialization
    "BaseSerializer",
    "MsgspecSerializer",
    "TypeHook",
    "AsyncTypeHook",
    "HookRegistry",
    "SerializationPipeline",
    "create_default_registry",
    "create_worker_session_factory",
    "register_orm_hooks",
    # Built-in Type Hooks
    "DatetimeHook",
    "DateHook",
    "DecimalHook",
    "UUIDHook",
    "SetHook",
    # ORM Hooks
    "SqlalchemyOrmHook",
    "DjangoOrmHook",
    "TortoiseOrmHook",
    # Integrations
    "AsyncTasQIntegration",
    # Utilities
    "console",
    "print",
    "Console",
    "Table",
    "Panel",
    "Syntax",
    "run",
]
