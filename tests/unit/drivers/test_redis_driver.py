"""Unit tests for RedisDriver.

Testing Strategy:
- pytest 9.0.1 with asyncio_mode="auto" (no decorators needed)
- AAA pattern (Arrange, Act, Assert)
- Use mocks to test RedisDriver without requiring real Redis
- Test all methods, edge cases, and error conditions
- Achieve >90% code coverage
"""

from inspect import isawaitable
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from pytest import main, mark
from redis.exceptions import NoScriptError

from asynctasq.drivers._redis_leases import CLAIM, SCHEDULE, entry_body
from asynctasq.drivers.redis_driver import RedisDriver, _script_digest, maybe_await


@mark.unit
class TestMaybeAwait:
    """Test maybe_await helper function."""

    @mark.asyncio
    async def test_maybe_await_with_awaitable(self) -> None:
        """Test maybe_await with an awaitable object."""

        # Arrange
        async def async_func() -> str:
            return "result"

        result = async_func()

        # Act
        value = await maybe_await(result)

        # Assert
        assert value == "result"
        assert isawaitable(result)  # Original is still awaitable

    @mark.asyncio
    async def test_maybe_await_with_non_awaitable(self) -> None:
        """Test maybe_await with a non-awaitable object."""
        # Arrange
        non_awaitable = "not awaitable"

        # Act
        value = await maybe_await(non_awaitable)

        # Assert
        assert value == "not awaitable"

    @mark.asyncio
    async def test_maybe_await_with_coroutine(self) -> None:
        """Test maybe_await with a coroutine."""

        # Arrange
        async def coro() -> int:
            return 42

        coro_obj = coro()

        # Act
        value = await maybe_await(coro_obj)

        # Assert
        assert value == 42

    @mark.asyncio
    async def test_maybe_await_with_none(self) -> None:
        """Test maybe_await with None."""
        # Act
        value = await maybe_await(None)

        # Assert
        assert value is None


@mark.unit
class TestRedisDriverInitialization:
    """Test RedisDriver initialization and connection lifecycle."""

    def test_driver_initializes_with_defaults(self) -> None:
        """Test driver initializes with default values."""
        # Act
        driver = RedisDriver()

        # Assert
        assert driver.url == "redis://localhost:6379"
        assert driver.password is None
        assert driver.db == 0
        assert driver.max_connections == 100
        assert driver.client is None

    def test_driver_initializes_with_custom_values(self) -> None:
        """Test driver initializes with custom values."""
        # Act
        driver = RedisDriver(
            url="redis://custom:6379",
            password="secret",
            db=5,
            max_connections=20,
        )

        # Assert
        assert driver.url == "redis://custom:6379"
        assert driver.password == "secret"
        assert driver.db == 5
        assert driver.max_connections == 20
        assert driver.client is None

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_connect_creates_redis_client(self, mock_redis_class: MagicMock) -> None:
        """Test connect creates Redis client with correct parameters."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver(url="redis://test:6379", password="pass", db=2, max_connections=15)

        with patch("asynctasq.drivers.redis_driver.BlockingConnectionPool") as pool_class:
            await driver.connect()

        pool_class.from_url.assert_called_once_with(
            "redis://test:6379",
            password="pass",
            db=2,
            decode_responses=False,
            max_connections=15,
            timeout=None,
            protocol=3,
            socket_timeout=None,
            socket_connect_timeout=None,
        )
        mock_redis_class.from_pool.assert_called_once_with(pool_class.from_url.return_value)
        assert driver.client == mock_client

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_connect_is_idempotent(self, mock_redis_class: MagicMock) -> None:
        """Test multiple connect calls are safe."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()

        # Act
        await driver.connect()
        first_client = driver.client
        await driver.connect()  # Second call
        second_client = driver.client

        # Assert
        assert first_client is second_client
        mock_redis_class.from_pool.assert_called_once()  # Only called once

    @mark.asyncio
    async def test_disconnect_closes_client(self) -> None:
        """Test disconnect closes Redis client."""
        # Arrange
        mock_client = AsyncMock()
        driver = RedisDriver()
        driver.client = mock_client

        # Act
        await driver.disconnect()

        # Assert
        mock_client.aclose.assert_called_once()
        assert driver.client is None

    @mark.asyncio
    async def test_disconnect_is_idempotent(self) -> None:
        """Test multiple disconnect calls are safe."""
        # Arrange
        mock_client = AsyncMock()
        driver = RedisDriver()
        driver.client = mock_client

        # Act
        await driver.disconnect()
        await driver.disconnect()  # Second call

        # Assert
        assert driver.client is None
        mock_client.aclose.assert_called_once()  # Only called once

    @mark.asyncio
    async def test_disconnect_when_not_connected(self) -> None:
        """Test disconnect when client is None is safe."""
        # Arrange
        driver = RedisDriver()
        driver.client = None

        # Act & Assert - should not raise
        await driver.disconnect()
        assert driver.client is None


