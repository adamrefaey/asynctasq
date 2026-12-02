import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from inspect import isawaitable
import logging
from time import time
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from redis.asyncio import Redis

from .base_driver import BaseDriver

logger = logging.getLogger(__name__)
_DELAYED_BATCH_SIZE = 128
_PROMOTE_DELAYED_TASKS = """
local tasks = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, ARGV[2])
if #tasks > 0 then
    redis.call('LPUSH', KEYS[2], unpack(tasks))
    redis.call('ZREM', KEYS[1], unpack(tasks))
end
return #tasks
"""
_REQUEUE_TASK = """
if redis.call('LPOS', KEYS[1], ARGV[1]) then
    local push = ARGV[2] == 'RPUSH' and 'RPUSH' or 'LPUSH'
    redis.call(push, KEYS[2], ARGV[1])
    return redis.call('LREM', KEYS[1], 1, ARGV[1])
end
return 0
"""
_FINISH_TASK = """
if redis.call('LREM', KEYS[1], 1, ARGV[1]) == 1 then
    redis.call('INCR', KEYS[2])
    if KEYS[3] then
        redis.call('LPUSH', KEYS[3], ARGV[1])
    end
end
"""
_QUEUE_SUFFIXES = (
    ":stats:completed",
    ":stats:failed",
    ":processing",
    ":delayed",
    ":completed",
    ":dead",
)


def _queue_key(queue_name: str) -> str:
    if not queue_name.isprintable() or queue_name.endswith(_QUEUE_SUFFIXES):
        raise ValueError("Invalid Redis queue name or reserved queue suffix")
    return f"queue:{queue_name}"


def redis_tls_options(url: str) -> dict[str, Any]:
    parsed = urlsplit(url)
    if parsed.scheme != "rediss":
        return {}
    options = parse_qs(parsed.query)
    if any(value != "required" for value in options.get("ssl_cert_reqs", [])) or any(
        value.lower() not in {"1", "true", "yes"} for value in options.get("ssl_check_hostname", [])
    ):
        raise ValueError("rediss URLs require certificate and hostname verification")
    return {"ssl_cert_reqs": "required", "ssl_check_hostname": True}


async def maybe_await(result: Any) -> Any:
    """Helper to handle redis-py's inconsistent type stubs.

    Redis-py has inline types but they're incomplete/incorrect for asyncio.
    This helper checks if the result is awaitable and awaits it if so.

    Note on Type Stubs:
        redis-py defines EncodableT = Union[bytes, bytearray, memoryview, str, int, float]
        but some command stubs incorrectly narrow parameters to just `str`:
        - lrem(value: str) should be lrem(value: EncodableT)

        Runtime behavior is correct - these commands accept bytes when decode_responses=False.
        We use `# type: ignore[arg-type]` for these known redis-py type stub bugs.

    Args:
        result: Result from redis-py operation

    Returns:
        The awaited result if awaitable, otherwise the result itself
    """
    if isawaitable(result):
        return await result
    return result


