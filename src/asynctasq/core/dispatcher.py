import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime
import logging
from typing import TYPE_CHECKING
import uuid

from asynctasq.config import Config
from asynctasq.drivers._jobs import JobSubmission, durable_job_store
from asynctasq.drivers.base_driver import BaseDriver
from asynctasq.monitoring import EventRegistry, EventType, TaskEvent, _load_telemetry
from asynctasq.serializers import BaseSerializer
from asynctasq.serializers.msgspec_serializer import MsgspecSerializer
from asynctasq.tasks.services.serializer import TaskSerializer

from .driver_factory import DriverFactory

if TYPE_CHECKING:
    from asynctasq.drivers._jobs import JobStore
    from asynctasq.tasks import BaseTask

logger = logging.getLogger(__name__)


class Dispatcher:
    """Dispatches tasks to queues using queue drivers.

    The Dispatcher manages task serialization and enqueueing across different
    queue drivers (Redis, SQS, Postgres, MySQL). It supports per-task driver overrides.

    Attributes:
        driver: Default queue driver for tasks without driver override
        serializer: Task serializer (default: config-based, msgspec by default)
        event_emitter: Optional event emitter for monitoring integration
    """

    def __init__(
        self,
        driver: BaseDriver,
        serializer: BaseSerializer | None = None,
        event_emitter: None = None,
        *,
        config: Config | None = None,
    ) -> None:
        self.driver = driver
        self.serializer = serializer or MsgspecSerializer()
        # Dispatcher no longer stores an emitter instance; global emitters are used
        self.event_emitter = None
        self._driver_cache: dict[str, BaseDriver] = {}  # Cache for driver overrides
        self._config = config
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._owns_driver = False
        settings = config or Config.get()
        self._task_serializer = TaskSerializer(self.serializer, config=settings)
        self._telemetry = _load_telemetry(settings.telemetry_enabled)

    def _attach(self, loop: asyncio.AbstractEventLoop, key: str | int | None) -> None:
        from asynctasq import _register_cleanup_hooks

        _register_cleanup_hooks(loop)
        if key is not None:
            self._owner_loop = loop
            _dispatchers[(loop, key)] = self

    def _get_driver(self, task: "BaseTask") -> BaseDriver:
        """Get the appropriate driver for this task.

        Resolution order:
        1. Task's config["driver"] (BaseDriver instance or string)
        2. Global default driver
        """
        driver = task.config.get("driver")

        if driver is None:
            return self.driver

        # If driver is already a BaseDriver instance
        if isinstance(driver, BaseDriver):
            logger.debug(f"Using task-specific driver instance for {task.__class__.__name__}")
            return driver

        # If driver is a string, create driver from config
        if isinstance(driver, str):
            cache_key = driver
            if cache_key not in self._driver_cache:
                logger.debug(f"Creating driver override '{driver}' for {task.__class__.__name__}")
                config = self._config or Config.get()
                self._driver_cache[cache_key] = DriverFactory.create(driver, config)
            return self._driver_cache[cache_key]

        return self.driver

    async def dispatch(
        self,
        task: "BaseTask",
        queue: str | None = None,
        delay: int | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        """Dispatch a task to the queue.

        Args:
            task: BaseTask instance to dispatch
            queue: Queue name (overrides task.config.get("queue") if set)
            delay: Delay in seconds (overrides task._delay_seconds if set)
            idempotency_key: Optional submission key for durable jobs

        Returns:
            Task ID (UUID string)
        """
        return await self._dispatch(task, queue, delay, idempotency_key=idempotency_key)

    async def _dispatch(
        self,
        task: "BaseTask",
        queue: str | None,
        delay: int | None,
        *,
        idempotency_key: str | None,
        driver: BaseDriver | None = None,
    ) -> str:
        loop = asyncio.get_running_loop()
        if self._owner_loop is not None and self._owner_loop is not loop:
            raise RuntimeError("This dispatcher is in use on another event loop")

        # Generate task ID
        submission_id = uuid.uuid4()
        task_id = str(submission_id)
        task._task_id = task_id
        task._dispatched_at = datetime.now(UTC)

        # Determine queue and delay
        target_queue = queue or task.config.get("queue") or "default"
        if delay is not None:
            delay_seconds = delay
        else:
            delay_seconds = getattr(task, "_delay_seconds", None) or 0

        # Get driver and serialize task
        if driver is None:
            driver = self._get_driver(task)
        if self._owner_loop is None:
            self._attach(loop, id(self) if self._owns_driver or self._driver_cache else None)
        driver_type = driver.__class__.__name__
        with (
            self._telemetry.send(driver) if self._telemetry is not None else nullcontext()
        ) as traceparent:
            store = durable_job_store(driver)
            if store is not None:
                stored_id, inserted = await self._submit_durable(
                    store,
                    submission_id,
                    task,
                    target_queue,
                    delay_seconds,
                    idempotency_key,
                    traceparent=traceparent,
                )
                if not inserted:
                    if task._task_id == task_id:
                        task._task_id = str(stored_id)
                    return str(stored_id)
            else:
                if idempotency_key is not None:
                    raise ValueError(
                        "Submission keys require a durable table or Redis durable namespace"
                    )
                config = self._config or Config.get()
                await driver.enqueue(
                    target_queue,
                    self._task_serializer.serialize(
                        task, queue_name=target_queue, traceparent=traceparent
                    ),
                    delay_seconds,
                    task._current_attempt,
                    task.config.get("visibility_timeout", 3600),
                    task.config.get("max_attempts", config.task_defaults.max_attempts),
                )

        if not EventRegistry._disabled:
            EventRegistry.emit_nowait(
                TaskEvent(
                    event_type=EventType.TASK_ENQUEUED,
                    task_id=task_id,
                    task_name=task.__class__.__name__,
                    queue=target_queue,
                    worker_id="dispatcher",
                )
            )
        logger.debug(
            "Enqueued task %s (%s) to %r via %s with delay=%ss",
            task_id,
            task.__class__.__name__,
            target_queue,
            driver_type,
            delay_seconds,
        )

        return task_id

    async def _submit_durable(
        self,
        store: "JobStore",
        task_id: uuid.UUID,
        task: "BaseTask",
        queue: str,
        delay: int,
        idempotency_key: str | None,
        *,
        traceparent: str | None = None,
    ) -> tuple[uuid.UUID, bool]:
        if idempotency_key is not None and (
            not idempotency_key.isprintable() or len(idempotency_key.encode()) > 256
        ):
            raise ValueError("The submission key must be printable and at most 256 UTF-8 bytes")

        defaults = (self._config or Config.get()).task_defaults
        max_attempts = task.config.get("max_attempts", defaults.max_attempts)
        retry_delay = task.config.get("retry_delay", defaults.retry_delay)
        visibility_timeout = task.config.get("visibility_timeout", 3600)
        if max_attempts < 0 or retry_delay < 0 or visibility_timeout < 1:
            raise ValueError("Durable jobs require a positive lease and nonnegative retry settings")

        max_attempts = max(1, max_attempts)
        delay = max(0, delay)
        strategy = "fixed" if defaults.retry_strategy == "fixed" else "exponential"
        payload, task_name, fingerprint = self._task_serializer._durable_message(
            task,
            queue,
            {
                "max_attempts": max_attempts,
                "retry_delay": retry_delay,
                "visibility_timeout": visibility_timeout,
                "delay": delay,
                "retry_strategy": strategy,
            },
            keyed=idempotency_key is not None,
            traceparent=traceparent,
        )
        return await store.submit(
            JobSubmission(
                task_id=task_id,
                queue=queue,
                task_name=task_name,
                payload=payload,
                delay=delay,
                visibility_timeout=visibility_timeout,
                max_attempts=max_attempts,
                retry_delay=retry_delay,
                retry_strategy=strategy,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
        )


# An outside-loop lookup caches the dispatcher until it is first used.
_dispatchers: dict[tuple[asyncio.AbstractEventLoop | None, str | int], Dispatcher] = {}


def get_dispatcher(driver: str | BaseDriver | None = None) -> Dispatcher:
    """Get the dispatcher for a driver and the current event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if driver is None:
        key = "default"
    elif isinstance(driver, str):
        key = driver
    else:
        key = id(driver)
    cache_key = (loop, key)
    if dispatcher := _dispatchers.get(cache_key):
        return dispatcher

    config = Config.get()
    if driver is None or isinstance(driver, str):
        driver_instance = DriverFactory.create(config.driver if driver is None else driver, config)
    else:
        if loop is not None and any(
            owner is not None and owner is not loop and dispatcher.driver is driver
            for (owner, _), dispatcher in _dispatchers.copy().items()
        ):
            raise RuntimeError("This driver is in use on another event loop")
        driver_instance = driver

    if not _dispatchers and EventRegistry._config is not config:
        EventRegistry.init()

    dispatcher = Dispatcher(driver_instance)
    dispatcher._owns_driver = True
    if loop is None:
        _dispatchers[cache_key] = dispatcher
    else:
        dispatcher._attach(loop, key)

    logger.debug("Created dispatcher for driver %s", key)
    return dispatcher


def _dispatcher_owns_driver(driver: BaseDriver) -> bool:
    loop = asyncio.get_running_loop()
    return any(
        dispatcher._owner_loop is loop
        and (
            (dispatcher._owns_driver and dispatcher.driver is driver)
            or any(override is driver for override in dispatcher._driver_cache.values())
        )
        for dispatcher in _dispatchers.copy().values()
    )


async def cleanup() -> None:
    """Release the current event loop's dispatchers and flush its events."""
    from .worker import Worker

    loop = asyncio.get_running_loop()
    dispatchers: dict[int, Dispatcher] = {}
    drivers: dict[int, BaseDriver] = {}
    for key, dispatcher in _dispatchers.copy().items():
        if dispatcher._owner_loop is not loop:
            continue
        del _dispatchers[key]
        dispatchers[id(dispatcher)] = dispatcher
        if dispatcher._owns_driver:
            drivers[id(dispatcher.driver)] = dispatcher.driver
        drivers.update((id(override), override) for override in dispatcher._driver_cache.values())

    to_close = [driver for driver in drivers.values() if not Worker._uses_driver(driver)]

    async def disconnect(driver: BaseDriver) -> None:
        try:
            async with asyncio.timeout(5):
                await driver.disconnect()
        except Exception:
            logger.exception("Error disconnecting %s", type(driver).__name__)

    try:
        await EventRegistry.close_all()
    finally:
        try:
            await asyncio.gather(*(disconnect(driver) for driver in to_close))
        finally:
            for dispatcher in dispatchers.values():
                dispatcher._driver_cache.clear()
                dispatcher._owner_loop = None
