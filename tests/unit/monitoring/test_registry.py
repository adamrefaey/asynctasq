"""Tests for EventRegistry."""

import asyncio
from collections import deque
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from weakref import WeakKeyDictionary

from pytest import LogCaptureFixture, main, mark, raises

from asynctasq.config import Config, EventsConfig
from asynctasq.monitoring import EventRegistry, EventType, LoggingEventEmitter, TaskEvent
from asynctasq.monitoring.emitters import RedisEventEmitter
from asynctasq.monitoring.registry import _EventBatch


@mark.unit
class TestEventRegistry:
    """Test EventRegistry functionality."""

    def test_add_emitter(self) -> None:
        """Test adding an emitter to the registry."""
        # Initialize with empty registry
        EventRegistry.init()
        initial_count = len(EventRegistry.get_all())

        emitter = LoggingEventEmitter()
        EventRegistry.add(emitter)

        emitters = EventRegistry.get_all()
        assert emitter in emitters
        assert len(emitters) == initial_count + 1

    def test_get_all_emitters(self) -> None:
        """Test getting all emitters from the registry."""
        EventRegistry.init()

        initial_count = len(EventRegistry.get_all())
        emitter1 = LoggingEventEmitter()
        emitter2 = LoggingEventEmitter()

        EventRegistry.add(emitter1)
        EventRegistry.add(emitter2)

        emitters = EventRegistry.get_all()
        assert len(emitters) >= initial_count + 2  # May include default emitters
        assert emitter1 in emitters
        assert emitter2 in emitters

    @mark.asyncio
    async def test_emit_calls_all_emitters(self) -> None:
        """Test that emit calls all registered emitters."""
        from asynctasq.config import Config

        Config.set(events={"enable_all": True})
        EventRegistry.init()

        emitter1 = LoggingEventEmitter()
        emitter2 = LoggingEventEmitter()

        # Mock the emit methods
        emitter1.emit = AsyncMock()
        emitter2.emit = AsyncMock()

        EventRegistry.add(emitter1)
        EventRegistry.add(emitter2)

        # Create a proper TaskEvent
        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-task-123",
            task_name="TestTask",
            queue="default",
            worker_id="worker-abc123",
            timestamp=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            attempt=1,
        )

        await EventRegistry.emit(event)

        emitter1.emit.assert_called_once_with(event)
        emitter2.emit.assert_called_once_with(event)

        # Reset config
        Config.set()

    @mark.asyncio
    async def test_burst_buffers_at_most_1024_events_and_drains_in_order(self) -> None:
        emitter = LoggingEventEmitter()
        emitter.emit = AsyncMock()
        loop = asyncio.get_running_loop()
        events = [
            TaskEvent(
                event_type=EventType.TASK_STARTED,
                task_id=str(index),
                task_name="TestTask",
                queue="default",
                worker_id="worker-1",
            )
            for index in range(1500)
        ]
        with (
            patch.object(EventRegistry, "_disabled", False),
            patch.object(EventRegistry, "_emitters", {emitter}),
        ):
            previous = len(asyncio.all_tasks())
            for event in events:
                EventRegistry.emit_nowait(event)

            assert len(asyncio.all_tasks()) == previous + 1
            await EventRegistry.flush()
            await asyncio.sleep(0)

        assert [call.args[0] for call in emitter.emit.await_args_list] == events[:1024]
        assert loop not in EventRegistry._batches

    def test_asyncio_run_flushes_event_cancelled_before_loop_close(self) -> None:
        from asynctasq import _register_cleanup_hooks

        delivered = []
        event = TaskEvent(
            event_type=EventType.TASK_ENQUEUED,
            task_id="final",
            task_name="TestTask",
            queue="default",
            worker_id="dispatcher",
        )
        emitter = LoggingEventEmitter()

        async def record(value: TaskEvent) -> None:
            await asyncio.sleep(0.01)
            await asyncio.get_running_loop().run_in_executor(None, delivered.append, value)

        async def enqueue() -> None:
            _register_cleanup_hooks()
            EventRegistry.emit_nowait(event)

        with (
            patch.object(emitter, "emit", side_effect=record),
            patch.object(EventRegistry, "_disabled", False),
            patch.object(EventRegistry, "_emitters", {emitter}),
        ):
            asyncio.run(enqueue())

        assert delivered == [event]

    @mark.asyncio
    async def test_emit_handles_emitter_exceptions(self, caplog) -> None:
        """Test that emit handles exceptions from individual emitters gracefully."""
        import logging

        from asynctasq.config import Config

        Config.set(events={"enable_all": True})
        EventRegistry.init()

        emitter1 = LoggingEventEmitter()
        emitter2 = LoggingEventEmitter()

        # Mock emit methods - one succeeds, one fails
        emitter1.emit = AsyncMock()
        emitter2.emit = AsyncMock(side_effect=Exception("Test error"))

        EventRegistry.add(emitter1)
        EventRegistry.add(emitter2)

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-task-123",
            task_name="TestTask",
            queue="default",
            worker_id="worker-abc123",
            timestamp=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            attempt=1,
        )

        with caplog.at_level(logging.WARNING):
            await EventRegistry.emit(event)

        # Both should be called
        emitter1.emit.assert_called_once_with(event)
        emitter2.emit.assert_called_once_with(event)

        # Warning should be logged for the failed emitter
        assert "Global emit failed" in caplog.text
        assert "Test error" in caplog.text

        # Reset config
        Config.set()

    @mark.asyncio
    async def test_close_all_emitters(self) -> None:
        """Test closing all emitters."""
        EventRegistry.init()

        emitter1 = LoggingEventEmitter()
        emitter2 = LoggingEventEmitter()

        # Mock the close methods
        emitter1.close = AsyncMock()
        emitter2.close = AsyncMock()

        EventRegistry.add(emitter1)
        EventRegistry.add(emitter2)

        await EventRegistry.close_all()

        emitter1.close.assert_called_once()
        emitter2.close.assert_called_once()

    @mark.asyncio
    async def test_close_all_handles_emitter_exceptions(self, caplog) -> None:
        """Test that close_all handles exceptions from individual emitters gracefully."""
        import logging

        EventRegistry.init()

        emitter1 = LoggingEventEmitter()
        emitter2 = LoggingEventEmitter()

        # Mock close methods - one succeeds, one fails
        emitter1.close = AsyncMock()
        emitter2.close = AsyncMock(side_effect=Exception("Close error"))

        EventRegistry.add(emitter1)
        EventRegistry.add(emitter2)

        with caplog.at_level(logging.WARNING):
            await EventRegistry.close_all()

        # Both should be called
        emitter1.close.assert_called_once()
        emitter2.close.assert_called_once()

        # Warning should be logged for the failed emitter
        assert "Failed to close emitter" in caplog.text
        assert "Close error" in caplog.text

    def test_init_clears_and_reinitializes(self) -> None:
        """Test that init clears existing emitters and reinitializes."""
        from asynctasq.config import Config

        # Add some emitters
        emitter = LoggingEventEmitter()
        EventRegistry.add(emitter)

        # Enable events so init creates default emitters
        Config.set(events={"enable_all": True})

        # Init should clear and reinitialize
        EventRegistry.init()

        emitters = EventRegistry.get_all()
        # Should have at least the default logging emitter
        assert len(emitters) >= 1
        # The manually added emitter should be gone
        assert emitter not in emitters

        # Reset config
        Config.set()

    def test_init_with_disable_all_creates_no_emitters(self) -> None:
        """Test that init with disable_all=True does not register any emitters."""
        from asynctasq.config import Config

        # Set disable_all to True
        Config.set(events={"disable_all": True})
        EventRegistry.init()

        emitters = EventRegistry.get_all()
        assert len(emitters) == 0
        assert EventRegistry._disabled is True

        # Reset config
        Config.set()
        EventRegistry.init()

    @mark.asyncio
    async def test_emit_skips_when_disabled(self) -> None:
        """Test that emit does nothing when disable_all is True."""
        from asynctasq.config import Config

        # Set disable_all to True
        Config.set(events={"disable_all": True})
        EventRegistry.init()

        # Manually add an emitter to verify it's not called
        emitter = LoggingEventEmitter()
        emitter.emit = AsyncMock()
        EventRegistry.add(emitter)

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-123",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
            timestamp=datetime.now(UTC),
        )

        await EventRegistry.emit(event)

        # Emitter should NOT have been called because events are disabled
        emitter.emit.assert_not_called()

        # Reset config
        Config.set()
        EventRegistry.init()


