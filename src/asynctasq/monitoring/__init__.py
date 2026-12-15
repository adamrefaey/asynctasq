"""Event emission system for task queue monitoring.

This module provides a comprehensive event system for real-time monitoring
of task and worker lifecycle events. Events are published to Redis Pub/Sub
when the Redis emitter is enabled.

Task Events:
    - task_enqueued: Task added to queue, awaiting execution
    - task_started: Worker began executing the task
    - task_completed: Task finished successfully
    - task_failed: Task failed after exhausting retries
    - task_reenqueued: Task failed but will be retried
    - task_cancelled: Task was cancelled/revoked before completion

Worker Events:
    - worker_online: Worker started and ready to process tasks
    - worker_heartbeat: Periodic status update (default: every 60s)
    - worker_offline: Worker shutting down gracefully

Example:
    >>> emitters = EventRegistry.init()
    >>> for emitter in emitters:
    ...     await emitter.emit_task_event(TaskEvent(
    ...         event_type=EventType.TASK_STARTED,
    ...         task_id="abc123",
    ...         task_name="SendEmailTask",
    ...         queue="default",
    ...         worker_id="worker-1"
    ...     ))
"""

from typing import TYPE_CHECKING

from .emitters import EventEmitter, LoggingEventEmitter, RedisEventEmitter
from .monitoring import MonitoringService
from .registry import EventRegistry
from .types import EventType, TaskEvent, WorkerEvent

if TYPE_CHECKING:
    from ._opentelemetry import MessagingTelemetry


def _load_telemetry(enabled: bool) -> "MessagingTelemetry | None":
    if not enabled:
        return None
    try:
        from ._opentelemetry import MessagingTelemetry
    except ImportError as error:
        raise RuntimeError("Install asynctasq[telemetry] to enable OpenTelemetry") from error
    return MessagingTelemetry()


__all__ = [
    "EventEmitter",
    "EventRegistry",
    "EventType",
    "LoggingEventEmitter",
    "MonitoringService",
    "RedisEventEmitter",
    "TaskEvent",
    "WorkerEvent",
]
