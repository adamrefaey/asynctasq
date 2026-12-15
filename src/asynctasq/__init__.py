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
from asynctasq.core.postgres_results import (
    JobEvent,
    JobEventCursorExpiredError,
    JobEventKind,
    JobEventPage,
    PostgresResultClient,
    RedisResultClient,
    TaskCancelledError,
    TaskFailedError,
    TaskHandle,
    TaskInspection,
    TaskNotFoundError,
    TaskResultDecodeError,
    TaskResultTimeoutError,
    TaskStatus,
)
from asynctasq.core.worker import Worker
from asynctasq.drivers._jobs import TaskCancellation, TaskSubmissionConflictError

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
from asynctasq.tasks.context import TaskContext, get_task_context, report_progress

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
    """Initialize global settings and event emitters at application startup.

    Explicit overrides take precedence over environment variables, the local
    .env file, and defaults. Use the settings class for a partial override,
    for example init({"redis": RedisConfig(db=2)}).

    AsyncTasQ attaches cleanup to the running loop when possible. In an
    application that owns its loop, await cleanup() during shutdown.

    Args:
        config_overrides: Constructor arguments for the replacement global Config.
        event_emitters: Extra emitters used when event emission is enabled.
        tortoise_config: Settings for a worker-managed Tortoise ORM context.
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
    # Durable PostgreSQL results
    "PostgresResultClient",
    "RedisResultClient",
    "TaskHandle",
    "TaskInspection",
    "TaskStatus",
    "TaskNotFoundError",
    "TaskFailedError",
    "TaskCancellation",
    "TaskCancelledError",
    "TaskResultTimeoutError",
    "TaskResultDecodeError",
    "TaskSubmissionConflictError",
    "JobEvent",
    "JobEventKind",
    "JobEventPage",
    "JobEventCursorExpiredError",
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
    "TaskContext",
    "get_task_context",
    "report_progress",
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