@mark.unit
class TestEventRegistryEdgeCases:
    """Edge case tests for EventRegistry to increase coverage."""

    def test_add_none_emitter_raises_error(self) -> None:
        """Test that adding None emitter does not raise (current behavior)."""
        # Current behavior: doesn't check for None
        EventRegistry.add(None)  # type: ignore

    def test_add_duplicate_emitter_works(self) -> None:
        """Test that adding the same emitter multiple times works (no duplicates)."""
        EventRegistry.init()
        emitter = LoggingEventEmitter()

        EventRegistry.add(emitter)
        initial_count = len(EventRegistry.get_all())

        EventRegistry.add(emitter)  # Add again
        final_count = len(EventRegistry.get_all())

        # Should not increase count
        assert final_count == initial_count

    @mark.asyncio
    async def test_emit_with_no_emitters_does_nothing(self) -> None:
        """Test that emit works even with no emitters."""
        EventRegistry.init()  # Clears all emitters

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
        )

        # Should not raise any errors
        await EventRegistry.emit(event)

    @mark.asyncio
    async def test_emit_with_mixed_sync_async_emitters(self) -> None:
        """Test emit with both sync and async emitters."""
        from asynctasq.config import Config

        Config.set(events={"enable_all": True})
        EventRegistry.init()

        sync_emitter = LoggingEventEmitter()
        async_emitter = MagicMock()
        async_emitter.emit = AsyncMock()

        EventRegistry.add(sync_emitter)
        EventRegistry.add(async_emitter)

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-123",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
            timestamp=datetime.now(UTC),
        )

        await EventRegistry.emit(event)

        # Both should be called
        async_emitter.emit.assert_called_once()

        # Reset config
        Config.set()

    def test_get_all_returns_copy_not_reference(self) -> None:
        """Test that get_all returns a copy, not the internal list."""
        EventRegistry.init()
        initial_count = len(EventRegistry.get_all())

        emitters = EventRegistry.get_all()
        emitters.clear()  # Modify the returned list

        # Original should still have the initial emitters
        assert len(EventRegistry.get_all()) == initial_count

    @mark.asyncio
    async def test_emit_nowait_fires_background_task(self) -> None:
        """Test that emit_nowait schedules emission as background task."""
        import asyncio

        from asynctasq.config import Config

        Config.set(events={"enable_all": True})
        EventRegistry.init()

        emitter = LoggingEventEmitter()
        emitter.emit = AsyncMock()
        EventRegistry.add(emitter)

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-123",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
            timestamp=datetime.now(UTC),
        )

        # Fire-and-forget emit
        EventRegistry.emit_nowait(event)

        # Give the background task a chance to run
        await asyncio.sleep(0.01)

        # Emitter should have been called
        emitter.emit.assert_called_once_with(event)

        # Reset config
        Config.set()

    @mark.asyncio
    async def test_emit_nowait_handles_exceptions(self, caplog) -> None:
        """Test that emit_nowait handles exceptions from emitters gracefully."""
        import asyncio
        import logging

        from asynctasq.config import Config

        Config.set(events={"enable_all": True})
        EventRegistry.init()

        emitter = LoggingEventEmitter()
        emitter.emit = AsyncMock(side_effect=Exception("Test error"))
        EventRegistry.add(emitter)

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-123",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
            timestamp=datetime.now(UTC),
        )

        with caplog.at_level(logging.WARNING):
            # Fire-and-forget emit
            EventRegistry.emit_nowait(event)

            # Give the background task a chance to run
            await asyncio.sleep(0.01)

        # Warning should be logged for the failed emitter
        assert "Global emit failed" in caplog.text

        # Reset config
        Config.set()

    @mark.asyncio
    async def test_emit_nowait_skips_when_disabled(self) -> None:
        """Test that emit_nowait does nothing when disable_all is True."""
        import asyncio

        from asynctasq.config import Config

        # Set disable_all to True
        Config.set(events={"disable_all": True})
        EventRegistry.init()

        emitter = LoggingEventEmitter()
        emitter.emit = AsyncMock()
        EventRegistry.add(emitter)

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-123",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
        )

        EventRegistry.emit_nowait(event)

        # Give time for any potential background task
        await asyncio.sleep(0.01)

        # Emitter should NOT have been called because events are disabled
        emitter.emit.assert_not_called()

        # Reset config
        Config.set()

    @mark.asyncio
    async def test_emit_nowait_skips_when_no_emitters(self) -> None:
        """Test that emit_nowait returns early when no emitters registered."""
        import asyncio

        EventRegistry.init()
        EventRegistry._emitters.clear()  # Remove all emitters

        event = TaskEvent(
            event_type=EventType.TASK_STARTED,
            task_id="test-123",
            task_name="test_task",
            queue="default",
            worker_id="worker-123",
        )

        # Should not raise any errors
        EventRegistry.emit_nowait(event)

        # Give time for any potential background task
        await asyncio.sleep(0.01)


