import asyncio
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, contextmanager
from datetime import UTC, datetime
from importlib import import_module
import logging
from math import isfinite
import signal
import socket
from threading import current_thread, main_thread
import traceback
from typing import TYPE_CHECKING, Any, ClassVar
import uuid

from rich.panel import Panel
from rich.table import Table

from asynctasq.config import Config
from asynctasq.drivers._jobs import (
    MAX_RESULT_BYTES,
    JobClaim,
    JobFailure,
    RecoveredJob,
    durable_job_store,
)
from asynctasq.drivers._postgres_jobs import postgres_job_store
from asynctasq.drivers.base_driver import BaseDriver
from asynctasq.drivers.retry_utils import calculate_retry_delay
from asynctasq.monitoring import EventRegistry, EventType, TaskEvent, WorkerEvent, _load_telemetry
from asynctasq.serializers import BaseSerializer
from asynctasq.serializers.base_serializer import InvalidTaskPayload
from asynctasq.serializers.msgspec_serializer import MsgspecSerializer
from asynctasq.tasks import BaseTask
from asynctasq.tasks.context import TaskContext, _bind_attempt, _correlation_id
from asynctasq.tasks.services.executor import TaskExecutor
from asynctasq.tasks.services.serializer import TaskSerializer

from ._job_lease import ActiveJobLease

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from asynctasq.tasks.infrastructure.process_pool_manager import ProcessPoolManager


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

    _active_workers: ClassVar[set["Worker"]] = set()
    _signal_workers: ClassVar[set["Worker"]] = set()
    _previous_signals: ClassVar[dict[signal.Signals, Any]] = {}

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
        if concurrency < 1:
            raise ValueError("Worker concurrency must be positive")
        if max_tasks is not None and max_tasks < 0:
            raise ValueError("Worker max_tasks must be nonnegative")
        if not isfinite(heartbeat_interval) or heartbeat_interval <= 0:
            raise ValueError("Worker heartbeat_interval must be positive and finite")

        self.queue_driver = queue_driver
        self._durable_jobs = durable_job_store(queue_driver)
        self._postgres_jobs = postgres_job_store(queue_driver)
        self.queues = list(queues) if queues else ["default"]
        self.concurrency = concurrency
        self._poll_seconds = (
            getattr(type(queue_driver), "preferred_poll_seconds", 0) if len(self.queues) == 1 else 0
        )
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
        self._started = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._tasks_processed = 0
        self._start_time: datetime | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._worker_session: uuid.UUID | None = None
        self._process_manager: ProcessPoolManager | None = None
        self._config = config if config is not None else Config.get()
        self._task_serializer = TaskSerializer(self.serializer, config=self._config)
        self._task_executor = TaskExecutor(config=self._config)
        self._telemetry = _load_telemetry(self._config.telemetry_enabled)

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

    async def start(self, *, handle_signals: bool = True) -> None:
        """Run on the caller's event loop until shutdown or the task limit."""
        if self._started:
            raise RuntimeError("Worker is already running")
        for module in self._config.task_modules:
            import_module(module)

        self._display_startup_banner()
        loop = asyncio.get_running_loop()
        logger.info("Using %s event loop", type(loop).__name__)
        with self._shutdown_handlers(loop, handle_signals):
            self._started = self._running = True
            self._tasks_processed = 0
            self._start_time = datetime.now(UTC)
            try:
                async with AsyncExitStack() as resources:
                    if self._config.tortoise_orm is not None and self.max_tasks != 0:
                        from asynctasq.serializers.hooks.orm.tortoise import tortoise_worker_context

                        await resources.enter_async_context(
                            tortoise_worker_context(self._config.tortoise_orm)
                        )
                    self._active_workers.add(self)
                    resources.push_async_callback(self._cleanup)
                    await self.queue_driver.connect()
                    if self._durable_jobs is not None:
                        await self._durable_jobs.ready()
                        if self._postgres_jobs is not None:
                            self._worker_session = uuid.uuid4()
                    else:
                        start_delayed = getattr(self.queue_driver, "start_delayed_processor", None)
                        if start_delayed is not None:
                            for queue in self.queues:
                                start_delayed(queue)
                    if (
                        self.process_pool_size is not None
                        or self.process_pool_max_tasks_per_child is not None
                    ):
                        from asynctasq.tasks.infrastructure.process_pool_manager import (
                            ProcessPoolManager,
                            use_process_pool,
                        )

                        self._process_manager = manager = ProcessPoolManager(
                            sync_max_workers=self.process_pool_size,
                            async_max_workers=self.process_pool_size,
                            sync_max_tasks_per_child=self.process_pool_max_tasks_per_child,
                            async_max_tasks_per_child=self.process_pool_max_tasks_per_child,
                        )
                        resources.enter_context(use_process_pool(manager))
                        await manager.initialize()

                    EventRegistry.emit_nowait(
                        WorkerEvent(
                            event_type=EventType.WORKER_ONLINE,
                            worker_id=self.worker_id,
                            hostname=self.hostname,
                            queues=tuple(self.queues),
                            freq=self.heartbeat_interval,
                        )
                    )
                    self._heartbeat_task = asyncio.create_task(
                        self._persisted_heartbeat_loop()
                        if self._worker_session is not None
                        else self._heartbeat_loop(),
                        name=f"{self.worker_id}-heartbeat",
                    )
                    # Let a pending fetch return its receipt before releasing the driver.
                    polling = asyncio.create_task(self._run(), name=f"{self.worker_id}-poll")
                    try:
                        await asyncio.shield(polling)
                    except asyncio.CancelledError:
                        self._running = False
                        try:
                            await asyncio.wait({polling}, timeout=5.0)
                        finally:
                            if not polling.done():
                                polling.cancel()
                            await asyncio.gather(polling, return_exceptions=True)
                        raise
            finally:
                self._running = False
                self._active_workers.discard(self)
                self._started = False

    @contextmanager
    def _shutdown_handlers(self, loop: asyncio.AbstractEventLoop, enabled: bool) -> Iterator[None]:
        """Share process signals between workers on the main thread."""
        if not enabled or current_thread() is not main_thread():
            yield
            return

        workers = self._signal_workers
        previous = self._previous_signals
        workers.add(self)
        try:
            if len(workers) == 1:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    prior = signal.getsignal(sig)
                    try:
                        loop.add_signal_handler(sig, self._stop_signal_workers)
                    except NotImplementedError:
                        break
                    previous[sig] = prior
            yield
        finally:
            workers.discard(self)
            if not workers:
                for sig, prior in previous.items():
                    loop.remove_signal_handler(sig)
                    if prior is not None:
                        signal.signal(sig, prior)
                previous.clear()

    @staticmethod
    def _stop_signal_workers() -> None:
        for worker in Worker._signal_workers:
            worker._handle_shutdown()

    def _heartbeat_event(self) -> WorkerEvent:
        uptime = (
            int((datetime.now(UTC) - self._start_time).total_seconds()) if self._start_time else 0
        )
        return WorkerEvent(
            event_type=EventType.WORKER_HEARTBEAT,
            worker_id=self.worker_id,
            hostname=self.hostname,
            freq=self.heartbeat_interval,
            active=len(self._tasks),
            processed=self._tasks_processed,
            queues=tuple(self.queues),
            uptime_seconds=uptime,
        )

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

                await EventRegistry.emit(self._heartbeat_event())

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Failed to send heartbeat: %s", e)

    async def _persisted_heartbeat_loop(self) -> None:
        store = self._postgres_jobs
        session = self._worker_session
        assert store is not None and session is not None
        while True:
            try:
                await store.health.heartbeat(
                    session,
                    worker_id=self.worker_id,
                    queues=self.queues,
                    active=len(self._tasks),
                    concurrency=self.concurrency,
                    processed=self._tasks_processed,
                    draining=not self._running,
                    lifetime=self.heartbeat_interval * 3,
                )
            except Exception:
                logger.warning("Could not record heartbeat for worker %s", self.worker_id)
            else:
                if self._telemetry is not None:
                    try:
                        async with asyncio.timeout(min(self.heartbeat_interval, 1.0)):
                            age = await store.oldest_ready_age(self.queues)
                        self._telemetry.oldest_ready(self.queue_driver, age)
                    except Exception:
                        logger.debug(
                            "Could not sample oldest ready job for worker %s", self.worker_id
                        )
            EventRegistry.emit_nowait(self._heartbeat_event())
            await asyncio.sleep(self.heartbeat_interval)

    async def _run(self) -> None:
        """Reserve a slot before claiming a delivery in configured queue priority order."""
        retry_delay = 0.1
        while self._running:
            capacity = self.concurrency
            if self.max_tasks is not None:
                capacity = min(capacity, self.max_tasks - self._tasks_processed)
            if capacity <= 0:
                break
            if len(self._tasks) >= capacity:
                done, _ = await asyncio.wait(self._tasks, return_when=asyncio.FIRST_COMPLETED)
                self._tasks.difference_update(done)
                continue

            try:
                fetch_result = await self._fetch_task()
            except (ConnectionError, TimeoutError) as error:
                if not self._running:
                    break
                logger.warning("Queue fetch failed, retrying in %.1fs: %s", retry_delay, error)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 5.0)
                continue

            retry_delay = 0.1
            if fetch_result is None:
                if self._running:
                    await asyncio.sleep(0.1)
                continue
            task_data, queue_name = fetch_result
            if isinstance(task_data, RecoveredJob):
                if task_data.failure is None:
                    self._record_durable_cancel(
                        str(task_data.task_id), task_data.task_name, queue_name, task_data.attempts
                    )
                    continue
                self._tasks_processed += 1
                EventRegistry.emit_nowait(
                    TaskEvent(
                        event_type=EventType.TASK_FAILED,
                        task_id=str(task_data.task_id),
                        task_name=task_data.task_name,
                        queue=queue_name,
                        worker_id=self.worker_id,
                        attempt=task_data.attempts,
                        error=task_data.failure.summary,
                    )
                )
                continue
            if not self._running:
                await self._nack(queue_name, task_data)
                break

            task = asyncio.create_task(self._process_task(task_data, queue_name))
            self._tasks.add(task)
            task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Task handler exited unexpectedly", exc_info=error)

    async def _fetch_task(
        self,
    ) -> tuple[bytes | JobClaim | RecoveredJob, str] | None:
        """Fetch next available task from configured queues in priority order.

        Iterates through queues in order until a task is found. Returns None if all queues
        are empty.

        Returns
        -------
        tuple[bytes | JobClaim | RecoveredJob, str] | None
            A delivery or recovered failure, and its queue.
        """
        for queue_name in self.queues:
            if self._durable_jobs is not None:
                task_data = await self._durable_jobs.claim(queue_name)
            elif self._poll_seconds:
                task_data = await self.queue_driver.dequeue(
                    queue_name, poll_seconds=self._poll_seconds
                )
            else:
                task_data = await self.queue_driver.dequeue(queue_name)
            if task_data is not None:
                return (task_data, queue_name)
        return None

    async def _run_attempt(
        self,
        task: BaseTask,
        queue: str,
        claim: JobClaim | None = None,
        lease: ActiveJobLease | None = None,
    ) -> Any:
        assert task._task_id is not None
        context = TaskContext(
            task._task_id,
            queue,
            task.current_attempt,
            _correlation_id(task.config.get("correlation_id")),
        )
        store = self._postgres_jobs
        writer: Callable[[int], Awaitable[bool]] | None = None
        if store is not None and claim is not None and lease is not None:

            async def write_progress(percent: int) -> bool:
                return lease.live() and await store.report_progress(claim, percent)

            writer = write_progress

        with _bind_attempt(context, writer):
            telemetry = self._telemetry
            if telemetry is None:
                return await self._task_executor.execute(task)
            with telemetry.process(
                self.queue_driver,
                task._traceparent,
                claim.ready_wait if claim is not None else None,
            ):
                return await self._task_executor.execute(task)

    def _lease_live(self, lease: ActiveJobLease) -> bool:
        live = lease.live()
        if not live and self._telemetry is not None:
            self._telemetry.lease_lost(self.queue_driver)
        return live

    async def _process_task(self, task_data: bytes | JobClaim, queue_name: str) -> None:
        """Deserialize, execute, and settle one queue delivery."""
        if isinstance(task_data, JobClaim):
            await self._process_durable_job(task_data)
            return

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
        self._emit_task_started(task, queue_name)

        try:
            await self._run_attempt(task, queue_name)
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

        self._emit_task_completed(task, queue_name, start_time)
        await self._ack(queue_name, task_data, task._task_id)
        self._tasks_processed += 1

    def _emit_task_started(self, task: BaseTask, queue_name: str) -> None:
        assert task._task_id is not None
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

    def _emit_task_completed(self, task: BaseTask, queue_name: str, start_time: datetime) -> None:
        assert task._task_id is not None
        if not EventRegistry._disabled:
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
            logger.info("Task %s completed successfully", task._task_id)

    async def _process_durable_job(self, claim: JobClaim) -> None:
        store = self._durable_jobs
        assert store is not None
        lease = ActiveJobLease(claim, store)
        try:
            await self._execute_durable_job(claim, lease)
        finally:
            await lease.close()

    async def _execute_durable_job(self, claim: JobClaim, lease: ActiveJobLease) -> None:
        store = self._durable_jobs
        assert store is not None
        start_time = datetime.now(UTC)
        try:
            task = await self._task_serializer.deserialize(
                claim.payload, queue_name=claim.queue, expected_task_id=str(claim.task_id)
            )
        except InvalidTaskPayload:
            if await store.finish(claim, failure=JobFailure.INVALID_PAYLOAD, before_start=True):
                self._tasks_processed += 1
                logger.warning("Rejected durable job %s on queue %r", claim.task_id, claim.queue)
            return
        except Exception:
            logger.warning(
                "Could not deserialize durable job %s. Deferring delivery.", claim.task_id
            )
            await store.reschedule(claim, max(1, claim.retry_delay), before_start=True)
            return

        if not self._lease_live(lease):
            return
        cancellable = self._task_executor.supports_cancellation(task)
        attempt = await store.start(claim, cancellable=cancellable)
        if not self._lease_live(lease) or attempt is None:
            return
        task._current_attempt = attempt
        task.config["max_attempts"] = claim.max_attempts
        task.config["retry_delay"] = claim.retry_delay
        self._emit_task_started(task, claim.queue)

        interrupt = asyncio.timeout(None) if cancellable else None
        try:
            if cancellable:
                assert interrupt is not None
                async with interrupt:
                    lease.track(interrupt)
                    try:
                        value = await self._run_attempt(task, claim.queue, claim, lease)
                    finally:
                        lease.track(None)
            else:
                value = await self._run_attempt(task, claim.queue, claim)
        except Exception as error:
            if not self._lease_live(lease):
                return
            if interrupt is not None and interrupt.expired():
                if await store.finish(claim) == "cancelled":
                    self._record_task_cancel(task, claim.queue)
            else:
                await self._handle_durable_execution_failure(claim, task, error)
            return

        if not self._lease_live(lease):
            return
        try:
            result = self.serializer.serialize({"result": value})
            if len(result) > MAX_RESULT_BYTES:
                raise ValueError("Durable job result exceeds the encoded size limit")
        except Exception as error:
            await self._fail_durable_job(claim, task, JobFailure.RESULT_ENCODING, error)
            return

        outcome = await store.finish(claim, result=result)
        if outcome == "cancelled":
            self._record_task_cancel(task, claim.queue)
        elif outcome == "succeeded":
            self._tasks_processed += 1
            self._emit_task_completed(task, claim.queue, start_time)

    def _record_task_cancel(self, task: BaseTask, queue: str) -> None:
        assert task._task_id is not None
        self._record_durable_cancel(task._task_id, type(task).__name__, queue, task.current_attempt)

    def _record_durable_cancel(self, task_id: str, name: str, queue: str, attempt: int) -> None:
        self._tasks_processed += 1
        EventRegistry.emit_nowait(
            TaskEvent(
                event_type=EventType.TASK_CANCELLED,
                task_id=task_id,
                task_name=name,
                queue=queue,
                worker_id=self.worker_id,
                attempt=attempt,
            )
        )

    async def _handle_durable_execution_failure(
        self, claim: JobClaim, task: BaseTask, error: Exception
    ) -> None:
        store = self._durable_jobs
        assert store is not None
        failure = (
            JobFailure.EXECUTION_TIMEOUT
            if isinstance(error, TimeoutError)
            else JobFailure.EXECUTION_ERROR
        )
        if self._task_executor.should_retry(task, error):
            delay = calculate_retry_delay(
                claim.retry_strategy, claim.retry_delay, task.current_attempt
            )
            outcome = await store.reschedule(claim, delay)
            if outcome == "cancelled":
                self._record_task_cancel(task, claim.queue)
            elif outcome == "queued":
                if self._telemetry is not None:
                    self._telemetry.retried(self.queue_driver)
                EventRegistry.emit_nowait(
                    TaskEvent(
                        event_type=EventType.TASK_REENQUEUED,
                        task_id=str(claim.task_id),
                        task_name=type(task).__name__,
                        queue=claim.queue,
                        worker_id=self.worker_id,
                        attempt=task.current_attempt,
                        error=failure.summary,
                    )
                )
            return
        await self._fail_durable_job(claim, task, failure, error)

    async def _fail_durable_job(
        self,
        claim: JobClaim,
        task: BaseTask,
        failure: JobFailure,
        error: Exception,
    ) -> None:
        store = self._durable_jobs
        assert store is not None
        outcome = await store.finish(claim, failure=failure)
        if outcome == "cancelled":
            self._record_task_cancel(task, claim.queue)
        elif outcome == "failed":
            self._tasks_processed += 1
            EventRegistry.emit_nowait(
                TaskEvent(
                    event_type=EventType.TASK_FAILED,
                    task_id=str(claim.task_id),
                    task_name=type(task).__name__,
                    queue=claim.queue,
                    worker_id=self.worker_id,
                    attempt=task.current_attempt,
                    error=failure.summary,
                )
            )
            await self._task_executor.handle_failed(task, error)

    async def _settle(
        self,
        operation: Callable[[str, bytes], Awaitable[None]],
        queue_name: str,
        task_data: bytes,
    ) -> None:
        try:
            await asyncio.wait_for(operation(queue_name, task_data), timeout=5.0)
        except BaseException:
            abandon_receipt = getattr(self.queue_driver, "_abandon_receipt", None)
            if abandon_receipt is not None:
                try:
                    await asyncio.wait_for(abandon_receipt(queue_name, task_data), timeout=5.0)
                except Exception:
                    logger.exception("Failed to release a delivery on queue %r", queue_name)
            raise

    async def _ack(self, queue_name: str, task_data: bytes, task_id: str) -> None:
        try:
            await self._settle(self.queue_driver.ack, queue_name, task_data)
        except TimeoutError:
            logger.error("Ack timeout for task %s on queue %r", task_id, queue_name)
        except Exception as error:
            logger.error(
                "Failed to acknowledge task %s on queue %r: %s",
                task_id,
                queue_name,
                error,
                exc_info=True,
            )

    async def _nack(self, queue_name: str, task_data: bytes | JobClaim) -> None:
        try:
            if isinstance(task_data, JobClaim):
                assert self._durable_jobs is not None
                await self._durable_jobs.reschedule(task_data, 0, before_start=True)
            else:
                await self._settle(self.queue_driver.nack, queue_name, task_data)
        except Exception:
            logger.exception("Failed to return task delivery to queue %r", queue_name)

    async def _mark_failed(self, queue_name: str, task_data: bytes) -> None:
        mark_failed = getattr(self.queue_driver, "mark_failed", self.queue_driver.ack)
        try:
            await self._settle(mark_failed, queue_name, task_data)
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

                if self._telemetry is not None:
                    self._telemetry.retried(self.queue_driver)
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
            "process_pool": (self._process_manager or get_default_manager()).get_stats(),
        }

    def _handle_shutdown(self) -> None:
        """Handle graceful shutdown signal (SIGTERM or SIGINT).

        Sets self._running to False to exit polling loop. In-flight tasks complete
        before cleanup.
        """
        logger.info("Shutdown signal received")
        self._running = False

    @classmethod
    def _uses_driver(cls, driver: BaseDriver) -> bool:
        return any(worker.queue_driver is driver for worker in cls._active_workers.copy())

    async def _cleanup(self) -> None:
        """Drain tasks and release this worker's resources."""
        from .dispatcher import _dispatcher_owns_driver

        self._running = False
        logger.info("Waiting for running tasks to complete...")
        try:
            if self._tasks:
                await asyncio.wait(self._tasks)
        finally:
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                await asyncio.gather(self._heartbeat_task, return_exceptions=True)
                self._heartbeat_task = None
            if self._worker_session is not None and self._postgres_jobs is not None:
                try:
                    await self._postgres_jobs.health.forget(self._worker_session)
                except Exception:
                    logger.warning("Could not remove heartbeat for worker %s", self.worker_id)
                self._worker_session = None
            self._active_workers.discard(self)
            last_worker = not self._active_workers
            if not self._uses_driver(self.queue_driver) and not _dispatcher_owns_driver(
                self.queue_driver
            ):
                try:
                    await self.queue_driver.disconnect()
                except Exception:
                    logger.exception("Failed to disconnect the worker driver")

        from asynctasq.tasks.infrastructure.process_pool_manager import get_default_manager

        managers = [self._process_manager] if self._process_manager is not None else []
        self._process_manager = None
        if last_worker and not self._active_workers:
            manager = get_default_manager()
            if all(manager is not owned for owned in managers):
                managers.append(manager)
        for manager in managers:
            try:
                await manager.shutdown()
            except Exception:
                logger.exception("Failed to shut down the process pool")

        uptime = (
            int((datetime.now(UTC) - self._start_time).total_seconds()) if self._start_time else 0
        )
        event = WorkerEvent(
            event_type=EventType.WORKER_OFFLINE,
            worker_id=self.worker_id,
            hostname=self.hostname,
            processed=self._tasks_processed,
            uptime_seconds=uptime,
        )
        if last_worker and not self._active_workers:
            await EventRegistry.flush()
            await EventRegistry.emit(event)
            await EventRegistry.close_all()
        else:
            EventRegistry.emit_nowait(event)

        logger.info("Worker shutdown complete")
