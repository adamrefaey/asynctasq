"""Unit tests for SyncProcessTask class."""

import asyncio
import os
from pathlib import Path
from sys import modules

from pydantic import SecretStr
import pytest
from pytest import main

from asynctasq.config import DEFAULT_MAX_TASK_PAYLOAD_BYTES, Config
from asynctasq.tasks import SyncProcessTask
from asynctasq.tasks.infrastructure.process_pool_manager import ProcessPoolManager
from asynctasq.tasks.services.serializer import TaskSerializer
from asynctasq.utils.loop import run

from .shared_tasks import SharedSyncFactorialTask


@pytest.fixture
def manager(reset_default_manager) -> ProcessPoolManager:
    """Create ProcessPoolManager instance with test configuration.

    Note: This uses the reset_default_manager fixture to ensure proper cleanup.
    """
    # Configure the reset_default_manager fixture with test settings
    reset_default_manager.sync_max_workers = 4
    reset_default_manager.async_max_workers = 4
    return reset_default_manager


class GetPIDTask(SyncProcessTask):
    """Test task that returns the process ID."""

    def execute(self) -> int:
        """Return the current process ID."""
        return os.getpid()


class RaiseExceptionTask(SyncProcessTask):
    """Test task that raises an exception."""

    def execute(self) -> None:
        """Raise a test exception."""
        raise ValueError("Test exception from subprocess")


class AttributeTask(SyncProcessTask):
    """Test task that verifies attribute passing to subprocess."""

    a: int
    b: str
    c: list[int]

    def execute(self) -> dict:
        """Return all attributes as dict."""
        return {"a": self.a, "b": self.b, "c": self.c}


class NotImplementedTask(SyncProcessTask):
    """Test task that doesn't implement handle()."""

    pass  # Intentionally not implementing handle()


class ConfiguredPayloadTask(SyncProcessTask):
    payload: bytes
    module_name: str

    def execute(self) -> tuple[int, bool]:
        return len(self.payload), self.module_name in modules


