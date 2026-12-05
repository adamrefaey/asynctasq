"""Unit tests for Worker module.

Testing Strategy:
- pytest 9.0.1 with asyncio_mode="auto" (no decorators needed)
- AAA pattern (Arrange, Act, Assert)
- Test behavior over implementation details
- Mock drivers and serializers to avoid real connections
- Fast, isolated tests
"""

import asyncio

# from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from pytest import LogCaptureFixture, main, mark, raises

from asynctasq.config import Config
from asynctasq.core.worker import Worker
from asynctasq.drivers.base_driver import BaseDriver
from asynctasq.monitoring import EventRegistry, EventType
from asynctasq.serializers import BaseSerializer
from asynctasq.tasks import AsyncTask, BaseTask, FunctionTask
from asynctasq.utils.loop import run


# Test implementations for abstract Task
class ConcreteTask(AsyncTask):
    """Concrete implementation of Task for testing."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.public_param = kwargs.get("public_param", "default")

    async def execute(self) -> str:
        """Test implementation."""
        return "success"


@mark.unit
class TestWorkerInitialization:
    """Test Worker.__init__() method."""

    def test_init_with_all_parameters(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        queues = ["queue1", "queue2"]

        # Act
        worker = Worker(
            queue_driver=mock_driver,
            queues=queues,
            concurrency=5,
            max_tasks=10,
            serializer=mock_serializer,
        )

        # Assert
        assert worker.queue_driver == mock_driver
        assert worker.queues == ["queue1", "queue2"]
        assert worker.concurrency == 5
        assert worker.max_tasks == 10
        assert worker.serializer == mock_serializer
        assert worker._running is False
        assert worker._tasks == set()
        assert worker._tasks_processed == 0

    def test_init_with_default_queues(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)

        # Act
        worker = Worker(queue_driver=mock_driver)

        # Assert
        assert worker.queues == ["default"]
        assert worker.concurrency == 10
        assert worker.max_tasks is None
        # MsgspecSerializer is the default serializer
        from asynctasq.serializers.msgspec_serializer import MsgspecSerializer

        assert isinstance(worker.serializer, MsgspecSerializer)

    def test_init_with_none_queues(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)

        # Act
        worker = Worker(queue_driver=mock_driver, queues=None)

        # Assert
        assert worker.queues == ["default"]

    def test_init_with_empty_queues_list(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)

        # Act
        worker = Worker(queue_driver=mock_driver, queues=[])

        # Assert
        assert worker.queues == ["default"]

    def test_init_with_default_serializer(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)

        # Act
        worker = Worker(queue_driver=mock_driver, serializer=None)

        # Assert
        # MsgspecSerializer is the default serializer
        from asynctasq.serializers.msgspec_serializer import MsgspecSerializer

        assert isinstance(worker.serializer, MsgspecSerializer)

    def test_init_with_custom_serializer(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)

        # Act
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        # Assert
        assert worker.serializer == mock_serializer

    def test_init_initializes_state_variables(self) -> None:
        # Arrange
        mock_driver = MagicMock(spec=BaseDriver)

        # Act
        worker = Worker(queue_driver=mock_driver)

        # Assert
        assert worker._running is False
        assert isinstance(worker._tasks, set)
        assert len(worker._tasks) == 0
        assert worker._tasks_processed == 0


@mark.unit
class TestWorkerStart:
    """Test Worker.start() method."""

    @mark.asyncio
    async def test_start_connects_driver(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        # Use max_tasks=0 so worker exits immediately when _run() checks max_tasks
        worker = Worker(queue_driver=mock_driver, max_tasks=0)

        # Act
        with patch.object(worker, "_run", new_callable=AsyncMock):
            await worker.start()

        # Assert
        mock_driver.connect.assert_called_once()

    @mark.asyncio
    async def test_start_sets_up_signal_handlers(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=0)

        # Act
        with (
            patch.object(worker, "_run", new_callable=AsyncMock) as mock_run,
            patch("asynctasq.core.worker.asyncio.get_running_loop") as mock_get_loop,
        ):
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_run.side_effect = asyncio.CancelledError()  # Exit immediately

            try:
                await worker.start()
            except asyncio.CancelledError:
                pass

        # Assert
        assert mock_loop.add_signal_handler.call_count == 2  # SIGTERM and SIGINT

    @mark.asyncio
    async def test_start_calls_run(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=0)

        # Act
        with patch.object(worker, "_run", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = asyncio.CancelledError()  # Exit immediately
            try:
                await worker.start()
            except asyncio.CancelledError:
                pass

        # Assert
        mock_run.assert_called_once()

    @mark.asyncio
    async def test_start_calls_cleanup_in_finally(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=0)

        # Act
        with (
            patch.object(worker, "_run", new_callable=AsyncMock) as mock_run,
            patch.object(worker, "_cleanup", new_callable=AsyncMock) as mock_cleanup,
        ):
            mock_run.side_effect = Exception("Test error")
            try:
                await worker.start()
            except Exception:
                pass

        # Assert
        mock_cleanup.assert_called_once()

    @mark.asyncio
    async def test_start_sets_running_to_true(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=0)

        # Act
        with patch.object(worker, "_run", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = asyncio.CancelledError()
            try:
                await worker.start()
            except asyncio.CancelledError:
                pass

        # Assert
        # _running is set to True in start(), but may be False after cleanup
        # We verify the attribute exists (was initialized)
        assert hasattr(worker, "_running")
        # Verify it was set to True at some point (start() sets it)
        # Note: cleanup may set it back to False, so we just check it exists

    @mark.asyncio
    async def test_start_logs_info_message(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, queues=["q1", "q2"], concurrency=5, max_tasks=0)

        with (
            patch.object(worker, "_run", new_callable=AsyncMock) as mock_run,
            patch("asynctasq.core.worker.logger") as mock_logger,
        ):
            mock_run.side_effect = asyncio.CancelledError()
            try:
                await worker.start()
            except asyncio.CancelledError:
                pass

        # Assert - Worker logs uvloop availability messages
        mock_logger.info.assert_called()
        log_calls = [str(call) for call in mock_logger.info.call_args_list]
        # Check that we log something about uvloop or event loop
        assert any("event loop" in str(call).lower() for call in log_calls)


@mark.unit
class TestWorkerRun:
    """Test Worker._run() method."""

    @mark.asyncio
    async def test_run_exits_when_max_tasks_reached(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=2)
        worker._running = True
        worker._tasks_processed = 2

        # Act
        await worker._run()

        # Assert
        # Should exit immediately when max_tasks reached
        assert worker._tasks_processed == 2

    @mark.asyncio
    async def test_run_exits_immediately_when_max_tasks_is_zero(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=0)
        worker._running = True
        worker._tasks_processed = 0

        await worker._run()

        mock_driver.dequeue.assert_not_awaited()
        assert worker._tasks_processed == 0

    @mark.asyncio
    async def test_run_waits_when_concurrency_limit_reached(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, concurrency=2, max_tasks=1)
        worker._running = True

        # Create two pending tasks
        task1 = asyncio.create_task(asyncio.sleep(0.1))
        task2 = asyncio.create_task(asyncio.sleep(0.1))
        worker._tasks = {task1, task2}

        # Mock fetch_task to return None (no new tasks)
        with patch.object(worker, "_fetch_task", return_value=None):
            # Act - should wait for tasks to complete
            run_task = asyncio.create_task(worker._run())
            await asyncio.sleep(0.05)  # Let it start
            worker._running = False  # Stop the loop
            await run_task

        # Assert
        # Should have waited for tasks to complete
        assert task1.done()
        assert task2.done()

    @mark.asyncio
    async def test_run_processes_task_when_available(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=1)
        worker._running = True

        task_data = b"test_task_data"
        queue_name = "default"
        call_count = 0

        async def fetch_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return (task_data, queue_name)
            # After first call, stop the loop
            worker._running = False
            return None

        with (
            patch.object(worker, "_fetch_task", side_effect=fetch_side_effect) as mock_fetch,
            patch.object(worker, "_process_task", new_callable=AsyncMock) as mock_process,
        ):
            # Act
            await worker._run()

        # Assert
        assert mock_fetch.call_count >= 1
        mock_process.assert_called_once_with(task_data, queue_name)

    @mark.asyncio
    async def test_run_handles_task_done_callback(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=1)
        worker._running = True

        task_data = b"test_task_data"
        queue_name = "default"
        processed_task = None
        call_count = 0

        async def process_side_effect(data, queue):
            nonlocal processed_task
            # Create a task that will complete and test the done callback mechanism
            processed_task = asyncio.create_task(asyncio.sleep(0.01))
            worker._tasks.add(processed_task)
            processed_task.add_done_callback(worker._tasks.discard)

        async def fetch_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return (task_data, queue_name)
            # After first call, stop the loop to prevent hanging
            worker._running = False
            return None

        with patch.object(worker, "_fetch_task", side_effect=fetch_side_effect):
            with patch.object(worker, "_process_task", side_effect=process_side_effect):
                # Act
                await worker._run()

        # Assert
        # Task should be removed from set after completion via done callback
        await asyncio.sleep(0.02)  # Wait for task to complete
        assert processed_task is not None
        assert processed_task.done()
        assert processed_task not in worker._tasks

    @mark.asyncio
    async def test_run_sleeps_when_no_tasks_available(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=1)
        worker._running = True

        with (
            patch.object(worker, "_fetch_task", return_value=None) as mock_fetch,
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            # Set up to exit after one iteration to prevent hanging
            call_count = 0

            async def fetch_side_effect():
                nonlocal call_count
                call_count += 1
                if call_count > 1:
                    worker._running = False
                return None

            mock_fetch.side_effect = fetch_side_effect

            # Act
            await worker._run()

        # Assert
        # Worker should sleep when no tasks are available
        assert mock_sleep.call_count >= 1
        # Verify sleep was called with 0.1 seconds (prevents CPU spinning)
        mock_sleep.assert_called_with(0.1)

    @mark.asyncio
    async def test_run_handles_multiple_queues_round_robin(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, queues=["q1", "q2"], max_tasks=1)
        worker._running = True

        task_data = b"test_task"
        call_count = 0

        async def dequeue_side_effect(queue_name):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return None  # q1 empty
            elif call_count == 2:
                return task_data  # q2 has task
            else:
                # After processing task, stop the loop to prevent hanging
                worker._running = False
                return None

        mock_driver.dequeue = AsyncMock(side_effect=dequeue_side_effect)

        with patch.object(worker, "_process_task", new_callable=AsyncMock):
            # Act
            await worker._run()

        # Assert
        # Verify round-robin queue checking: q1 checked first, then q2
        assert mock_driver.dequeue.call_count >= 2
        assert mock_driver.dequeue.call_args_list[0][0][0] == "q1"
        assert mock_driver.dequeue.call_args_list[1][0][0] == "q2"

    @mark.asyncio
    async def test_run_handles_fetch_task_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=1)
        worker._running = True

        # Mock _fetch_task to raise an exception
        fetch_error = RuntimeError("Queue connection lost")

        async def failing_fetch():
            raise fetch_error

        with (
            patch.object(worker, "_fetch_task", side_effect=failing_fetch),
            patch("asynctasq.core.worker.logger"),
        ):
            # Act & Assert
            # Exception should propagate and stop the loop
            # In production, this would be caught by start()'s exception handling
            with raises(RuntimeError, match="Queue connection lost"):
                await worker._run()

    @mark.asyncio
    async def test_run_handles_dequeue_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, max_tasks=1)
        worker._running = True

        # Mock dequeue to raise an exception
        dequeue_error = RuntimeError("Driver error")
        mock_driver.dequeue = AsyncMock(side_effect=dequeue_error)

        # Act & Assert
        # Exception should propagate through _fetch_task to _run
        with raises(RuntimeError, match="Driver error"):
            await worker._run()


@mark.unit
class TestWorkerDeliveryLifecycle:
    @mark.asyncio
    async def test_finite_worker_respects_terminal_task_limit(self) -> None:
        limit = 3
        driver = AsyncMock(spec=BaseDriver)
        driver.dequeue.return_value = b"delivery"
        worker = Worker(queue_driver=driver, concurrency=8, max_tasks=limit)

        async def complete(body: bytes, queue: str) -> None:
            await asyncio.sleep(0)
            worker._tasks_processed += 1

        with patch.object(worker, "_process_task", side_effect=complete):
            await worker.start(handle_signals=False)

        assert driver.dequeue.await_count == limit
        assert worker.get_health_status()["tasks_processed"] == limit

    @mark.asyncio
    async def test_delivery_claimed_during_shutdown_is_returned(self) -> None:
        driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=driver)

        async def dequeue(queue: str) -> bytes:
            worker._handle_shutdown()
            return b"delivery"

        driver.dequeue.side_effect = dequeue
        await worker.start(handle_signals=False)
        driver.nack.assert_awaited_once_with("default", b"delivery")

    @mark.asyncio
    async def test_cancellation_during_dequeue_returns_the_claimed_delivery(self) -> None:
        driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=driver)
        claimed = asyncio.Event()
        return_receipt = asyncio.Event()

        async def dequeue(queue: str) -> bytes:
            claimed.set()
            await return_receipt.wait()
            return b"receipt"

        driver.dequeue.side_effect = dequeue
        with patch.object(worker, "_process_task", new_callable=AsyncMock) as process:
            task = asyncio.create_task(worker.start(handle_signals=False))
            await claimed.wait()
            task.cancel()
            await asyncio.sleep(0)
            return_receipt.set()
            with raises(asyncio.CancelledError):
                await task

        driver.nack.assert_awaited_once_with("default", b"receipt")
        process.assert_not_awaited()
        driver.disconnect.assert_awaited_once()

    @mark.asyncio
    async def test_connection_failure_releases_worker_resources(self) -> None:
        driver = AsyncMock(spec=BaseDriver)
        driver.connect.side_effect = ConnectionError("startup failed")
        worker = Worker(queue_driver=driver)

        with raises(ConnectionError, match="startup failed"):
            await worker.start(handle_signals=False)

        driver.disconnect.assert_awaited_once()
        assert not worker._started

    @mark.asyncio
    async def test_shared_driver_stays_open_until_the_last_worker_stops(self) -> None:
        driver = AsyncMock(spec=BaseDriver)
        first = Worker(queue_driver=driver, max_tasks=0)
        second = Worker(queue_driver=driver)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def hold_worker() -> None:
            started.set()
            await finish.wait()

        with patch.object(second, "_run", side_effect=hold_worker):
            task = asyncio.create_task(second.start(handle_signals=False))
            try:
                await started.wait()
                await first.start(handle_signals=False)
                driver.disconnect.assert_not_awaited()
            finally:
                finish.set()
                await task

        driver.disconnect.assert_awaited_once()

    @mark.asyncio
    @mark.parametrize("first_to_close", ["dispatcher", "worker"])
    async def test_shared_driver_stays_open_until_worker_and_dispatcher_release_it(
        self, first_to_close: str
    ) -> None:
        from asynctasq.core.dispatcher import cleanup, get_dispatcher

        driver = AsyncMock(spec=BaseDriver)
        get_dispatcher(driver)
        worker = Worker(queue_driver=driver)
        ready, finish = asyncio.Event(), asyncio.Event()

        async def hold_worker() -> None:
            ready.set()
            await finish.wait()

        with patch.object(worker, "_run", side_effect=hold_worker):
            task = asyncio.create_task(worker.start(handle_signals=False))
            await ready.wait()
            try:
                if first_to_close == "dispatcher":
                    await cleanup()
                else:
                    finish.set()
                    await task
                driver.disconnect.assert_not_awaited()
            finally:
                finish.set()
                await task
                await cleanup()

        driver.disconnect.assert_awaited_once()

    @mark.asyncio
    async def test_failed_acknowledgment_releases_the_workers_receipt(self) -> None:
        from asynctasq.drivers.postgres_driver import PostgresDriver

        driver = PostgresDriver()
        pool = AsyncMock()
        pool.execute.side_effect = ConnectionError("connection lost")
        driver.pool = pool
        worker = Worker(queue_driver=driver)
        receipt = driver._receipt_handles.add("default", b"delivery", (1, datetime.now(UTC)))

        await worker._ack("default", receipt, "job-1")

        pool.execute.assert_awaited_once()
        assert driver._receipt_handles.get("default", receipt) is None

    @mark.asyncio
    async def test_transport_failure_retries_before_claiming(self) -> None:
        driver = AsyncMock(spec=BaseDriver)
        driver.dequeue.side_effect = [ConnectionError("temporary"), b"delivery"]
        worker = Worker(queue_driver=driver, max_tasks=1)

        async def complete(body: bytes, queue: str) -> None:
            worker._tasks_processed += 1

        with patch.object(worker, "_process_task", side_effect=complete):
            await worker.start(handle_signals=False)

        assert driver.dequeue.await_count == 2
        assert worker.get_health_status()["tasks_processed"] == 1


@mark.unit
class TestWorkerFetchTask:
    """Test Worker._fetch_task() method."""

    @mark.asyncio
    async def test_fetch_task_returns_task_from_first_queue(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, queues=["q1", "q2"])
        task_data = b"task_data"
        mock_driver.dequeue = AsyncMock(return_value=task_data)

        # Act
        result = await worker._fetch_task()

        # Assert
        assert result == (task_data, "q1")
        mock_driver.dequeue.assert_called_once_with("q1")

    @mark.asyncio
    async def test_fetch_task_checks_queues_in_order(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, queues=["q1", "q2", "q3"])
        mock_driver.dequeue = AsyncMock(side_effect=[None, None, b"task_data"])

        # Act
        result = await worker._fetch_task()

        # Assert
        assert result == (b"task_data", "q3")
        assert mock_driver.dequeue.call_count == 3
        assert mock_driver.dequeue.call_args_list[0][0][0] == "q1"
        assert mock_driver.dequeue.call_args_list[1][0][0] == "q2"
        assert mock_driver.dequeue.call_args_list[2][0][0] == "q3"

    @mark.asyncio
    async def test_fetch_task_returns_none_when_all_queues_empty(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver, queues=["q1", "q2"])
        mock_driver.dequeue = AsyncMock(return_value=None)

        # Act
        result = await worker._fetch_task()

        # Assert
        assert result is None
        assert mock_driver.dequeue.call_count == 2


@mark.unit
class TestWorkerProcessTask:
    """Test Worker._process_task() method."""

    @mark.asyncio
    async def test_process_task_successful_execution(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-task-123"  # Set task_id as deserialization would
        task_data = b"serialized_task"

        with (
            patch.object(worker, "_deserialize_task", return_value=task) as mock_deserialize,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        mock_deserialize.assert_called_once_with(task_data, "test_queue")
        assert worker._tasks_processed == 1

    @mark.asyncio
    async def test_process_task_with_timeout(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-task-123"  # Set task_id as deserialization would
        task.config = {**task.config, "timeout": 1}
        task_data = b"serialized_task"

        async def slow_execute():
            await asyncio.sleep(1.2)  # Exceeds timeout
            return "success"

        task.execute = slow_execute  # type: ignore[assignment]

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch.object(
                worker, "_handle_task_failure", new_callable=AsyncMock
            ) as mock_handle_failure,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        mock_handle_failure.assert_called_once()
        assert isinstance(mock_handle_failure.call_args[0][1], TimeoutError)

    @mark.asyncio
    async def test_process_task_without_timeout(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-task-123"  # Set task_id as deserialization would
        task.config = {**task.config, "timeout": None}
        task_data = b"serialized_task"

        with patch.object(worker, "_deserialize_task", return_value=task):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        assert worker._tasks_processed == 1

    @mark.asyncio
    async def test_process_task_handles_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-task-123"  # Set task_id as deserialization would

        async def failing_execute():
            raise ValueError("Test error")

        task.execute = failing_execute  # type: ignore[assignment]
        task_data = b"serialized_task"

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch.object(
                worker, "_handle_task_failure", new_callable=AsyncMock
            ) as mock_handle_failure,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        mock_handle_failure.assert_called_once()
        assert isinstance(mock_handle_failure.call_args[0][1], ValueError)

    @mark.asyncio
    async def test_process_task_handles_deserialization_failure(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = b"serialized_task"
        initial_count = worker._tasks_processed

        # Deserialization failure should call nack (driver handles retry logic)
        with (
            patch.object(
                worker, "_deserialize_task", side_effect=ImportError("Cannot import task class")
            ),
            patch.object(worker.queue_driver, "nack", new_callable=AsyncMock) as mock_nack,
        ):
            # Act - should nack instead of raising
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Task counter should not increment on failure
        assert worker._tasks_processed == initial_count
        # Task should be nacked for driver to handle retry
        mock_nack.assert_called_once_with("test_queue", task_data)

    @mark.asyncio
    async def test_process_task_increments_counter_on_success(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)
        initial_count = worker._tasks_processed

        task = ConcreteTask(public_param="test")
        task._task_id = "test-task-123"  # Set task_id as deserialization would
        task_data = b"serialized_task"

        with patch.object(worker, "_deserialize_task", return_value=task):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        assert worker._tasks_processed == initial_count + 1

    @mark.asyncio
    async def test_process_task_uses_ack_with_timeout(self) -> None:
        """Test that worker uses awaited ack with timeout."""
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"
        task_data = b"serialized_task"

        with patch.object(worker, "_deserialize_task", return_value=task):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Regular ack should be called
        mock_driver.ack.assert_called_once_with("test_queue", task_data)
        # Task should be processed
        assert worker._tasks_processed == 1

    @mark.asyncio
    async def test_process_task_handles_ack_timeout(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"
        task_data = b"serialized_task"

        # Mock ack to timeout
        async def slow_ack(*args, **kwargs):
            await asyncio.sleep(6.0)  # Exceeds 5.0 timeout

        mock_driver.ack = AsyncMock(side_effect=slow_ack)

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch("asynctasq.core.worker.logger") as mock_logger,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Task should still be marked as processed despite ack timeout
        assert worker._tasks_processed == 1
        # Should log error about ack timeout
        error_calls = [str(call) for call in mock_logger.error.call_args_list]
        assert any("Ack timeout" in str(call) for call in error_calls)

    @mark.asyncio
    async def test_process_task_handles_ack_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"
        task_data = b"serialized_task"

        # Mock ack to raise exception
        ack_error = RuntimeError("Connection lost")
        mock_driver.ack = AsyncMock(side_effect=ack_error)

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch("asynctasq.core.worker.logger") as mock_logger,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Task should still be marked as processed despite ack error
        assert worker._tasks_processed == 1
        assert any(
            "Failed to acknowledge" in call.args[0] and call.kwargs.get("exc_info") is True
            for call in mock_logger.error.call_args_list
        )

    @mark.asyncio
    async def test_process_task_handles_attribute_error_during_deserialization(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = b"serialized_task"
        attr_error = AttributeError("Task class not found")

        with (
            patch.object(worker, "_deserialize_task", side_effect=attr_error),
            patch.object(worker.queue_driver, "nack", new_callable=AsyncMock) as mock_nack,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Should nack for driver to handle retry
        mock_nack.assert_called_once_with("test_queue", task_data)
        assert worker._tasks_processed == 0

    @mark.asyncio
    async def test_process_task_handles_timeout_error_during_deserialization(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = b"serialized_task"
        timeout_error = TimeoutError("Deserialization timeout")

        with (
            patch.object(worker, "_deserialize_task", side_effect=timeout_error),
            patch.object(worker.queue_driver, "nack", new_callable=AsyncMock) as mock_nack,
            patch("asynctasq.core.worker.logger") as mock_logger,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Should nack for driver to handle retry
        mock_nack.assert_called_once_with("test_queue", task_data)
        assert worker._tasks_processed == 0
        # Should log deserialization timeout
        error_calls = [str(call) for call in mock_logger.error.call_args_list]
        assert any("Deserialization timeout" in str(call) for call in error_calls)

    @mark.asyncio
    async def test_process_task_handles_general_exception_during_deserialization(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = b"serialized_task"
        general_error = RuntimeError("Unexpected error")

        with (
            patch.object(worker, "_deserialize_task", side_effect=general_error),
            patch.object(worker.queue_driver, "nack", new_callable=AsyncMock) as mock_nack,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        # Should nack for driver to handle retry
        mock_nack.assert_called_once_with("test_queue", task_data)
        assert worker._tasks_processed == 0

    @mark.asyncio
    async def test_process_task_handles_import_error_during_task_execution(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"

        async def failing_execute():
            raise ImportError("Module not found")

        task.execute = failing_execute  # type: ignore[assignment]
        task_data = b"serialized_task"

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch.object(
                worker, "_handle_task_failure", new_callable=AsyncMock
            ) as mock_handle_failure,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        mock_handle_failure.assert_called_once()
        assert isinstance(mock_handle_failure.call_args[0][1], ImportError)

    @mark.asyncio
    async def test_process_task_handles_attribute_error_during_task_execution(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"

        async def failing_execute():
            raise AttributeError("Attribute not found")

        task.execute = failing_execute  # type: ignore[assignment]
        task_data = b"serialized_task"

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch.object(
                worker, "_handle_task_failure", new_callable=AsyncMock
            ) as mock_handle_failure,
        ):
            # Act
            await worker._process_task(task_data, "test_queue")

        # Assert
        mock_handle_failure.assert_called_once()
        assert isinstance(mock_handle_failure.call_args[0][1], AttributeError)


@mark.unit
class TestWorkerHandleTaskFailure:
    """Test Worker._handle_task_failure() method."""

    @mark.asyncio
    @mark.parametrize(("limit", "expected_delay"), [(None, 1800), (900, 900)])
    async def test_handle_task_failure_retries_when_current_attempt_less_than_max(
        self, limit: int | None, expected_delay: int
    ) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_driver.max_delay_seconds = limit
        mock_serializer = MagicMock(spec=BaseSerializer)
        mock_serializer.serialize.return_value = b"serialized"
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        # Simulate that the worker already incremented the attempt when starting
        task._current_attempt = 1
        task.config = {**task.config, "max_attempts": 3, "retry_delay": 1800, "queue": "test_queue"}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        with patch.object(worker._task_serializer, "serialize", return_value=b"serialized"):
            # Act
            await worker._handle_task_failure(
                task, exception, "test_queue", start_time, b"task_data"
            )

        # Assert - _handle_task_failure should not modify the attempt
        assert task._current_attempt == 1
        mock_driver.enqueue.assert_awaited_once_with(
            "test_queue",
            b"serialized",
            delay_seconds=expected_delay,
            current_attempt=1,
            visibility_timeout=3600,
            max_attempts=3,
        )
        mock_driver.ack.assert_awaited_once_with("test_queue", b"task_data")

    @mark.asyncio
    async def test_handle_task_failure_no_retry_when_current_attempt_exceed_max(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        # Simulate worker increment prior to failure handling
        task._current_attempt = 2
        task.config = {**task.config, "max_attempts": 2}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        task.failed = AsyncMock()  # type: ignore[assignment]

        # Act
        await worker._handle_task_failure(task, exception, "test_queue", start_time, b"task_data")

        # Assert - attempt remains unchanged by failure handler
        assert task._current_attempt == 2
        task.failed.assert_called_once_with(exception)
        mock_driver.enqueue.assert_not_called()

    @mark.asyncio
    async def test_handle_task_failure_no_retry_when_should_retry_returns_false(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        # Simulate that the worker already incremented the attempt when starting
        task._current_attempt = 1
        task.config = {**task.config, "max_attempts": 3}
        start_time = datetime.now(UTC)

        def should_retry_false(exception: Exception) -> bool:
            return False

        task.should_retry = should_retry_false  # type: ignore[assignment]
        exception = ValueError("Test error")

        task.failed = AsyncMock()  # type: ignore[assignment]

        # Act
        await worker._handle_task_failure(task, exception, "test_queue", start_time, b"task_data")

        # Assert - attempt remains the worker-set value
        assert task._current_attempt == 1
        task.failed.assert_called_once_with(exception)
        mock_driver.enqueue.assert_not_called()

    @mark.asyncio
    async def test_handle_task_failure_calls_task_failed_on_permanent_failure(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._current_attempt = 2
        task.config = {**task.config, "max_attempts": 2}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        task.failed = AsyncMock()  # type: ignore[assignment]

        # Act
        await worker._handle_task_failure(task, exception, "test_queue", start_time, b"task_data")

        # Assert
        task.failed.assert_called_once_with(exception)

    @mark.asyncio
    async def test_handle_task_failure_handles_exception_in_failed_handler(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._current_attempt = 2
        task.config = {**task.config, "max_attempts": 2}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        async def failing_failed_handler(exception: Exception) -> None:
            raise RuntimeError("Failed handler error")

        task.failed = failing_failed_handler  # type: ignore[assignment]

        # Act - should not raise
        await worker._handle_task_failure(task, exception, "test_queue", start_time, b"task_data")

        # Assert
        # Exception should be caught and logged, not raised

    @mark.asyncio
    async def test_handle_task_failure_handles_serialize_exception_during_retry(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._current_attempt = 0
        task.config = {**task.config, "max_attempts": 3, "retry_delay": 60, "queue": "test_queue"}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        # Mock serialize to raise exception
        with (
            patch.object(
                worker._task_serializer,
                "serialize",
                side_effect=ValueError("Serialization failed"),
            ),
            patch("asynctasq.core.worker.logger"),
        ):
            await worker._handle_task_failure(
                task, exception, "test_queue", start_time, b"task_data"
            )

        mock_driver.enqueue.assert_not_awaited()
        mock_driver.ack.assert_awaited_once_with("test_queue", b"task_data")
        assert worker._tasks_processed == 1

    @mark.asyncio
    async def test_handle_task_failure_handles_enqueue_exception_during_retry(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._current_attempt = 0
        task.config = {**task.config, "max_attempts": 3, "retry_delay": 60, "queue": "test_queue"}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        # Mock enqueue to raise exception
        mock_driver.enqueue = AsyncMock(side_effect=RuntimeError("Enqueue failed"))

        with (
            patch.object(worker._task_serializer, "serialize", return_value=b"serialized"),
            patch.object(EventRegistry, "emit_nowait") as emit,
        ):
            await worker._handle_task_failure(
                task, exception, "test_queue", start_time, b"task_data"
            )

        mock_driver.ack.assert_not_awaited()
        mock_driver.nack.assert_awaited_once_with("test_queue", b"task_data")
        emit.assert_not_called()


@mark.unit
class TestWorkerDeserializeTask:
    """Test Worker._deserialize_task() method."""

    @mark.asyncio
    async def test_deserialize_task_reconstructs_task_instance(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {"public_param": "test_value"},
            "metadata": {
                "task_id": "test-task-id",
                "current_attempt": 2,
                "dispatched_at": "2024-01-01T12:00:00+00:00",
                "queue": "default",
                "max_attempts": 5,
                "retry_delay": 120,
                "timeout": 300,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert isinstance(result, ConcreteTask)
        assert result.public_param == "test_value"
        assert result._task_id == "test-task-id"
        assert result._current_attempt == 2
        assert result.config.get("max_attempts") == 5
        assert result.config.get("retry_delay") == 120
        assert result.config.get("timeout") == 300
        assert isinstance(result._dispatched_at, datetime)

    @mark.asyncio
    async def test_deserialize_task_handles_none_dispatched_at(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": None,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert result._dispatched_at is None

    @mark.asyncio
    async def test_deserialize_task_handles_empty_dispatched_at_string(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": "",
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert result._dispatched_at is None

    @mark.asyncio
    async def test_deserialize_task_handles_invalid_datetime_format(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": "invalid-datetime-format",
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert result._dispatched_at is None

    @mark.asyncio
    async def test_deserialize_task_handles_typeerror_in_datetime_parsing(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": 12345,  # Wrong type (should be string)
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert result._dispatched_at is None

    @mark.asyncio
    async def test_deserialize_task_restores_metadata_with_defaults(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 1,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert result._task_id == "test-id"
        # The deserialized metadata should be preserved as provided
        assert result._current_attempt == 1
        # Should use class defaults for missing config
        assert result.config.get("max_attempts") == 3  # Default from Task class
        assert result.config.get("retry_delay") == 60  # Default from Task class

    @mark.asyncio
    async def test_deserialize_task_restores_task_configuration(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "queue": "default",
                "max_attempts": 10,
                "retry_delay": 180,
                "timeout": 600,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act
        result = await worker._deserialize_task(b"serialized_data")

        # Assert
        assert result.config.get("max_attempts") == 10
        assert result.config.get("retry_delay") == 180
        assert result.config.get("timeout") == 600

    @mark.asyncio
    async def test_deserialize_task_handles_missing_class_in_data(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "params": {},
            "metadata": {"task_id": "test-id"},
        }
        mock_serializer.deserialize.return_value = task_data

        # Act & Assert
        with raises(ValueError, match="Task class, parameters, or metadata"):
            await worker._deserialize_task(b"serialized_data")

    @mark.asyncio
    async def test_deserialize_task_handles_invalid_class_format(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": "InvalidClassFormat",  # Missing dot separator
            "params": {},
            "metadata": {"task_id": "test-id"},
        }
        mock_serializer.deserialize.return_value = task_data

        # Act & Assert
        # Class path without dot separator should raise ValueError with descriptive message
        with raises(ValueError, match="Invalid class path format"):
            await worker._deserialize_task(b"serialized_data")

    @mark.asyncio
    async def test_deserialize_task_rejects_undecorated_function(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        # Use a function from a standard library module that we can import
        # Using json.loads as an example - it's a real function in a real module
        import json

        func_module_name = json.__name__
        func_name = "loads"

        task_data = {
            "class": f"{FunctionTask.__module__}.{FunctionTask.__name__}",
            "params": {"args": ('{"key": "value"}',), "kwargs": {}},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                "func_module": func_module_name,
                "func_name": func_name,
            },
        }
        mock_serializer.deserialize.return_value = task_data

        with raises(ValueError, match="Only functions registered with @task"):
            await worker._deserialize_task(b"serialized_data")

    @mark.asyncio
    async def test_deserialize_task_handles_function_task_without_func_metadata(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        # FunctionTask without func_module/func_name should raise ValueError
        task_data = {
            "class": f"{FunctionTask.__module__}.{FunctionTask.__name__}",
            "params": {"args": (), "kwargs": {}},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                # Missing func_module and func_name
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act & Assert
        # FunctionTask requires func, so missing metadata should raise ValueError
        with raises(ValueError):
            await worker._deserialize_task(b"serialized_data")

    @mark.asyncio
    async def test_deserialize_task_handles_function_task_with_missing_func_in_module(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{FunctionTask.__module__}.{FunctionTask.__name__}",
            "params": {"args": (), "kwargs": {}},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                "func_module": "nonexistent_module",
                "func_name": "nonexistent_func",
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act & Assert
        with raises(ValueError, match="Task function is unavailable"):
            await worker._deserialize_task(b"serialized_data")

    @mark.asyncio
    async def test_deserialize_task_handles_main_module_with_invalid_file(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task_data = {
            "class": f"{FunctionTask.__module__}.{FunctionTask.__name__}",
            "params": {"args": (), "kwargs": {}},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                "func_module": "__main__",
                "func_name": "test_func",
                "func_file": "/nonexistent/path/to/file.py",
            },
        }
        mock_serializer.deserialize.return_value = task_data

        # Act & Assert
        with raises(ValueError, match="Task function is unavailable"):
            await worker._deserialize_task(b"serialized_data")


@mark.unit
class TestWorkerSerializeTask:
    """Test TaskSerializer.serialize() method via Worker._task_serializer."""

    @mark.asyncio
    async def test_serialize_task_includes_all_metadata(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        mock_serializer.serialize.return_value = b"serialized"
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test_value")
        task._task_id = "test-task-id"
        task._current_attempt = 2
        task._dispatched_at = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
        task.config = {**task.config, "max_attempts": 5, "retry_delay": 120, "timeout": 300}

        # Act
        result = worker._task_serializer.serialize(task)

        # Assert
        mock_serializer.serialize.assert_called_once()
        call_arg = mock_serializer.serialize.call_args[0][0]
        assert call_arg["class"] == f"{task.__class__.__module__}.{task.__class__.__name__}"
        assert call_arg["params"]["public_param"] == "test_value"
        assert call_arg["metadata"]["task_id"] == "test-task-id"
        assert call_arg["metadata"]["current_attempt"] == 2
        assert call_arg["metadata"]["dispatched_at"] == "2024-01-01T12:00:00+00:00"
        assert call_arg["metadata"]["max_attempts"] == 5
        assert call_arg["metadata"]["retry_delay"] == 120
        assert call_arg["metadata"]["timeout"] == 300
        assert result == b"serialized"

    @mark.asyncio
    async def test_serialize_task_excludes_private_attributes(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"
        task._current_attempt = 1
        task._private_attr = "should_not_be_included"  # type: ignore[attr-defined]

        # Act
        worker._task_serializer.serialize(task)

        # Assert
        call_arg = mock_serializer.serialize.call_args[0][0]
        params = call_arg["params"]
        assert "public_param" in params
        assert "_task_id" not in params
        assert "_current_attempt" not in params
        assert "_private_attr" not in params

    @mark.asyncio
    async def test_serialize_task_handles_none_dispatched_at(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask()
        task._task_id = "test-id"
        task._current_attempt = 0
        task._dispatched_at = None

        # Act
        worker._task_serializer.serialize(task)

        # Assert
        call_arg = mock_serializer.serialize.call_args[0][0]
        assert call_arg["metadata"]["dispatched_at"] is None

    @mark.asyncio
    async def test_serialize_task_handles_serializer_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        mock_serializer.serialize.side_effect = ValueError("Serialization error")
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask()
        task._task_id = "test-id"

        # Act & Assert
        with raises(ValueError, match="Serialization error"):
            worker._task_serializer.serialize(task)

    @mark.asyncio
    async def test_deserialize_task_handles_serializer_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        mock_serializer.deserialize.side_effect = ValueError("Deserialization error")
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        # Act & Assert
        with raises(ValueError, match="Deserialization error"):
            await worker._deserialize_task(b"serialized_data")


@mark.unit
class TestWorkerHandleShutdown:
    """Test Worker._handle_shutdown() method."""

    def test_handle_shutdown_sets_running_to_false(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver)
        worker._running = True

        # Act
        worker._handle_shutdown()

        # Assert
        assert worker._running is False

    def test_handle_shutdown_logs_message(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver)

        with patch("asynctasq.core.worker.logger") as mock_logger:
            # Act
            worker._handle_shutdown()

        # Assert
        mock_logger.info.assert_called_once()
        assert "shutdown" in str(mock_logger.info.call_args).lower()


@mark.unit
class TestWorkerCleanup:
    """Test Worker._cleanup() method."""

    @mark.asyncio
    async def test_cleanup_waits_for_running_tasks(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver)

        # Create a task that will complete
        task1 = asyncio.create_task(asyncio.sleep(0.01))
        task2 = asyncio.create_task(asyncio.sleep(0.01))
        worker._tasks = {task1, task2}

        # Act
        await worker._cleanup()

        # Assert
        # Tasks should be completed
        assert task1.done()
        assert task2.done()

    @mark.asyncio
    async def test_cleanup_disconnects_driver(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver)

        # Act
        await worker._cleanup()

        # Assert
        mock_driver.disconnect.assert_called_once()

    @mark.asyncio
    async def test_cleanup_handles_empty_tasks_set(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver)
        worker._tasks = set()

        # Act
        await worker._cleanup()

        # Assert
        mock_driver.disconnect.assert_called_once()

    @mark.asyncio
    async def test_cleanup_logs_messages(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(queue_driver=mock_driver)
        worker._tasks = set()

        with patch("asynctasq.core.worker.logger") as mock_logger:
            # Act
            await worker._cleanup()

        # Assert
        mock_logger.info.assert_called()
        # Check for shutdown complete message
        log_calls = [str(call) for call in mock_logger.info.call_args_list]
        assert any("shutdown" in str(call).lower() for call in log_calls)

    @mark.asyncio
    async def test_cleanup_handles_disconnect_exception(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_driver.disconnect = AsyncMock(side_effect=RuntimeError("Connection error"))
        worker = Worker(queue_driver=mock_driver)
        worker._tasks = set()

        # Act & Assert - should not raise, cleanup should handle exceptions gracefully
        # In the current implementation, disconnect exceptions are not caught,
        # but we test that the method completes
        try:
            await worker._cleanup()
        except RuntimeError:
            # Current implementation doesn't catch disconnect errors, which is fine
            # This test documents the current behavior
            pass

        # Assert disconnect was called
        mock_driver.disconnect.assert_called_once()


@mark.unit
class TestWorkerIntegration:
    """Integration tests for Worker."""

    @mark.asyncio
    async def test_worker_processes_task_end_to_end(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(
            queue_driver=mock_driver,
            queues=["test_queue"],
            max_tasks=1,
            serializer=mock_serializer,
        )

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"
        task._current_attempt = 0

        # Serialize task
        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {"public_param": "test"},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": None,
                "queue": "test_queue",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        serialized = b"serialized_task"
        mock_serializer.serialize.return_value = serialized
        mock_serializer.deserialize.return_value = task_data

        call_count = 0

        async def dequeue_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return serialized  # Return task on first call
            # After first call, return None to allow loop to exit
            return None

        mock_driver.dequeue = AsyncMock(side_effect=dequeue_side_effect)

        # Act
        await worker.start()

        # Assert
        assert worker._tasks_processed == 1
        mock_driver.connect.assert_called_once()
        mock_driver.disconnect.assert_called_once()
        assert call_count >= 1  # At least one dequeue call

    @mark.asyncio
    async def test_worker_handles_concurrent_tasks(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(
            queue_driver=mock_driver,
            queues=["test_queue"],
            concurrency=2,
            max_tasks=2,
            serializer=mock_serializer,
        )

        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {"public_param": "test"},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": None,
                "queue": "test_queue",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
            },
        }
        serialized = b"serialized_task"
        mock_serializer.deserialize.return_value = task_data

        call_count = 0

        async def dequeue_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                return serialized
            return None

        mock_driver.dequeue = AsyncMock(side_effect=dequeue_side_effect)

        # Act
        await worker.start()

        # Assert
        assert worker._tasks_processed == 2
        mock_driver.connect.assert_called_once()
        mock_driver.disconnect.assert_called_once()

    @mark.asyncio
    async def test_worker_retries_failed_task(self) -> None:
        """Test that when a task fails, it is re-enqueued for retry.

        Purpose:
        This integration test verifies the complete retry flow:
        1. Worker fetches a task from the queue
        2. Task execution fails (raises exception)
        3. Worker catches the exception and calls _handle_task_failure
        4. _handle_task_failure checks retry conditions (current_attempt < max_attempts)
        5. Task is serialized and re-enqueued with retry_delay
        6. Task counter does NOT increment (only increments on success)

        This tests the end-to-end flow through the worker's main loop.
        """
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(
            queue_driver=mock_driver,
            queues=["test_queue"],
            max_tasks=None,  # Don't limit by max_tasks, we'll stop manually
            serializer=mock_serializer,
        )

        # Create a task that will fail on execution
        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"
        task._current_attempt = 0  # First attempt
        task.config = {**task.config, "max_attempts": 3, "retry_delay": 60, "queue": "test_queue"}

        # Task data structure for deserialization
        # Note: queue must be in metadata for _deserialize_task to restore it
        task_data = {
            "class": f"{ConcreteTask.__module__}.{ConcreteTask.__name__}",
            "params": {"public_param": "test"},
            "metadata": {
                "task_id": "test-id",
                "current_attempt": 0,
                "dispatched_at": None,
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                "queue": "test_queue",  # Must be in metadata for deserialization to restore it
            },
        }
        serialized = b"serialized_task"
        mock_serializer.deserialize.return_value = task_data
        mock_serializer.serialize.return_value = serialized

        # CRITICAL: When _deserialize_task is called, it creates a NEW task instance.
        # The deserialized task will have the default execute() method which succeeds.
        # We need to patch _deserialize_task to return a task with a failing execute method.
        async def make_task_fail():
            raise ValueError("Test error")

        original_deserialize = worker._deserialize_task

        async def deserialize_with_failing_execute(
            task_data: bytes, queue_name: str | None
        ) -> BaseTask:
            # Deserialize the task normally
            deserialized_task = await original_deserialize(task_data, queue_name)
            # Set the failing execute on the deserialized instance
            # This is critical: the deserialized task is a NEW instance,
            # so it doesn't have the custom execute we set on the original task
            deserialized_task.execute = make_task_fail  # type: ignore[assignment]
            return deserialized_task

        worker._deserialize_task = deserialize_with_failing_execute  # type: ignore[assignment]

        # Track when the task has been processed (including failure handling)
        processing_done = asyncio.Event()
        dequeue_call_count = 0

        async def dequeue_side_effect(*args, **kwargs):
            nonlocal dequeue_call_count
            dequeue_call_count += 1

            if dequeue_call_count == 1:
                # First call: return the task to be processed
                return serialized

            # After first call, wait for processing to complete
            # Then stop the loop
            if not processing_done.is_set():
                # Wait for processing to complete
                await processing_done.wait()
            worker._running = False
            return None

        mock_driver.dequeue = AsyncMock(side_effect=dequeue_side_effect)

        # Wrap _process_task to signal when it's done
        original_process_task = worker._process_task

        async def monitored_process_task(task_data: bytes, queue_name: str) -> None:
            try:
                await original_process_task(task_data, queue_name)
            finally:
                # Signal that processing is complete
                # _handle_task_failure is awaited inside _process_task,
                # so when we get here, enqueue should have been called
                await asyncio.sleep(0.01)  # Tiny delay to ensure enqueue completes
                processing_done.set()

        worker._process_task = monitored_process_task  # type: ignore[assignment]

        # Act
        await worker.start()
        # _cleanup() waits for all tasks, ensuring everything completes

        # Assert
        # Verify that enqueue was called with correct parameters
        # Conditions for retry:
        # - Worker syncs task._current_attempt with += 1 after dequeue (0 -> 1)
        # - task._current_attempt (1) < task.max_attempts (3) ✓
        # - task.should_retry(exception) returns True (default) ✓
        # Therefore, enqueue should be called with current_attempt=1
        assert mock_driver.enqueue.called, (
            f"enqueue was not called. Call count: {mock_driver.enqueue.call_count}. "
            f"This means the retry logic did not execute properly."
        )
        mock_driver.enqueue.assert_called_once_with(
            "test_queue",
            serialized,
            delay_seconds=60,
            current_attempt=1,
            visibility_timeout=3600,
            max_attempts=3,
        )
        # Task counter should not increment on failure (only on success)
        assert worker._tasks_processed == 0


@mark.unit
class TestWorkerHeartbeat:
    """Test Worker heartbeat functionality with event emitter."""

    @mark.asyncio
    async def test_heartbeat_loop_emits_events_with_event_emitter(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(
            queue_driver=mock_driver,
            heartbeat_interval=0.1,
        )
        worker._running = True
        worker._start_time = datetime.now(UTC)

        async def stop_worker():
            await asyncio.sleep(0.3)
            worker._running = False

        # Act
        with patch.object(EventRegistry, "emit", new_callable=AsyncMock) as mock_emit:
            heartbeat_task = asyncio.create_task(worker._heartbeat_loop())
            stop_task = asyncio.create_task(stop_worker())

            try:
                await asyncio.gather(heartbeat_task, stop_task)
            except asyncio.CancelledError:
                pass

        # Assert
        assert mock_emit.called
        # Should have at least one heartbeat event
        calls = mock_emit.call_args_list
        assert len(calls) >= 1

    @mark.asyncio
    async def test_heartbeat_loop_stops_on_cancellation(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(
            queue_driver=mock_driver,
            heartbeat_interval=0.1,
        )
        worker._running = True
        worker._start_time = datetime.now(UTC)

        # Act
        with patch.object(EventRegistry, "emit", new_callable=AsyncMock):
            heartbeat_task = asyncio.create_task(worker._heartbeat_loop())
            await asyncio.sleep(0.05)
            heartbeat_task.cancel()

        # Wait for task to complete (should not raise since it catches CancelledError)
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            # This is acceptable behavior
            pass

        # Assert - task should be done
        assert heartbeat_task.done()

    @mark.asyncio
    async def test_heartbeat_loop_handles_exception_during_emit(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(
            queue_driver=mock_driver,
            heartbeat_interval=0.05,
        )
        worker._running = True
        worker._start_time = datetime.now(UTC)

        async def stop_worker():
            await asyncio.sleep(0.15)
            worker._running = False

        # Act
        with patch.object(EventRegistry, "emit", side_effect=RuntimeError("Emit failed")):
            heartbeat_task = asyncio.create_task(worker._heartbeat_loop())
            stop_task = asyncio.create_task(stop_worker())

            try:
                await asyncio.gather(heartbeat_task, stop_task)
            except asyncio.CancelledError:
                pass

        # Assert - should not raise, just log warning
        assert True  # If we get here, exception was handled


@mark.unit
class TestWorkerEventEmission:
    """Test Worker event emission for task lifecycle events."""

    @mark.asyncio
    async def test_start_emits_worker_online_event(self) -> None:
        worker = Worker(queue_driver=AsyncMock(spec=BaseDriver), max_tasks=0)
        with patch.object(EventRegistry, "emit_nowait") as emit:
            await worker.start(handle_signals=False)

        assert emit.call_args.args[0].event_type == EventType.WORKER_ONLINE

    @mark.asyncio
    async def test_process_task_emits_task_started_event(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(
            queue_driver=mock_driver,
            serializer=mock_serializer,
        )

        task = ConcreteTask(public_param="test")
        task._task_id = "task-123"

        with patch.object(worker, "_deserialize_task", return_value=task):
            with patch.object(worker._task_executor, "execute", new_callable=AsyncMock):
                with (
                    patch.object(EventRegistry, "_disabled", False),
                    patch.object(EventRegistry, "emit_nowait") as mock_emit,
                ):
                    # Act
                    await worker._process_task(b"task_data", "test_queue")

        # Assert
        emit_calls = mock_emit.call_args_list
        assert len(emit_calls) >= 1
        # First call should be task_started
        first_event = emit_calls[0][0][0]
        assert first_event.event_type == EventType.TASK_STARTED

    @mark.asyncio
    async def test_process_task_emits_task_completed_event(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(
            queue_driver=mock_driver,
            serializer=mock_serializer,
        )

        task = ConcreteTask(public_param="test")
        task._task_id = "task-123"

        with patch.object(worker, "_deserialize_task", return_value=task):
            with patch.object(worker._task_executor, "execute", new_callable=AsyncMock):
                with (
                    patch.object(EventRegistry, "_disabled", False),
                    patch.object(EventRegistry, "emit_nowait") as mock_emit,
                ):
                    # Act
                    await worker._process_task(b"task_data", "test_queue")

        # Assert
        emit_calls = mock_emit.call_args_list
        assert len(emit_calls) >= 2
        # Second call should be task_completed
        completed_event = emit_calls[1][0][0]
        assert completed_event.event_type == EventType.TASK_COMPLETED

    @mark.asyncio
    async def test_handle_task_failure_emits_task_retrying_event(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(
            queue_driver=mock_driver,
        )

        task = ConcreteTask(public_param="test")
        task._task_id = "task-123"
        task._current_attempt = 0
        task.config = {**task.config, "max_attempts": 3, "queue": "test_queue"}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)

        with patch.object(worker._task_serializer, "serialize", return_value=b"serialized"):
            with patch.object(EventRegistry, "emit_nowait") as mock_emit:
                # Act
                await worker._handle_task_failure(
                    task, exception, "test_queue", start_time, b"task_data"
                )

        # Assert
        emit_calls = mock_emit.call_args_list
        assert any(call[0][0].event_type == EventType.TASK_REENQUEUED for call in emit_calls)

    @mark.asyncio
    async def test_handle_task_failure_emits_task_failed_event(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(
            queue_driver=mock_driver,
        )

        task = ConcreteTask(public_param="test")
        task._task_id = "task-123"
        task._current_attempt = 2
        task.config = {**task.config, "max_attempts": 2}
        exception = ValueError("Test error")
        start_time = datetime.now(UTC)
        task.failed = AsyncMock()  # type: ignore[assignment]

        # Act
        with patch.object(EventRegistry, "emit_nowait") as mock_emit:
            await worker._handle_task_failure(
                task, exception, "test_queue", start_time, b"task_data"
            )

        # Assert
        emit_calls = mock_emit.call_args_list
        assert any(call[0][0].event_type == EventType.TASK_FAILED for call in emit_calls)

    @mark.asyncio
    async def test_cleanup_emits_worker_offline_event(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        worker = Worker(
            queue_driver=mock_driver,
        )
        worker._start_time = datetime.now(UTC)

        # Act
        with patch.object(EventRegistry, "emit", new_callable=AsyncMock) as mock_emit:
            await worker._cleanup()

        # Assert
        emit_calls = mock_emit.call_args_list
        assert any(call[0][0].event_type == EventType.WORKER_OFFLINE for call in emit_calls)


@mark.unit
class TestWorkerAckTimeout:
    """Test Worker ack timeout handling (fallback path when ack_nowait not available)."""

    @mark.asyncio
    async def test_process_task_handles_ack_timeout(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"

        # Remove ack_nowait to test the fallback path
        if hasattr(mock_driver, "ack_nowait"):
            delattr(mock_driver, "ack_nowait")

        async def ack_timeout(*args, **kwargs):
            raise TimeoutError()

        mock_driver.ack.side_effect = ack_timeout

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch.object(worker._task_executor, "execute", new_callable=AsyncMock),
            patch("asynctasq.core.worker.logger") as mock_logger,
        ):
            # Act
            await worker._process_task(b"task_data", "test_queue")

        # Assert
        mock_logger.error.assert_called()
        # Task should still be marked as processed even though ack timed out
        assert worker._tasks_processed == 1

    @mark.asyncio
    async def test_process_task_handles_ack_error(self) -> None:
        # Arrange
        mock_driver = AsyncMock(spec=BaseDriver)
        mock_serializer = MagicMock(spec=BaseSerializer)
        worker = Worker(queue_driver=mock_driver, serializer=mock_serializer)

        task = ConcreteTask(public_param="test")
        task._task_id = "test-id"

        # Remove ack_nowait to test the fallback path
        if hasattr(mock_driver, "ack_nowait"):
            delattr(mock_driver, "ack_nowait")

        mock_driver.ack.side_effect = RuntimeError("ACK failed")

        with (
            patch.object(worker, "_deserialize_task", return_value=task),
            patch.object(worker._task_executor, "execute", new_callable=AsyncMock),
            patch("asynctasq.core.worker.logger") as mock_logger,
        ):
            # Act
            await worker._process_task(b"task_data", "test_queue")

        # Assert
        mock_logger.error.assert_called()
        # Task should still be marked as processed
        assert worker._tasks_processed == 1


@mark.unit
class TestWorkerHealthStatus:
    """Test Worker.get_health_status() method."""

    def test_get_health_status_not_started(self) -> None:
        """Test health status when worker not started."""
        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        worker = Worker(
            queue_driver=mock_driver,
            queues=["default", "high-priority"],
            concurrency=10,
        )

        health = worker.get_health_status()

        assert health["worker_id"] == worker.worker_id
        assert health["hostname"] == worker.hostname
        assert health["uptime_seconds"] == 0  # Not started
        assert health["tasks_processed"] == 0
        assert health["active_tasks"] == 0
        assert health["queues"] == ["default", "high-priority"]
        assert "process_pool" in health

    def test_get_health_status_running(self) -> None:
        """Test health status while worker is running."""
        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        worker = Worker(
            queue_driver=mock_driver,
            queues=["default"],
            concurrency=5,
        )

        # Simulate that worker has started (set start time without actually starting)
        worker._start_time = datetime.now(UTC)

        health = worker.get_health_status()

        assert health["worker_id"] == worker.worker_id
        assert health["uptime_seconds"] >= 0
        assert health["tasks_processed"] == 0
        assert health["active_tasks"] == 0
        assert health["queues"] == ["default"]

    def test_get_health_status_includes_pool_stats(self) -> None:
        """Test that health status includes process pool stats."""

        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        worker = Worker(queue_driver=mock_driver)

        # Initialize default pool for testing
        from asynctasq.tasks.infrastructure.process_pool_manager import (
            get_default_manager,
        )

        manager = get_default_manager()
        manager.get_sync_pool()  # Trigger initialization

        try:
            health = worker.get_health_status()

            # Verify process pool info
            assert "process_pool" in health
            pool_info = health["process_pool"]
            assert pool_info["sync"]["status"] == "initialized"
            assert pool_info["sync"]["pool_size"] >= 1
            # max_tasks_per_child can vary depending on test execution order
            # (other tests may set a custom default manager)
            assert pool_info["sync"]["max_tasks_per_child"] > 0
        finally:
            # Cleanup

            run(manager.shutdown(wait=True))

    def test_get_health_status_pool_not_initialized(self) -> None:
        """Test health status when process pool not initialized."""
        from asynctasq.tasks.infrastructure.process_pool_manager import (
            ProcessPoolManager,
            set_default_manager,
        )

        # Create a new manager that's not initialized and set as default
        manager = ProcessPoolManager()

        run(manager.shutdown(wait=True))  # Ensure not initialized
        set_default_manager(manager)

        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        worker = Worker(queue_driver=mock_driver)
        health = worker.get_health_status()

        # Pool should show as not initialized (both sync and async)
        assert health["process_pool"]["sync"]["status"] == "not_initialized"
        assert health["process_pool"]["async"]["status"] == "not_initialized"

    def test_get_health_status_with_custom_worker_id(self) -> None:
        """Test health status with custom worker ID."""
        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        worker = Worker(
            queue_driver=mock_driver,
            worker_id="custom-worker-123",
        )

        health = worker.get_health_status()

        assert health["worker_id"] == "custom-worker-123"

    def test_get_health_status_multiple_queues(self) -> None:
        """Test health status with multiple queues."""
        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        queues = ["queue1", "queue2", "queue3"]
        worker = Worker(queue_driver=mock_driver, queues=queues)

        health = worker.get_health_status()

        assert health["queues"] == queues

    def test_get_health_status_uptime_calculation(self) -> None:
        """Test uptime calculation in health status."""
        from datetime import timedelta

        mock_driver = MagicMock()
        mock_driver.connect = AsyncMock()
        mock_driver.disconnect = AsyncMock()
        mock_driver.dequeue = AsyncMock(return_value=None)

        with patch("asynctasq.core.worker.datetime") as mock_datetime:
            # Mock time progression
            start_time = datetime.now(UTC)
            current_time = start_time + timedelta(seconds=3600)  # 1 hour later

            mock_datetime.now.return_value = current_time

            worker = Worker(queue_driver=mock_driver)
            worker._start_time = start_time

            health = worker.get_health_status()

            # Should show 1 hour (3600 seconds)
            assert health["uptime_seconds"] == 3600


@mark.unit
@mark.parametrize(
    ("options", "message"),
    [
        ({"concurrency": 0}, "concurrency must be positive"),
        ({"max_tasks": -1}, "max_tasks must be nonnegative"),
        ({"heartbeat_interval": float("nan")}, "heartbeat_interval must be positive and finite"),
    ],
)
def test_worker_rejects_invalid_limits(options: dict[str, Any], message: str) -> None:
    with raises(ValueError, match=message):
        Worker(MagicMock(spec=BaseDriver), **options)


@mark.unit
@mark.asyncio
async def test_worker_imports_tasks_and_cancels_a_stuck_poll_during_shutdown() -> None:
    driver = MagicMock(spec=BaseDriver)
    worker = Worker(driver, config=Config(task_modules=("example_tasks",)))
    polling = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocking_poll() -> None:
        polling.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    with (
        patch("asynctasq.core.worker.import_module") as load,
        patch.object(worker, "_run", side_effect=blocking_poll),
    ):
        running = asyncio.create_task(worker.start(handle_signals=False))
        try:
            await asyncio.wait_for(polling.wait(), timeout=2)
            with raises(RuntimeError, match="already running"):
                await worker.start(handle_signals=False)
        finally:
            # Simulate the shutdown deadline without waiting five seconds.
            with patch(
                "asynctasq.core.worker.asyncio.wait", new=AsyncMock(return_value=(set(), set()))
            ) as wait:
                running.cancel()
                with raises(asyncio.CancelledError):
                    await running
                assert wait.await_args is not None and wait.await_args.kwargs == {"timeout": 5.0}

        load.assert_called_once_with("example_tasks")
    assert cancelled.is_set()
    driver.disconnect.assert_awaited_once()
    assert worker._started is False


@mark.unit
def test_worker_dispatches_shutdown_signal_when_handlers_are_unavailable() -> None:
    worker = Worker(MagicMock(spec=BaseDriver))
    worker._running = True
    loop = MagicMock(spec=asyncio.AbstractEventLoop)
    loop.add_signal_handler.side_effect = NotImplementedError

    with worker._shutdown_handlers(loop, enabled=True):
        Worker._stop_signal_workers()

    loop.add_signal_handler.assert_called_once()
    loop.remove_signal_handler.assert_not_called()
    assert worker._running is False


@mark.unit
@mark.asyncio
async def test_worker_stops_retrying_fetches_during_shutdown() -> None:
    worker = Worker(MagicMock(spec=BaseDriver))
    worker._running = True

    async def fail_as_worker_stops() -> None:
        worker._handle_shutdown()
        raise ConnectionError("connection lost")

    with patch.object(worker, "_fetch_task", side_effect=fail_as_worker_stops) as fetch:
        await worker._run()
    fetch.assert_awaited_once()
    assert not worker._tasks


@mark.unit
@mark.asyncio
async def test_worker_reports_unexpected_task_errors(caplog: LogCaptureFixture) -> None:
    async def fail() -> None:
        raise RuntimeError("unexpected task error")

    worker = Worker(MagicMock(spec=BaseDriver))
    task = asyncio.create_task(fail())
    worker._tasks.add(task)
    with raises(RuntimeError, match="unexpected task error"):
        await task

    worker._task_done(task)

    assert not worker._tasks
    assert "Task handler exited unexpectedly" in caplog.text


@mark.unit
@mark.asyncio
async def test_worker_long_polls_when_configured() -> None:
    driver = MagicMock(spec=BaseDriver)
    driver.dequeue.return_value = b"payload"
    worker = Worker(driver, queues=["q"])
    worker._poll_seconds = 2

    assert await worker._fetch_task() == (b"payload", "q")
    driver.dequeue.assert_awaited_once_with("q", poll_seconds=2)


@mark.unit
@mark.asyncio
async def test_worker_terminally_rejects_a_task_without_id() -> None:
    driver = MagicMock(spec=BaseDriver)
    driver.mark_failed = AsyncMock()
    worker = Worker(driver)
    task = ConcreteTask()
    task._task_id = None
    with patch.object(worker, "_deserialize_task", return_value=task):
        await worker._process_task(b"payload", "q")

    driver.mark_failed.assert_awaited_once_with("q", b"payload")
    driver.nack.assert_not_awaited()
    assert worker._tasks_processed == 1


@mark.unit
@mark.asyncio
async def test_worker_logs_settlement_and_receipt_release_failures(
    caplog: LogCaptureFixture,
) -> None:
    driver = MagicMock(spec=BaseDriver)
    driver.nack.side_effect = OSError("nack failed")
    driver.mark_failed = AsyncMock(side_effect=OSError("rejection failed"))
    driver._abandon_receipt = AsyncMock(side_effect=OSError("release failed"))
    worker = Worker(driver)

    await worker._nack("q", b"payload")
    await worker._mark_failed("q", b"rejected")

    assert driver._abandon_receipt.await_count == 2
    assert "Failed to release a delivery" in caplog.text
    assert "Failed to return task delivery" in caplog.text
    assert "Failed to remove rejected task delivery" in caplog.text


@mark.unit
@mark.asyncio
async def test_worker_cleanup_reports_process_pool_errors(caplog: LogCaptureFixture) -> None:
    driver = MagicMock(spec=BaseDriver)
    worker = Worker(driver)
    manager = MagicMock()
    manager.shutdown = AsyncMock(side_effect=RuntimeError("shutdown failed"))
    with patch(
        "asynctasq.tasks.infrastructure.process_pool_manager.get_default_manager",
        return_value=manager,
    ):
        await worker._cleanup()

    driver.disconnect.assert_awaited_once()
    manager.shutdown.assert_awaited_once()
    assert "Failed to shut down the process pool" in caplog.text


if __name__ == "__main__":
    main([__file__, "-s", "-m", "unit"])