@dataclass
class RedisDriver(BaseDriver):
    """Redis-based queue driver using Lists for immediate tasks and Sorted Sets for delayed tasks.

    Architecture:
        - Immediate tasks: Redis List at "queue:{name}" (LPUSH/LMOVE for FIFO)
        - Processing tasks: Redis List at "queue:{name}:processing" (in-flight tracking)
        - Delayed tasks: Sorted Set at "queue:{name}:delayed" (score = Unix timestamp)
        - An atomic Redis script moves ready delayed tasks in bounded batches

    Design Decisions:
        - Reliable Queue Pattern: Uses LMOVE to atomically move tasks to processing list
        - Processing list retains unacknowledged deliveries for manual recovery after a crash
        - Sorted set scores make delayed tasks visible at their scheduled time
        - RESP3 protocol: Better performance than RESP2 (requires Redis 6.0+)

    Requirements:
        - Python 3.11+, redis-py 7.0+, Redis server 6.2.0+ (for LMOVE command)
    """

    url: str = field(default="redis://localhost:6379", repr=False)
    password: str | None = field(default=None, repr=False)
    db: int = 0
    max_connections: int = 100
    keep_completed_tasks: bool = False
    warmup_connections: int = 0  # Number of connections to pre-establish (0 = disabled)
    delayed_task_interval: float = 1.0  # Interval in seconds for background delayed task processing
    client: Redis | None = field(default=None, init=False, repr=False)
    _delayed_task_bg: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _delayed_queues: set[str] = field(default_factory=set, init=False, repr=False)

    async def connect(self) -> None:
        """Initialize Redis connection with pooling (connection is lazy)."""
        if self.client is not None:
            return

        self.client = Redis.from_url(
            self.url,
            password=self.password,
            db=self.db,
            decode_responses=False,  # Return bytes, not strings
            max_connections=self.max_connections,
            protocol=3,  # Use RESP3 protocol for better performance
            **redis_tls_options(self.url),
        )

        # Warm up connection pool if configured
        # This pre-establishes connections to avoid cold-start latency
        # See: https://github.com/redis/redis-py/issues/3412
        if self.warmup_connections > 0:
            await self._warmup_connection_pool(self.warmup_connections)

    def start_delayed_processor(self, queue_name: str) -> None:
        """Register a queue for background delayed task processing.

        Call this when a worker starts processing a queue. The background task
        will periodically move ready delayed tasks to the main queue.

        Args:
            queue_name: Name of the queue to monitor for delayed tasks
        """
        _queue_key(queue_name)
        self._delayed_queues.add(queue_name)

        # Start background task if not already running
        if self._delayed_task_bg is None or self._delayed_task_bg.done():
            self._delayed_task_bg = asyncio.create_task(
                self._delayed_task_loop(), name="delayed-task-processor"
            )

    async def _delayed_task_loop(self) -> None:
        """Background loop that periodically processes delayed tasks for all registered queues."""
        pause = self.delayed_task_interval
        while True:
            try:
                await asyncio.sleep(pause)
                pause = self.delayed_task_interval

                # Process all registered queues
                for queue_name in list(self._delayed_queues):
                    try:
                        if await self._process_delayed_tasks(queue_name) == _DELAYED_BATCH_SIZE:
                            pause = 0
                    except Exception as e:
                        logger.warning(f"Error processing delayed tasks for {queue_name}: {e}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Delayed task loop error: {e}")

    async def _warmup_connection_pool(self, n: int) -> None:
        """Pre-establish N connections in the pool to avoid cold-start latency.

        The async redis-py client creates connections on-demand, which adds
        ~4-5ms latency on first use. This method forces the pool to create
        connections upfront for faster subsequent operations.

        Args:
            n: Number of connections to pre-establish
        """
        assert self.client is not None

        # Simple PING commands establish connections
        async def ping() -> bool:
            assert self.client is not None
            return await maybe_await(self.client.ping())

        await asyncio.gather(*[ping() for _ in range(n)])

    async def disconnect(self) -> None:
        """Close all connections and cleanup resources."""
        # Cancel delayed task background processor
        if self._delayed_task_bg is not None:
            self._delayed_task_bg.cancel()
            try:
                await self._delayed_task_bg
            except asyncio.CancelledError:
                pass
            self._delayed_task_bg = None

        if self.client is not None:
            await self.client.aclose()
            self.client = None

    async def enqueue(
        self,
        queue_name: str,
        task_data: bytes,
        delay_seconds: int = 0,
        current_attempt: int = 0,
        visibility_timeout: int = 3600,
        max_attempts: int = 3,
    ) -> None:
        """Add task to queue.

        Args:
            queue_name: Name of the queue
            task_data: Serialized task data
            delay_seconds: Seconds to delay task visibility (0 = immediate)
            current_attempt: Current attempt number (ignored by Redis driver)
            visibility_timeout: Crash recovery timeout (ignored by Redis driver)
            max_attempts: Maximum retry attempts (ignored by Redis driver, stored in task)

        Implementation:
            - Immediate: LPUSH to list for O(1) insertion
            - Delayed: ZADD to sorted set with score = current_time + delay_seconds
            - current_attempt and max_attempts are tracked in serialized task, not in Redis
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        if delay_seconds > 0:
            # Calculate absolute execution time (Unix timestamp)
            # This is the "score" that Redis will use for sorting
            process_at: float = time() + delay_seconds

            # ZADD adds to sorted set - Redis automatically maintains sort order
            # Mapping format: {member: score} where member=task_data, score=process_at
            await maybe_await(
                self.client.zadd(f"{_queue_key(queue_name)}:delayed", {task_data: process_at})
            )
        else:
            # LPUSH adds to left of list - workers RPOP from right (FIFO)
            await maybe_await(self.client.lpush(_queue_key(queue_name), task_data))

    async def dequeue(self, queue_name: str, poll_seconds: int = 0) -> bytes | None:
        """Retrieve next task from queue using Reliable Queue pattern.

        Args:
            queue_name: Name of the queue
            poll_seconds: Seconds to poll for task (0 = non-blocking)

        Returns:
            Serialized task data or None if queue empty

        Implementation:
            Uses LMOVE to atomically move task from main queue to processing list.
            The processing list retains deliveries until they are settled or recovered manually.
        """

        if self.client is None:
            await self.connect()
            assert self.client is not None

        # Process delayed tasks: use background task if running, else inline fallback
        # This ensures delayed tasks work even if start_delayed_processor() wasn't called
        if queue_name not in self._delayed_queues:
            # Background processor not active for this queue - process inline
            await self._process_delayed_tasks(queue_name)

        main_key = _queue_key(queue_name)
        processing_key = f"{_queue_key(queue_name)}:processing"

        # Atomically move from main queue to processing list (Reliable Queue pattern)
        if poll_seconds > 0:
            # BLMOVE: blocking version with timeout
            result: bytes | None = await maybe_await(
                self.client.blmove(main_key, processing_key, poll_seconds, "RIGHT", "LEFT")
            )
            return result
        else:
            # LMOVE: non-blocking version
            return await maybe_await(self.client.lmove(main_key, processing_key, "RIGHT", "LEFT"))

    async def ack(self, queue_name: str, receipt_handle: bytes) -> None:
        """Remove the delivery and record its completion once."""
        await self._finish_task(queue_name, receipt_handle, "completed")

    async def nack(self, queue_name: str, receipt_handle: bytes) -> None:
        """Atomically requeue a delivery still present in the processing list."""
        await self._requeue(queue_name, receipt_handle, "processing")

    async def _requeue(
        self, queue_name: str, raw_bytes: bytes, source: Literal["processing", "dead"]
    ) -> bool:
        if self.client is None:
            await self.connect()
            assert self.client is not None

        key = _queue_key(queue_name)
        removed = await maybe_await(
            self.client.eval(
                _REQUEUE_TASK,
                2,
                f"{key}:{source}",
                key,
                raw_bytes,
                "RPUSH" if source == "dead" else "LPUSH",
            )
        )
        return bool(removed)

    async def mark_failed(self, queue_name: str, receipt_handle: bytes) -> None:
        """Remove the delivery and record its failure once."""
        await self._finish_task(queue_name, receipt_handle, "failed")

    async def _finish_task(self, queue_name: str, receipt_handle: bytes, status: str) -> None:
        if self.client is None:
            await self.connect()
            assert self.client is not None

        key = _queue_key(queue_name)
        keys = [f"{key}:processing", f"{key}:stats:{status}"]
        if status == "completed" and self.keep_completed_tasks:
            keys.append(f"{key}:completed")
        await maybe_await(self.client.eval(_FINISH_TASK, len(keys), *keys, receipt_handle))

    async def get_queue_size(
        self,
        queue_name: str,
        include_delayed: bool,
        include_in_flight: bool,
    ) -> int:
        """Get number of tasks in queue.

        Args:
            queue_name: Name of the queue
            include_delayed: Include delayed tasks in count
            include_in_flight: Include in-flight tasks in count

        Returns:
            Task count based on parameters
        """

        if self.client is None:
            await self.connect()
            assert self.client is not None

        size: int = await maybe_await(self.client.llen(_queue_key(queue_name)))

        if include_delayed:
            delayed_size: int = await maybe_await(
                self.client.zcard(f"{_queue_key(queue_name)}:delayed")
            )
            size += delayed_size

        if include_in_flight:
            processing_size: int = await maybe_await(
                self.client.llen(f"{_queue_key(queue_name)}:processing")
            )
            size += processing_size

        return size

    async def _process_delayed_tasks(self, queue_name: str) -> int:
        """Promote one batch without transferring the message bodies through the client."""
        assert self.client is not None
        main_key = _queue_key(queue_name)
        return await maybe_await(
            self.client.eval(
                _PROMOTE_DELAYED_TASKS,
                2,
                f"{main_key}:delayed",
                main_key,
                time(),
                _DELAYED_BATCH_SIZE,
            )
        )

    # --- Metadata / Inspection methods -------------------------------------------------

    async def get_queue_stats(self, queue: str) -> dict[str, Any]:
        """
        Basic stats for a specific queue.

        Note: This implementation uses simple counters derived from list/zset sizes.
        More advanced stats (avg_duration, throughput) are not collected here and
        will return defaults.
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        depth = int(await maybe_await(self.client.llen(_queue_key(queue))))
        processing = int(await maybe_await(self.client.llen(f"{_queue_key(queue)}:processing")))
        completed_raw = await maybe_await(self.client.get(f"{_queue_key(queue)}:stats:completed"))
        completed_total = int(completed_raw or 0)
        failed_raw = await maybe_await(self.client.get(f"{_queue_key(queue)}:stats:failed"))
        failed_total = int(failed_raw or 0)

        return {
            "name": queue,
            "depth": depth,
            "processing": processing,
            "completed_total": completed_total,
            "failed_total": failed_total,
            "avg_duration_ms": None,
            "throughput_per_minute": None,
        }

    async def get_all_queue_names(self) -> list[str]:
        """Return all queue names discovered by key patterns.

        Uses SCAN to avoid blocking Redis in production.
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        queues: set[str] = set()

        # Use scan_iter helper when available; redis-py provides scan_iter as sync and async
        # but to keep compatibility we'll use scan until cursor==0
        cur = 0
        while True:
            cur, keys = await maybe_await(self.client.scan(cur))
            for k in keys:
                # keys are bytes because decode_responses=False
                if isinstance(k, bytes):
                    try:
                        k = k.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                if k.startswith("queue:"):
                    name = k.removeprefix("queue:")
                    for suffix in _QUEUE_SUFFIXES:
                        if name.endswith(suffix):
                            name = name.removesuffix(suffix)
                            break
                    if name.isprintable() and not name.endswith(_QUEUE_SUFFIXES):
                        queues.add(name)
            if cur == 0:
                break

        return sorted(queues)

    async def get_global_stats(self) -> dict[str, int]:
        """Aggregate simple global stats across all queues.

        Implementation is intentionally conservative: sums per-queue counters.
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        queues = await self.get_all_queue_names()
        pending = 0
        running = 0
        completed = 0
        failed = 0

        for q in queues:
            pending += int(await maybe_await(self.client.llen(_queue_key(q))))
            running += int(await maybe_await(self.client.llen(f"{_queue_key(q)}:processing")))
            completed_raw = await maybe_await(self.client.get(f"{_queue_key(q)}:stats:completed"))
            completed += int(completed_raw or 0)
            failed_raw = await maybe_await(self.client.get(f"{_queue_key(q)}:stats:failed"))
            failed += int(failed_raw or 0)

        total = pending + running + completed + failed
        return {
            "pending": pending,
            "running": running,
            "completed": completed,
            "failed": failed,
            "total": total,
        }

    async def get_running_tasks(self, limit: int = 50, offset: int = 0) -> list[tuple[bytes, str]]:
        """Return raw task bytes for tasks currently in processing lists.

        Returns:
            List of (raw_bytes, queue_name) tuples for running tasks
        """
        tasks, _ = await self.get_tasks(status="running", limit=limit, offset=offset)
        return [(raw, queue) for raw, queue, _ in tasks]

    async def get_tasks(
        self,
        status: str | None = None,
        queue: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[tuple[bytes, str, str]], int]:
        """Return raw serialized task bytes with queue and status metadata.

        Returns raw serialized bytes as stored in Redis, allowing the caller
        to deserialize using the appropriate serializer.
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        if limit < 0 or offset < 0:
            raise ValueError("Task list limit and offset must be non-negative")

        queues = [queue] if queue else await self.get_all_queue_names()
        results: list[tuple[bytes, str, str]] = []
        total = 0
        for name in queues:
            key = _queue_key(name)
            for task_status, list_key in (("pending", key), ("running", f"{key}:processing")):
                if status is not None and status != task_status:
                    continue
                count = await maybe_await(self.client.llen(list_key))
                start = max(0, offset - total)
                total += count
                remaining = limit - len(results)
                if start >= count or remaining <= 0:
                    continue
                items = await maybe_await(
                    self.client.lrange(list_key, start, min(start + remaining, count) - 1)
                )
                results.extend((bytes(raw), name, task_status) for raw in items)

        return results, total

    async def get_task_by_id(self, task_id: str) -> bytes | None:
        """Redis cannot efficiently look up tasks by ID without deserialization.

        Returns None. Use MonitoringService.get_task_info_by_id() which uses
        the serializer to scan and find tasks by ID.

        Note:
            Redis stores tasks as raw bytes in lists. Finding a task by its
            internal task_id field requires deserializing every task, which
            should be done at the service layer with access to a serializer.
        """
        # Redis cannot do primary key lookup - task_id is inside the serialized payload
        # Return None; callers should use MonitoringService which has access to serializer
        return None

    async def retry_task(self, task_id: str) -> bool:
        """Redis cannot efficiently retry tasks by ID.

        Redis stores tasks as raw bytes in lists. Finding a task by its
        internal task_id field requires deserializing every task, which
        should be done at the service layer with access to a serializer.

        Returns:
            False - use TaskService.retry_task() which can scan and deserialize.
        """
        # Redis cannot do primary key lookup - task_id is inside the serialized payload
        # Return False; callers should use TaskService which has access to serializer
        return False

    async def delete_task(self, task_id: str) -> bool:
        """Redis cannot efficiently delete tasks by ID.

        Redis stores tasks as raw bytes in lists. Finding a task by its
        internal task_id field requires deserializing every task, which
        should be done at the service layer with access to a serializer.

        Returns:
            False - use TaskService.delete_task() which can scan and deserialize.
        """
        # Redis cannot do primary key lookup - task_id is inside the serialized payload
        # Return False; callers should use TaskService which has access to serializer
        return False

    async def delete_raw_task(self, queue_name: str, raw_bytes: bytes) -> bool:
        """Delete a task by its raw serialized bytes.

        Uses LREM to remove the exact bytes from pending, processing, and dead lists.

        Args:
            queue_name: Name of the queue containing the task
            raw_bytes: The exact raw bytes of the task to delete

        Returns:
            True if deleted from any list, False if not found
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        removed = 0
        for key_suffix in ("", ":processing", ":dead"):
            key = f"{_queue_key(queue_name)}{key_suffix}"
            # LREM returns count of removed elements
            count: int = await maybe_await(
                self.client.lrem(key, 1, raw_bytes)  # type: ignore[arg-type]
            )
            removed += count

        return removed > 0

    async def retry_raw_task(self, queue_name: str, raw_bytes: bytes) -> bool:
        """Move the matching dead-letter entry to the front of the queue."""
        return await self._requeue(queue_name, raw_bytes, "dead")

    async def get_worker_stats(self) -> list[dict[str, Any]]:
        """Return worker heartbeats stored in `workers:{id}` hashes.

        Best-effort: scans keys `worker:*` and builds worker dicts.
        """
        if self.client is None:
            await self.connect()
            assert self.client is not None

        workers: list[dict[str, Any]] = []
        cur = 0
        while True:
            cur, keys = await maybe_await(self.client.scan(cur, match="worker:*"))
            for k in keys:
                if isinstance(k, bytes):
                    k = k.decode()
                worker_id = k.split(":", 1)[1]
                data = await maybe_await(self.client.hgetall(k))
                status = (
                    (data.get(b"status") or data.get("status") or b"idle").decode()
                    if data
                    else "idle"
                )
                last_hb = None
                if data:
                    ts = data.get(b"last_heartbeat") or data.get("last_heartbeat")
                    try:
                        last_hb = datetime.fromtimestamp(float(ts), UTC) if ts else None
                    except Exception:
                        last_hb = None

                workers.append(
                    {
                        "worker_id": worker_id,
                        "status": status,
                        "current_task_id": None,
                        "tasks_processed": int(
                            data.get(b"tasks_processed") or data.get("tasks_processed") or 0
                        ),
                        "uptime_seconds": int(
                            data.get(b"uptime_seconds") or data.get("uptime_seconds") or 0
                        ),
                        "last_heartbeat": last_hb,
                        "load_percentage": 0.0,
                    }
                )
            if cur == 0:
                break

        return workers