@pytest.mark.asyncio
async def test_process_task_uses_configured_application_modules_and_accepts_large_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager: ProcessPoolManager
) -> None:
    module_name = "asynctasq_process_test_application"
    (tmp_path / f"{module_name}.py").write_text("loaded = True\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    payload_size = DEFAULT_MAX_TASK_PAYLOAD_BYTES + 1
    codec = TaskSerializer(
        config=Config(
            task_modules=(module_name,),
            task_signing_key=SecretStr("ab" * 32),
            max_task_payload_bytes=payload_size + 1024,
        )
    )
    task = ConfiguredPayloadTask(payload=b"x" * payload_size, module_name=module_name)
    task._task_id = "process-payload"
    message = codec.serialize(task, queue_name="compute")
    restored = await codec.deserialize(message, queue_name="compute")

    try:
        assert await restored.run() == (payload_size, True)
    finally:
        await manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_process_task_basic_execution():
    """Test SyncProcessTask executes successfully and returns correct result."""
    # Arrange
    task = SharedSyncFactorialTask(n=5)

    # Act
    result = await task.run()

    # Assert
    assert result == 120  # 5! = 120


@pytest.mark.asyncio
async def test_process_task_isolation():
    """Verify each task runs in separate process (not main process)."""
    # Arrange
    task = GetPIDTask()
    main_pid = os.getpid()

    # Act
    task_pid = await task.run()

    # Assert - task should run in different process
    assert task_pid != main_pid
    assert isinstance(task_pid, int)
    assert task_pid > 0


@pytest.mark.asyncio
async def test_process_task_multiple_executions():
    """Test multiple tasks execute correctly and independently."""
    # Arrange
    tasks = [SharedSyncFactorialTask(n=i) for i in range(3, 8)]

    # Act
    results = await asyncio.gather(*[task.run() for task in tasks])

    # Assert - verify all factorials computed correctly
    expected = [6, 24, 120, 720, 5040]  # 3!, 4!, 5!, 6!, 7!
    assert results == expected


@pytest.mark.asyncio
async def test_process_task_exception_propagation():
    """Test exceptions in subprocess are propagated to main process."""
    # Arrange
    task = RaiseExceptionTask()

    # Act & Assert - exception should propagate
    with pytest.raises(ValueError, match="Test exception from subprocess"):
        await task.run()


@pytest.mark.asyncio
async def test_process_pool_initialization(manager: ProcessPoolManager):
    """Test explicit pool initialization with custom parameters."""
    # Arrange - shutdown any existing pool
    await manager.shutdown(wait=True)

    # Act - create manager with custom parameters and initialize
    test_manager = ProcessPoolManager(sync_max_workers=2, sync_max_tasks_per_child=10)
    test_manager.get_sync_pool()  # Trigger initialization

    # Assert - pool should be initialized
    assert test_manager.is_initialized()
    stats = test_manager.get_stats()
    assert stats["sync"]["pool_size"] == 2
    assert stats["sync"]["max_tasks_per_child"] == 10

    # Cleanup
    await test_manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_process_pool_auto_initialization(manager: ProcessPoolManager):
    """Test pool is auto-initialized on first use if not explicitly initialized."""
    # Arrange - ensure pool not initialized
    await manager.shutdown(wait=True)
    assert not manager.is_initialized()

    # Act - execute task without explicit initialization (manager is already set as default)
    task = SharedSyncFactorialTask(n=4)
    result = await task.run()

    # Assert - pool should be auto-initialized and task should execute
    assert manager.is_initialized()
    assert result == 24  # 4! = 24

    # Cleanup
    await manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_process_pool_reinitialization_warning(caplog, manager: ProcessPoolManager):
    """Test warning logged if pool already initialized."""
    # Arrange - ensure pool is initialized
    await manager.shutdown(wait=True)
    test_manager = ProcessPoolManager(sync_max_workers=2)
    test_manager.get_sync_pool()  # First initialization

    # Act - try to initialize again
    await test_manager.initialize()  # Second initialization attempt

    # Assert - warning should be logged, pool size unchanged
    assert "already initialized" in caplog.text.lower() or "skip" in caplog.text.lower()
    stats = test_manager.get_stats()
    assert stats["sync"]["pool_size"] == 2  # Original size preserved

    # Cleanup
    await test_manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_process_pool_shutdown(manager: ProcessPoolManager):
    """Test pool shutdown properly cleans up resources."""
    # Arrange - initialize pool
    manager.get_sync_pool()  # Initialize
    assert manager.is_initialized()

    # Act - shutdown pool
    await manager.shutdown(wait=True)

    # Assert - pool should be cleaned up
    assert not manager.is_initialized()
    stats = manager.get_stats()
    assert stats["sync"]["status"] == "not_initialized"


@pytest.mark.asyncio
async def test_process_pool_shutdown_when_not_initialized(manager: ProcessPoolManager):
    """Test shutdown is safe when pool not initialized."""
    # Arrange - ensure pool not initialized
    await manager.shutdown(wait=True)

    # Act & Assert - should not raise exception
    await manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_process_task_with_large_computation():
    """Test SyncProcessTask handles larger computation correctly."""
    # Arrange - larger factorial
    task = SharedSyncFactorialTask(n=10)

    # Act
    result = await task.run()

    # Assert
    assert result == 3628800  # 10!


@pytest.mark.asyncio
async def test_process_task_concurrent_execution():
    """Test multiple SyncProcessTasks can execute concurrently."""
    # Arrange - create multiple tasks
    tasks = [SharedSyncFactorialTask(n=i) for i in [5, 6, 7, 8]]

    # Act - execute concurrently
    start = asyncio.get_running_loop().time()
    results = await asyncio.gather(*[task.run() for task in tasks])
    elapsed = asyncio.get_running_loop().time() - start

    # Assert - all results correct
    expected = [120, 720, 5040, 40320]
    assert results == expected

    # Performance check - concurrent execution should be faster than sequential
    # (This is a weak check - mainly verifies concurrency works)
    assert elapsed < 10.0  # Should complete in reasonable time


@pytest.mark.asyncio
async def test_process_task_attributes_passed_to_subprocess():
    """Test task attributes are correctly passed to subprocess."""
    # Arrange
    task = AttributeTask(a=1, b="test", c=[1, 2, 3])

    # Act
    result = await task.run()

    # Assert - attributes should be available in subprocess
    assert result == {"a": 1, "b": "test", "c": [1, 2, 3]}


# Cleanup fixture to ensure pool is shutdown after all tests
@pytest.fixture(scope="module", autouse=True)
def cleanup_process_pool():
    """Ensure process pool is shutdown after all tests."""
    yield
    # Cleanup after all tests in module
    manager = ProcessPoolManager()

    run(manager.shutdown(wait=True))


if __name__ == "__main__":
    main([__file__, "-s", "-m", "unit"])
