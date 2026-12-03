"""Event emitter registry for managing multiple event emitters."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
from weakref import WeakKeyDictionary

from asynctasq.config import Config

from .emitters import EventEmitter, LoggingEventEmitter, RedisEventEmitter
from .types import TaskEvent, WorkerEvent

logger = logging.getLogger(__name__)
_MAX_PENDING_EVENTS = 1024
_EMIT_TIMEOUT = 5.0


@dataclass(slots=True)
class _EventBatch:
    events: deque[TaskEvent | WorkerEvent] = field(default_factory=deque)
    task: asyncio.Task[None] | None = None
    overflow_logged: bool = False
    discard_on_cancel: bool = False


class EventRegistry:
    """Static registry for `EventEmitter` instances."""

    _emitters: set[EventEmitter] = set()
    _config: Config | None = None
    _disabled: bool = False
    _batches: WeakKeyDictionary[asyncio.AbstractEventLoop, _EventBatch] = WeakKeyDictionary()

    @staticmethod
    def add(emitter: EventEmitter) -> None:
        """Register an EventEmitter in the registry (idempotent)."""
        EventRegistry._emitters.add(emitter)

    @staticmethod
    def get_all() -> set[EventEmitter]:
        """Return a shallow copy of registered emitters."""
        return set(EventRegistry._emitters)

    @staticmethod
    async def emit(event: TaskEvent | WorkerEvent) -> None:
        """Emit the event to all registered emitters.

        Exceptions from individual emitters are logged and do not prevent
        other emitters from receiving the event.
        """
        if EventRegistry._disabled:
            return

        for emitter in EventRegistry.get_all():
            try:
                async with asyncio.timeout(_EMIT_TIMEOUT):
                    await emitter.emit(event)
            except Exception as e:
                logger.warning("Global emit failed for %s: %s", type(emitter).__name__, e)

    @staticmethod
    def emit_nowait(event: TaskEvent | WorkerEvent) -> None:
        """Fire-and-forget event emission.

        Schedules event emission as a background task without blocking.
        Use this in hot paths where event emission latency matters.
        Exceptions are logged and do not propagate.
        """
        # Skip if disabled or no emitters registered
        if EventRegistry._disabled or not EventRegistry._emitters:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("No event loop for emit_nowait, event dropped: %s", event)
            return

        batch = EventRegistry._batches.get(loop)
        if batch is None:
            batch = _EventBatch()
            EventRegistry._batches[loop] = batch
        if len(batch.events) >= _MAX_PENDING_EVENTS:
            if not batch.overflow_logged:
                logger.warning("Monitoring buffer is full, dropping events")
                batch.overflow_logged = True
            return
        batch.events.append(event)
        if batch.task is None or batch.task.done():
            EventRegistry._drain_task(loop, batch)

    @staticmethod
    def _drain_task(loop: asyncio.AbstractEventLoop, batch: _EventBatch) -> asyncio.Task[None]:
        if batch.task is not None and not batch.task.done():
            return batch.task

        task = loop.create_task(EventRegistry._drain(batch))
        batch.task = task

        def finished(completed: asyncio.Task[None]) -> None:
            if batch.task is completed:
                batch.task = None
                # The loop runner may cancel the drain before invoking close hooks.
                if not batch.events and EventRegistry._batches.get(loop) is batch:
                    del EventRegistry._batches[loop]

        task.add_done_callback(finished)
        return task

    @staticmethod
    async def _drain(batch: _EventBatch) -> None:
        try:
            await EventRegistry._emit_pending(batch)
        except asyncio.CancelledError:
            # asyncio.run() cancels tasks before shutting down the DNS executor.
            if not batch.discard_on_cancel:
                try:
                    async with asyncio.timeout(_EMIT_TIMEOUT):
                        await EventRegistry._emit_pending(batch)
                except TimeoutError:
                    batch.events.clear()
            raise

    @staticmethod
    async def _emit_pending(batch: _EventBatch) -> None:
        while batch.events:
            for _ in range(min(len(batch.events), 64)):
                await EventRegistry.emit(batch.events[0])
                batch.events.popleft()
            if batch.events:
                await asyncio.sleep(0)

    @staticmethod
    async def flush() -> None:
        """Drain buffered monitoring events up to the shutdown deadline."""
        loop = asyncio.get_running_loop()
        batch = EventRegistry._batches.get(loop)
        if batch is None or not batch.events or batch.task is asyncio.current_task():
            return
        task = EventRegistry._drain_task(loop, batch)
        try:
            async with asyncio.timeout(_EMIT_TIMEOUT):
                await asyncio.shield(task)
        except TimeoutError:
            logger.warning("Timed out draining monitoring events")
            if EventRegistry._batches.get(loop) is batch:
                del EventRegistry._batches[loop]
            batch.discard_on_cancel = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    async def close_all() -> None:
        """Close all registered emitters, ignoring exceptions."""
        await EventRegistry.flush()
        for emitter in EventRegistry.get_all():
            try:
                async with asyncio.timeout(_EMIT_TIMEOUT):
                    await emitter.close()
            except Exception as e:
                logger.warning("Failed to close emitter %s: %s", type(emitter).__name__, e)

    @staticmethod
    def init() -> None:
        """Initialize the registry with emitters using config only."""
        EventRegistry._emitters.clear()
        config = Config.get()
        EventRegistry._config = config

        # Check if events are enabled (disabled by default for performance)
        EventRegistry._disabled = not config.events.enable_all
        if EventRegistry._disabled:
            return

        # Always include logging emitter as first emitter
        EventRegistry._emitters.add(LoggingEventEmitter())

        # Add Redis emitter only if enabled in config
        if config.events.enable_event_emitter_redis:
            EventRegistry._emitters.add(RedisEventEmitter())