@mark.unit
class TestRedisDriverEnqueue:
    """Test task enqueueing functionality."""

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_enqueue_immediate_task(self, mock_redis_class: MagicMock) -> None:
        """Test enqueue immediate task (delay=0) uses LPUSH."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.lpush = AsyncMock(return_value=1)
        driver = RedisDriver()
        await driver.connect()

        # Act
        await driver.enqueue("default", b"task_data", delay_seconds=0)

        # Assert
        mock_client.lpush.assert_called_once_with("queue:default", b"task_data")

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_enqueue_delayed_task(self, mock_redis_class: MagicMock) -> None:
        """Delayed enqueue computes its deadline on the Redis server."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()

        # Act
        await driver.enqueue("default", b"delayed_task", delay_seconds=5)

        # Assert
        script, key_count, key, delay, entry = mock_client.evalsha.call_args.args
        assert (script, key_count, key, delay) == (
            _script_digest(SCHEDULE),
            1,
            "queue:default:delayed",
            5,
        )
        assert entry_body(entry) == b"delayed_task"

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_enqueue_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test enqueue automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.lpush = AsyncMock(return_value=1)
        driver = RedisDriver()

        # Act
        await driver.enqueue("default", b"task_data")

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        mock_client.lpush.assert_called_once()

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_enqueue_handles_awaitable_result(self, mock_redis_class: MagicMock) -> None:
        """Test enqueue handles awaitable Redis results."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client

        # Make lpush return a coroutine
        async def lpush_coro(*args: object, **kwargs: object) -> int:
            return 1

        mock_client.lpush = lpush_coro
        driver = RedisDriver()
        await driver.connect()

        # Act & Assert - should not raise
        await driver.enqueue("default", b"task_data")


@mark.unit
class TestRedisDriverDequeue:
    """Test task dequeuing functionality."""

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_script_falls_back_on_cache_miss(self, mock_redis_class: MagicMock) -> None:
        client = AsyncMock()
        client.evalsha.side_effect = [NoScriptError("missing"), b"second"]
        client.eval.return_value = b"first"
        mock_redis_class.from_pool.return_value = client
        driver = RedisDriver()

        assert await driver.dequeue("default") == b"first"
        assert await driver.dequeue("default") == b"second"

        client.eval.assert_awaited_once()
        assert client.eval.call_args.args[0] == CLAIM
        assert client.eval.call_args.args[1:] == client.evalsha.call_args_list[0].args[1:]

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_dequeue_claims_a_lease(self, mock_redis_class: MagicMock) -> None:
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = b"task_data"

        result = await RedisDriver().dequeue("default")

        assert result == b"task_data"
        assert mock_client.evalsha.call_args.args[:5] == (
            _script_digest(CLAIM),
            4,
            "queue:default",
            "queue:default:leased",
            "queue:default:leases",
        )

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_dequeue_returns_none_when_empty(self, mock_redis_class: MagicMock) -> None:
        """Test dequeue returns None when queue is empty."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = None
        driver = RedisDriver()
        await driver.connect()

        # Act
        result = await driver.dequeue("default", poll_seconds=0)

        # Assert
        assert result is None

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_dequeue_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test dequeue automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = None
        driver = RedisDriver()

        # Act
        await driver.dequeue("default", poll_seconds=0)

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert mock_client.evalsha.call_args.args[0] == _script_digest(CLAIM)

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_process_delayed_tasks_uses_one_bounded_operation(
        self, mock_redis_class: MagicMock
    ) -> None:
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = 2
        driver = RedisDriver()
        await driver.connect()

        assert await driver._process_delayed_tasks("default") == 2
        mock_client.evalsha.assert_awaited_once()
        assert mock_client.evalsha.call_args.args[1:] == (
            4,
            "queue:default",
            "queue:default:leased",
            "queue:default:leases",
            "queue:default:delayed",
            128,
        )

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_dequeue_processes_delayed_tasks_inline_when_not_registered(
        self, mock_redis_class: MagicMock
    ) -> None:
        """Test dequeue processes delayed tasks inline when background processor not active."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = None

        driver = RedisDriver()
        await driver.connect()
        # Note: NOT calling start_delayed_processor()

        # Act
        await driver.dequeue("default", poll_seconds=0)

        # Assert - the promotion script should be called (inline processing fallback)
        mock_client.evalsha.assert_awaited_once()
        assert mock_client.evalsha.call_args.args[:6] == (
            _script_digest(CLAIM),
            4,
            "queue:default",
            "queue:default:leased",
            "queue:default:leases",
            "queue:default:delayed",
        )

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_dequeue_skips_inline_processing_when_background_active(
        self, mock_redis_class: MagicMock
    ) -> None:
        """Test dequeue skips inline delayed task processing when background processor is active."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = None

        driver = RedisDriver()
        await driver.connect()
        driver.start_delayed_processor("default")  # Activate background processor

        # Act
        await driver.dequeue("default", poll_seconds=0)

        # Assert - the promotion script should NOT be called (background handles it)
        mock_client.evalsha.assert_awaited_once()
        assert mock_client.evalsha.call_args.args[:2] == (_script_digest(CLAIM), 3)

        # Cleanup
        await driver.disconnect()

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_process_delayed_tasks_reports_empty_batch(
        self, mock_redis_class: MagicMock
    ) -> None:
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.evalsha.return_value = 0
        driver = RedisDriver()
        await driver.connect()

        assert await driver._process_delayed_tasks("default") == 0

    @mark.parametrize(
        ("operation", "keep_completed_tasks", "keys", "options"),
        [
            ("ack", False, ("queue:default:processing", "queue:default:stats:completed"), ()),
            (
                "ack",
                True,
                (
                    "queue:default:processing",
                    "queue:default:stats:completed",
                    "queue:default:completed",
                ),
                (),
            ),
            ("nack", False, ("queue:default:processing", "queue:default"), ("LPUSH",)),
            ("mark_failed", False, ("queue:default:processing", "queue:default:stats:failed"), ()),
            ("retry_raw_task", False, ("queue:default:dead", "queue:default"), ("RPUSH",)),
        ],
    )
    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_settlement_connects_and_runs_one_script(
        self,
        mock_redis_class: MagicMock,
        operation: str,
        keep_completed_tasks: bool,
        keys: tuple[str, ...],
        options: tuple[str, ...],
    ) -> None:
        client = AsyncMock()
        mock_redis_class.from_pool.return_value = client
        driver = RedisDriver(keep_completed_tasks=keep_completed_tasks)

        await getattr(driver, operation)("default", b"task_data")

        mock_redis_class.from_pool.assert_called_once()
        client.evalsha.assert_awaited_once_with(ANY, len(keys), *keys, b"task_data", *options)