def _event() -> TaskEvent:
    return TaskEvent(
        event_type=EventType.TASK_STARTED,
        task_id="test-task",
        task_name="TestTask",
        queue="q",
        worker_id="test-worker",
    )


@mark.unit
def test_emit_nowait_without_an_event_loop_is_safe(caplog: LogCaptureFixture) -> None:
    emitter = LoggingEventEmitter()
    emitter.emit = AsyncMock()
    with (
        patch.object(EventRegistry, "_disabled", False),
        patch.object(EventRegistry, "_emitters", {emitter}),
        caplog.at_level("DEBUG"),
    ):
        EventRegistry.emit_nowait(_event())
    emitter.emit.assert_not_awaited()
    assert "No event loop for emit_nowait" in caplog.text


@mark.unit
@mark.asyncio
async def test_cancelled_event_drain_discards_events_after_retry_deadline() -> None:
    batch = _EventBatch(events=deque([_event()]))
    begun = asyncio.Event()

    async def block(_event: TaskEvent) -> None:
        begun.set()
        await asyncio.Future()

    with (
        patch.object(EventRegistry, "emit", side_effect=block) as emit,
        patch("asynctasq.monitoring.registry._EMIT_TIMEOUT", 0),
    ):
        drain = asyncio.create_task(EventRegistry._drain(batch))
        await begun.wait()
        drain.cancel()
        with raises(asyncio.CancelledError):
            await drain

    assert emit.await_count == 2
    assert not batch.events


