import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib import import_module
import logging
import signal
import socket
import traceback
from typing import Any
import uuid

from rich.panel import Panel
from rich.table import Table

from asynctasq.config import Config
from asynctasq.drivers.base_driver import BaseDriver
from asynctasq.drivers.retry_utils import calculate_retry_delay
from asynctasq.monitoring import EventRegistry, EventType, TaskEvent, WorkerEvent
from asynctasq.serializers import BaseSerializer
from asynctasq.serializers.base_serializer import InvalidTaskPayload
from asynctasq.serializers.msgspec_serializer import MsgspecSerializer
from asynctasq.tasks import BaseTask
from asynctasq.tasks.services.executor import TaskExecutor
from asynctasq.tasks.services.serializer import TaskSerializer

logger = logging.getLogger(__name__)


class Worker:
    """Asynchronous worker for consuming and executing tasks from queue backends.

    Continuously polls configured queues for tasks and executes them concurrently with
    respect to configured limits. Provides graceful shutdown, retry logic with exponential/
    fixed backoff, and event emission for observability.
    """

    queue_driver: BaseDriver
    queues: list[str]
    concurrency: int
    max_tasks: int | None
    serializer: BaseSerializer
    event_emitter: None
    worker_id: str
    heartbeat_interval: float
    process_pool_size: int | None
    process_pool_max_tasks_per_child: int | None

    def __init__(
        self,
        queue_driver: BaseDriver,
        queues: Sequence[str] | None = None,
        concurrency: int = 10,
        max_tasks: int | None = None,  # None = run indefinitely (production default)
        serializer: BaseSerializer | None = None,
        event_emitter: None = None,
        worker_id: str | None = None,
        heartbeat_interval: float = 60.0,
        process_pool_size: int | None = None,
        process_pool_max_tasks_per_child: int | None = None,
        *,
        config: Config | None = None,
    ) -> None:
        self.queue_driver = queue_driver
        self.queues = list(queues) if queues else ["default"]
        self.concurrency = concurrency
        self.max_tasks = max_tasks  # None = continuous operation, N = stop after N tasks
        # Use serializer from config if not provided
        self.serializer = serializer or MsgspecSerializer()
        # Worker uses global event emitters via EventRegistry.emit()
        self.event_emitter = None
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.hostname = socket.gethostname()
        self.heartbeat_interval = heartbeat_interval
        self.process_pool_size = process_pool_size
        self.process_pool_max_tasks_per_child = process_pool_max_tasks_per_child

        self._running = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._tasks_processed = 0
        self._start_time: datetime | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._config = config if config is not None else Config.get()
        self._task_serializer = TaskSerializer(self.serializer, config=self._config)
        self._task_executor = TaskExecutor()

    def _display_startup_banner(self) -> None:
        """Display a beautiful startup banner with worker configuration."""
        from rich.console import Console

        console = Console()

        # Create configuration table
        config_table = Table.grid(padding=(0, 2))
        config_table.add_column(style="cyan", justify="right")
        config_table.add_column(style="bold white")

        config_table.add_row("Worker ID", f"[bold blue]{self.worker_id}[/bold blue]")
        config_table.add_row("Hostname", f"[dim]{self.hostname}[/dim]")
        config_table.add_row("Queues", f"[magenta]{', '.join(self.queues)}[/magenta]")
        config_table.add_row("Concurrency", f"[green]{self.concurrency}[/green]")
        config_table.add_row("Driver", f"[yellow]{type(self.queue_driver).__name__}[/yellow]")

        if self.max_tasks:
            config_table.add_row("Max Tasks", f"[orange1]{self.max_tasks}[/orange1]")

        if self.process_pool_size:
            config_table.add_row("Process Pool", f"[cyan]{self.process_pool_size} workers[/cyan]")

        # Create a nice panel
        panel = Panel(
            config_table,
            title="[bold green]⚡ AsyncTasq Worker Starting[/bold green]",
            border_style="green",
            padding=(1, 2),
        )

        console.print()
        console.print(panel)
        console.print()

    async def start(self) -> None:
        """Initialize worker and begin processing tasks until shutdown.

        Sets up uvloop, connects to queue driver, initializes process pool if configured,
        registers signal handlers, and enters the main polling loop. Blocks until shutdown
        signal (SIGTERM/SIGINT) or max_tasks limit reached. Cleanup is always performed
        to ensure graceful shutdown.

        Raises
        ------
        Exception
            Any unhandled exception from the worker loop is propagated after cleanup
        """
        for module in self._config.task_modules:
            import_module(module)

        # Use uvloop as the event loop policy if available (optional)
        try:
            import uvloop

            asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
            logger.info("Using uvloop event loop policy")
        except ImportError:
            logger.info("uvloop not available, using default event loop policy")

        # Display startup banner
        self._display_startup_banner()

        self._running = True
        self._start_time = datetime.now(UTC)

        # Ensure driver is connected
        await self.queue_driver.connect()

        # Start background delayed task processor for RedisDriver
        # This moves ready delayed tasks to main queue periodically instead of on every dequeue
        if hasattr(self.queue_driver, "start_delayed_processor"):
            for queue in self.queues:
                self.queue_driver.start_delayed_processor(queue)

        # Initialize ProcessPoolManager if configured
        if self.process_pool_size is not None or self.process_pool_max_tasks_per_child is not None:
            from asynctasq.tasks.infrastructure.process_pool_manager import (
                ProcessPoolManager,
                set_default_manager,
            )

            logger.info(
                "Initializing ProcessPoolManager: size=%s, max_tasks_per_child=%s",
                self.process_pool_size,
                self.process_pool_max_tasks_per_child,
            )
            manager = ProcessPoolManager(
                sync_max_workers=self.process_pool_size,
                async_max_workers=self.process_pool_size,
                sync_max_tasks_per_child=self.process_pool_max_tasks_per_child,
                async_max_tasks_per_child=self.process_pool_max_tasks_per_child,
            )
            await manager.initialize()
            set_default_manager(manager)

        # Setup signal handlers
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._handle_shutdown)

        # Emit worker_online event via global emitters
        await EventRegistry.emit(
            WorkerEvent(
                event_type=EventType.WORKER_ONLINE,
                worker_id=self.worker_id,
                hostname=self.hostname,
                queues=tuple(self.queues),
                freq=self.heartbeat_interval,
            )
        )

        # Start heartbeat loop
        # Start heartbeat loop (will call EventRegistry.emit internally)
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name=f"{self.worker_id}-heartbeat"
        )

        try:
            await self._run()
        finally:
            await self._cleanup()

    async def _heartbeat_loop(self) -> None:
        """Emit periodic heartbeat events for worker health monitoring.

        Sends WORKER_HEARTBEAT events at configured intervals containing worker statistics
        (active tasks, processed count, uptime). Runs as background task until shutdown.
        """
        while self._running:
            try:
                await asyncio.sleep(self.heartbeat_interval)

                if not self._running:
                    break

                uptime = (
                    int((datetime.now(UTC) - self._start_time).total_seconds())
                    if self._start_time
                    else 0
                )

                await EventRegistry.emit(
                    WorkerEvent(
                        event_type=EventType.WORKER_HEARTBEAT,
                        worker_id=self.worker_id,
                        hostname=self.hostname,
                        freq=self.heartbeat_interval,
                        active=len(self._tasks),
                        processed=self._tasks_processed,
                        queues=tuple(self.queues),
                        uptime_seconds=uptime,
                    )
                )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Failed to send heartbeat: %s", e)

    async def _run(self) -> None:
        """Main worker polling loop - continuously fetches and processes tasks.

        Checks max_tasks limit, waits for concurrency slot if needed, fetches task from
        queues in round-robin order, spawns background task for processing. Sleeps 0.1s
        when no tasks available to prevent CPU spinning. Exits on shutdown signal or when
        max_tasks limit reached.
        """
        while self._running:
            # Check if we've reached max tasks (used for testing/batch processing)
            if self.max_tasks and self._tasks_processed >= self.max_tasks:
                logger.info(f"Reached max tasks limit: {self.max_tasks}")
                break

            # Check if we can accept more tasks
            if len(self._tasks) >= self.concurrency:
                # Wait for a task to complete
                done, _ = await asyncio.wait(self._tasks, return_when=asyncio.FIRST_COMPLETED)
                self._tasks.difference_update(done)
                continue

            # Try to get a task from queues (in priority order)
            fetch_result = await self._fetch_task()
            if fetch_result is None:
                # No tasks available, sleep briefly then check again
                # This prevents CPU spinning while still being responsive
                # Note: asyncio.sleep(0) would yield to event loop without delay
                await asyncio.sleep(0.1)
                continue  # Loop continues - worker keeps checking for new tasks

            task_data, queue_name = fetch_result

            # Create asyncio task to process task
            task = asyncio.create_task(self._process_task(task_data, queue_name))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _fetch_task(self) -> tuple[bytes, str] | None:
        """Fetch next available task from configured queues using round-robin polling.

        Iterates through queues in order until a task is found. Returns None if all queues
        are empty.

        Returns
        -------
        tuple[bytes, str] | None
            Tuple of (serialized_task_data, queue_name) or None if no tasks available
        """
        for queue_name in self.queues:
            task_data = await self.queue_driver.dequeue(queue_name)
            if task_data is not None:
                return (task_data, queue_name)
        return None

    async def _process_task(self, task_data: bytes, queue_name: str) -> None:
        """Deserialize, execute, and settle one queue delivery."""
        start_time = datetime.now(UTC)
        try:
            task = await self._deserialize_task(task_data, queue_name)
            if task._task_id is None:
                raise InvalidTaskPayload("Task ID is required")
        except InvalidTaskPayload as error:
            logger.warning("Rejected task message on queue %r: %s", queue_name, error)
            await self._mark_failed(queue_name, task_data)
            self._tasks_processed += 1
            return
        except Exception as error:
            logger.error("Failed to deserialize task from queue %r: %s", queue_name, error)
            logger.exception(error)
            await self._nack(queue_name, task_data)
            return

        task.mark_attempt_started()
        if not EventRegistry._disabled:
            logger.info("Processing task %s: %s", task._task_id, type(task).__name__)
        EventRegistry.emit_nowait(
            TaskEvent(
                event_type=EventType.TASK_STARTED,
                task_id=task._task_id,
                task_name=type(task).__name__,
                queue=queue_name,
                worker_id=self.worker_id,
                attempt=task.current_attempt,
            )
        )

        try:
            await self._task_executor.execute(task)
        except TimeoutError:
            logger.error("Task %s timed out", task._task_id)
            await self._handle_task_failure(
                task, TimeoutError("Task exceeded timeout"), queue_name, start_time, task_data
            )
            return
        except Exception as error:
            logger.exception("Task %s failed: %s", task._task_id, error)
            await self._handle_task_failure(task, error, queue_name, start_time, task_data)
            return

        EventRegistry.emit_nowait(
            TaskEvent(
                event_type=EventType.TASK_COMPLETED,
                task_id=task._task_id,
                task_name=type(task).__name__,
                queue=queue_name,
                worker_id=self.worker_id,
                duration_ms=int((datetime.now(UTC) - start_time).total_seconds() * 1000),
            )
        )
        if not EventRegistry._disabled:
            logger.info("Task %s completed successfully", task._task_id)
        await self._ack(queue_name, task_data, task._task_id)
        self._tasks_processed += 1

    async def _ack(self, queue_name: str, task_data: bytes, task_id: str) -> None:
        try:
            await asyncio.wait_for(self.queue_driver.ack(queue_name, task_data), timeout=5.0)
        except TimeoutError:
            logger.error("Ack timeout for task %s on queue %r", task_id, queue_name)
        except Exception as error:
            logger.error(
                "Failed to acknowledge task %s on queue %r: %s", task_id, queue_name, error
            )
            logger.exception(error)

    async def _nack(self, queue_name: str, task_data: bytes) -> None:
        try:
            await asyncio.wait_for(self.queue_driver.nack(queue_name, task_data), timeout=5.0)
        except Exception:
            logger.exception("Failed to return task delivery to queue %r", queue_name)

    async def _mark_failed(self, queue_name: str, task_data: bytes) -> None:
        mark_failed = getattr(self.queue_driver, "mark_failed", self.queue_driver.ack)
        try:
            await asyncio.wait_for(mark_failed(queue_name, task_data), timeout=5.0)
        except Exception:
            logger.exception("Failed to remove rejected task delivery from queue %r", queue_name)

    async def _handle_task_failure(
        self,
        task: BaseTask,
        exception: Exception,
        queue_name: str,
        start_time: datetime,
        task_data: bytes,
    ) -> None:
        """Enqueue a replacement before acknowledging the current delivery."""
        task_id = task._task_id or "unknown"
        duration_ms = int((datetime.now(UTC) - start_time).total_seconds() * 1000)

        if self._task_executor.should_retry(task, exception):
            try:
                serialized = self._task_serializer.serialize(task, queue_name=queue_name)
            except Exception:
                logger.exception("Failed to serialize retry for task %s", task_id)
            else:
                defaults = self._config.task_defaults
                strategy = "fixed" if defaults.retry_strategy == "fixed" else "exponential"
                delay = calculate_retry_delay(
                    strategy,
                    task.config.get("retry_delay", defaults.retry_delay),
                    task.current_attempt,
                )
                if isinstance(max_delay := self.queue_driver.max_delay_seconds, int):
                    delay = min(delay, max_delay)
                try:
                    await self.queue_driver.enqueue(
                        queue_name,
                        serialized,
                        delay_seconds=delay,
                        current_attempt=task.current_attempt,
                        visibility_timeout=task.config.get("visibility_timeout", 3600),
                        max_attempts=task.config.get("max_attempts", defaults.max_attempts),
                    )
                except Exception:
                    logger.exception("Failed to enqueue retry for task %s", task_id)
                    await self._nack(queue_name, task_data)
                    return

                logger.info("Re-enqueued task %s", task_id)
                EventRegistry.emit_nowait(
                    TaskEvent(
                        event_type=EventType.TASK_REENQUEUED,
                        task_id=task_id,
                        task_name=type(task).__name__,
                        queue=queue_name,
                        worker_id=self.worker_id,
                        attempt=task.current_attempt,
                        error=str(exception),
                        duration_ms=duration_ms,
                    )
                )
                await self._ack(queue_name, task_data, task_id)
                return

        logger.error("Task %s failed permanently after %s attempts", task_id, task.current_attempt)
        EventRegistry.emit_nowait(
            TaskEvent(
                event_type=EventType.TASK_FAILED,
                task_id=task_id,
                task_name=type(task).__name__,
                queue=queue_name,
                worker_id=self.worker_id,
                duration_ms=duration_ms,
                error=str(exception),
                traceback="".join(traceback.format_exception(exception)),
                attempt=task.current_attempt,
            )
        )
        await self._task_executor.handle_failed(task, exception)
        await self._mark_failed(queue_name, task_data)
        self._tasks_processed += 1

    async def _deserialize_task(self, task_data: bytes, queue_name: str | None = None) -> BaseTask:
        """Deserialize task from bytes into task instance.

        Delegates to TaskSerializer to unpack payload, resolve a loaded task class, reconstruct
        with original parameters, and restore metadata.

        Parameters
        ----------
        task_data : bytes
            Serialized task payload from queue

        Returns
        -------
        BaseTask
            Reconstructed task instance ready for execution

        Raises
        ------
        ImportError, AttributeError, ValueError, TypeError
            Deserialization failures (handled by _process_task)
        """
        return await self._task_serializer.deserialize(task_data, queue_name=queue_name)

    def get_health_status(self) -> dict[str, Any]:
        """Get worker health status including process pool info.

        Returns
        -------
        dict[str, Any]
            Health status with worker_id, hostname, uptime, tasks_processed, active_tasks,
            queues, and process_pool information
        """
        from asynctasq.tasks.infrastructure.process_pool_manager import get_default_manager

        uptime = (
            int((datetime.now(UTC) - self._start_time).total_seconds()) if self._start_time else 0
        )

        return {
            "worker_id": self.worker_id,
            "hostname": self.hostname,
            "uptime_seconds": uptime,
            "tasks_processed": self._tasks_processed,
            "active_tasks": len(self._tasks),
            "queues": self.queues,
            "process_pool": get_default_manager().get_stats(),
        }

    def _handle_shutdown(self) -> None:
        """Handle graceful shutdown signal (SIGTERM or SIGINT).

        Sets self._running to False to exit polling loop. In-flight tasks complete
        before cleanup.
        """
        logger.info("Shutdown signal received")
        self._running = False

    async def _cleanup(self) -> None:
        """Perform graceful cleanup and resource deallocation on worker shutdown.

        Cancels heartbeat task, waits for in-flight tasks, shuts down process pool,
        emits WORKER_OFFLINE event, closes event emitter, and disconnects driver.
        Blocks until complete. Called automatically in finally block of start().
        """
        logger.info("Waiting for running tasks to complete...")

        # Cancel heartbeat task
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        if self._tasks:
            await asyncio.wait(self._tasks)

        # Shutdown process pool if initialized (graceful - wait for in-flight tasks)
        from asynctasq.tasks.infrastructure.process_pool_manager import get_default_manager

        manager = get_default_manager()
        if manager.is_initialized():
            logger.info("Shutting down process pool...")
            await manager.shutdown(wait=True, cancel_futures=False)

        # Emit worker_offline event and close global emitters
        uptime = (
            int((datetime.now(UTC) - self._start_time).total_seconds()) if self._start_time else 0
        )
        await EventRegistry.emit(
            WorkerEvent(
                event_type=EventType.WORKER_OFFLINE,
                worker_id=self.worker_id,
                hostname=self.hostname,
                processed=self._tasks_processed,
                uptime_seconds=uptime,
            )
        )

        # Close any registered global emitters
        await EventRegistry.close_all()

        # Disconnect driver
        await self.queue_driver.disconnect()

        logger.info("Worker shutdown complete")