@mark.unit
class TestRedisDriverEdgeCases:
    """Test edge cases and error conditions."""

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_enqueue_with_negative_delay(self, mock_redis_class: MagicMock) -> None:
        """Test enqueue with negative delay is treated as immediate."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.lpush = AsyncMock(return_value=1)
        driver = RedisDriver()
        await driver.connect()

        # Act
        await driver.enqueue("default", b"task", delay_seconds=-1)

        # Assert - should use lpush (immediate), not zadd (delayed)
        mock_client.lpush.assert_called_once()
        mock_client.zadd.assert_not_called()

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_queue_size_empty_queue(self, mock_redis_class: MagicMock) -> None:
        """Test get_queue_size returns 0 for empty queue."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.llen = AsyncMock(return_value=0)
        driver = RedisDriver()
        await driver.connect()

        # Act
        size = await driver.get_queue_size(
            "default", include_delayed=False, include_in_flight=False
        )

        # Assert
        assert size == 0

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_operations_with_different_queue_names(self, mock_redis_class: MagicMock) -> None:
        """Test operations work with different queue names."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.lpush = AsyncMock(return_value=1)
        mock_client.evalsha.return_value = b"task"
        driver = RedisDriver()
        await driver.connect()

        # Act
        await driver.enqueue("queue1", b"task1")
        await driver.enqueue("queue2", b"task2")
        result1 = await driver.dequeue("queue1", poll_seconds=0)
        result2 = await driver.dequeue("queue2", poll_seconds=0)

        # Assert
        assert mock_client.lpush.call_count == 2
        assert "queue:queue1" in str(mock_client.lpush.call_args_list[0])
        assert "queue:queue2" in str(mock_client.lpush.call_args_list[1])
        assert result1 == b"task"
        assert result2 == b"task"


@mark.unit
class TestRedisDriverInspectionAndManagement:
    """Unit tests for metadata/management methods added to RedisDriver."""

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_queue_stats_returns_stats(self, mock_redis_class: MagicMock) -> None:
        # Arrange
        mock_client = AsyncMock()
        mock_client.pipeline = MagicMock()
        mock_client.pipeline.return_value.__aenter__.return_value.execute = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.pipeline.return_value.__aenter__.return_value.execute.return_value = [
            4,
            1,
            1,
            [b"10", b"3"],
        ]
        driver = RedisDriver()
        await driver.connect()

        # Act
        stats = await driver.get_queue_stats("default")

        # Assert
        assert stats["name"] == "default"
        assert stats["depth"] == 4
        assert stats["processing"] == 2
        assert stats["completed_total"] == 10
        assert stats["failed_total"] == 3

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_all_queue_names_scans_keys(self, mock_redis_class: MagicMock) -> None:
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        # Simulate scan returning queue keys in two pages
        mock_client.scan = AsyncMock(
            side_effect=[(1, [b"queue:alpha", b"queue:beta:processing"]), (0, [b"other:key"])]
        )
        driver = RedisDriver()
        await driver.connect()

        # Act
        names = await driver.get_all_queue_names()

        # Assert
        assert sorted(names) == ["alpha", "beta"]

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_global_stats_sums_counters(self, mock_redis_class: MagicMock) -> None:
        # Arrange
        mock_client = AsyncMock()
        mock_client.pipeline = MagicMock()
        mock_client.pipeline.return_value.__aenter__.return_value.execute = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        # get_all_queue_names will call scan; stub it to return queues
        driver = RedisDriver()
        await driver.connect()
        # Patch get_all_queue_names to return known queues
        driver.get_all_queue_names = AsyncMock(return_value=["q1", "q2"])

        mock_client.pipeline.return_value.__aenter__.return_value.execute.return_value = [
            2,
            1,
            0,
            [b"5", None],
            3,
            0,
            1,
            [None, b"2"],
        ]

        # Act
        totals = await driver.get_global_stats()

        # Assert
        assert totals["pending"] == 5  # 2 + 3
        assert totals["running"] == 2
        assert totals["completed"] == 5
        assert totals["failed"] == 2

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_running_tasks_and_pagination(self, mock_redis_class: MagicMock) -> None:
        # Arrange
        mock_client = AsyncMock()
        mock_client.zcard.return_value = 0
        mock_redis_class.from_pool.return_value = mock_client
        # get_all_queue_names returns one queue
        driver = RedisDriver()
        await driver.connect()
        driver.get_all_queue_names = AsyncMock(return_value=["default"])
        # processing list contains two items
        mock_client.llen = AsyncMock(return_value=2)
        mock_client.lrange = AsyncMock(return_value=[b"id-1234567890abcdef-task"])

        # Act
        running = await driver.get_running_tasks(limit=1, offset=0)

        # Assert - pagination limits returned items
        assert isinstance(running, list)
        assert len(running) == 1
        # Now returns (bytes, str) tuples
        assert running[0][1] == "default"
        mock_client.lrange.assert_awaited_once_with("queue:default:processing", 0, 0)

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_tasks_filters_and_counts(self, mock_redis_class: MagicMock) -> None:
        # Arrange
        mock_client = AsyncMock()
        mock_client.zcard.return_value = 0
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()
        driver.get_all_queue_names = AsyncMock(return_value=["default"])

        # pending has one, processing has one
        async def lrange_side(key, *a, **k):
            if key == "queue:default":
                return [b"pending_task_abcdefghij1234567890"]
            if key == "queue:default:processing":
                return [b"processing_task_abcdefghij1234567890"]
            return []

        mock_client.llen = AsyncMock(return_value=1)
        mock_client.lrange = AsyncMock(side_effect=lrange_side)

        # Act - no status filter (both)
        results, total = await driver.get_tasks()

        # Assert
        assert total == 2
        assert len(results) == 2

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_task_by_id_returns_none(self, mock_redis_class: MagicMock) -> None:
        """Redis driver returns None for get_task_by_id - use MonitoringService instead."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()

        # Act
        result = await driver.get_task_by_id("any-task-id")

        # Assert - Redis cannot do efficient lookup, returns None
        assert result is None

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_retry_task_returns_false(self, mock_redis_class: MagicMock) -> None:
        """Redis cannot efficiently retry by task_id, returns False."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()

        # Act
        ok = await driver.retry_task("any-task-id")

        # Assert - Redis cannot do ID-based lookup, returns False
        assert ok is False

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_delete_task_returns_false(self, mock_redis_class: MagicMock) -> None:
        """Redis cannot efficiently delete by task_id, returns False."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()

        # Act
        removed = await driver.delete_task("any-task-id")

        # Assert - Redis cannot do ID-based lookup, returns False
        assert removed is False

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_delete_raw_task_removes_from_lists(self, mock_redis_class: MagicMock) -> None:
        """delete_raw_task removes exact bytes from queue lists."""
        # Arrange
        mock_client = AsyncMock()
        mock_client.pipeline = MagicMock()
        mock_client.pipeline.return_value.__aenter__.return_value.execute = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()
        raw = b"serialized-task-data"
        pipe = mock_client.pipeline.return_value.__aenter__.return_value
        pipe.execute.return_value = [1, 0, 0]

        # Act
        removed = await driver.delete_raw_task("myqueue", raw)

        # Assert
        assert removed is True
        # Should try to remove from all three lists
        assert pipe.lrem.call_count == 3
        pipe.lrem.assert_any_call("queue:myqueue", 1, raw)
        pipe.lrem.assert_any_call("queue:myqueue:processing", 1, raw)
        pipe.lrem.assert_any_call("queue:myqueue:dead", 1, raw)

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_delete_raw_task_not_found(self, mock_redis_class: MagicMock) -> None:
        """delete_raw_task returns False if task not in any list."""
        # Arrange
        mock_client = AsyncMock()
        mock_client.pipeline = MagicMock()
        mock_client.pipeline.return_value.__aenter__.return_value.execute = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()
        mock_client.pipeline.return_value.__aenter__.return_value.execute.return_value = [0, 0, 0]
        mock_client.llen.return_value = 0
        mock_client.hscan.return_value = (0, {})

        # Act
        removed = await driver.delete_raw_task("myqueue", b"not-found")

        # Assert
        assert removed is False

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_worker_stats_parses_hashes(self, mock_redis_class: MagicMock) -> None:
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        driver = RedisDriver()
        await driver.connect()
        # Simulate scan returning one worker key
        mock_client.scan = AsyncMock(side_effect=[(0, [b"worker:abc"])])
        # hgetall returns bytes keys/values
        mock_client.hgetall = AsyncMock(
            return_value={
                b"status": b"busy",
                b"tasks_processed": b"7",
                b"uptime_seconds": b"100",
                b"last_heartbeat": b"0",
            }
        )

        # Act
        workers = await driver.get_worker_stats()

        # Assert
        assert isinstance(workers, list)
        assert len(workers) == 1
        w = workers[0]
        assert w["worker_id"] == "abc"
        assert w["status"] == "busy"

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_queue_stats_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test get_queue_stats automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_client.pipeline = MagicMock()
        mock_client.pipeline.return_value.__aenter__.return_value.execute = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.pipeline.return_value.__aenter__.return_value.execute.return_value = [
            4,
            1,
            1,
            [b"10", b"3"],
        ]
        driver = RedisDriver()

        # Act
        stats = await driver.get_queue_stats("default")

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert stats["name"] == "default"

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_global_stats_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test get_global_stats automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.scan = AsyncMock(return_value=(0, []))
        driver = RedisDriver()

        # Act
        stats = await driver.get_global_stats()

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert stats["pending"] == 0

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_running_tasks_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test get_running_tasks automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.scan = AsyncMock(return_value=(0, []))
        driver = RedisDriver()

        # Act
        tasks = await driver.get_running_tasks()

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert tasks == []

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_tasks_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test get_tasks automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_client.zcard.return_value = 0
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.scan = AsyncMock(return_value=(0, []))
        mock_client.llen = AsyncMock(return_value=0)
        driver = RedisDriver()

        # Act
        tasks, total = await driver.get_tasks(queue="default")

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert tasks == []
        assert total == 0

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_delete_raw_task_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test delete_raw_task automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_client.pipeline = MagicMock()
        mock_client.pipeline.return_value.__aenter__.return_value.execute = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        pipe = mock_client.pipeline.return_value.__aenter__.return_value
        pipe.execute.return_value = [1, 0, 0]
        driver = RedisDriver()

        # Act
        result = await driver.delete_raw_task("default", b"task_data")

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert result is True

    @patch("asynctasq.drivers.redis_driver.Redis")
    @mark.asyncio
    async def test_get_worker_stats_auto_connects(self, mock_redis_class: MagicMock) -> None:
        """Test get_worker_stats automatically connects if not connected."""
        # Arrange
        mock_client = AsyncMock()
        mock_redis_class.from_pool.return_value = mock_client
        mock_client.scan = AsyncMock(return_value=(0, []))
        driver = RedisDriver()

        # Act
        workers = await driver.get_worker_stats()

        # Assert
        mock_redis_class.from_pool.assert_called_once()
        assert workers == []


if __name__ == "__main__":
    from pytest import main

    main([__file__, "-s", "-m", "unit"])