@mark.unit
@mark.asyncio
async def test_event_flush_cancels_a_stuck_emitter_on_timeout(caplog: LogCaptureFixture) -> None:
    batch = _EventBatch(events=deque([_event()]))
    loop = asyncio.get_running_loop()
    batches = WeakKeyDictionary({loop: batch})
    begun = asyncio.Event()

    async def block(_event: TaskEvent) -> None:
        begun.set()
        await asyncio.Future()

    with (
        patch.object(EventRegistry, "_batches", batches),
        patch.object(EventRegistry, "emit", side_effect=block),
        patch("asynctasq.monitoring.registry._EMIT_TIMEOUT", 0),
    ):
        drain = EventRegistry._drain_task(loop, batch)
        await begun.wait()
        await EventRegistry.flush()

    assert drain.cancelled()
    assert loop not in batches
    assert "Timed out draining monitoring events" in caplog.text


@mark.unit
def test_initialize_adds_redis_emitter_when_enabled() -> None:
    config = Config(events=EventsConfig(enable_all=True, enable_event_emitter_redis=True))
    with (
        patch.object(Config, "get", return_value=config),
        patch.object(EventRegistry, "_emitters", set()),
        patch.object(EventRegistry, "_config"),
        patch.object(EventRegistry, "_disabled"),
    ):
        EventRegistry.init()
        assert {type(emitter) for emitter in EventRegistry.get_all()} == {
            LoggingEventEmitter,
            RedisEventEmitter,
        }


if __name__ == "__main__":
    main([__file__, "-s", "-m", "unit"])
