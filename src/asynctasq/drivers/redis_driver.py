import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from hashlib import sha1
from inspect import isawaitable
from itertools import batched
import logging
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.client import Pipeline
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import AuthenticationError, NoScriptError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ._redis_jobs import RedisJobStore
from ._redis_leases import (
    CLAIM,
    DEFAULT_VISIBILITY_TIMEOUT,
    ENTRY_PREFIX,
    FINISH,
    MAINTAIN,
    REQUEUE,
    SCHEDULE,
    RedisReceipt,
    encode_entry,
    entry_body,
)
from .base_driver import BaseDriver

logger = logging.getLogger(__name__)
_DELAYED_BATCH_SIZE = 128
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
    ":leased",
    ":leases",
    ":delayed",
    ":completed",
    ":dead",
)


@cache
def _script_digest(script: str) -> str:
    # Redis uses SHA-1 as a script cache key.
    return sha1(script.encode(), usedforsecurity=False).hexdigest()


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
    """Redis FIFO delivery with scheduled work and expiring processing leases."""

    url: str = field(default="redis://localhost:6379", repr=False)
    password: str | None = field(default=None, repr=False)
    db: int = 0
    max_connections: int = 100
    keep_completed_tasks: bool = False
    warmup_connections: int = 0  # Number of connections to pre-establish (0 = disabled)
    delayed_task_interval: float = 1.0  # Interval in seconds for background delayed task processing
    durable_namespace: str | None = field(default=None, kw_only=True)
    _job_store: RedisJobStore | None = field(default=None, init=False, repr=False, compare=False)
    client: Redis | None = field(default=None, init=False, repr=False)
    _delayed_task_bg: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _delayed_queues: set[str] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.durable_namespace is not None:
            self._job_store = RedisJobStore(self, self.durable_namespace)

    def _require_queue_only(self) -> None:
        if self._job_store is not None:
            raise RuntimeError(
                "Queue-only operations require a Redis driver without a durable namespace"
            )

    async def connect(self) -> None:
        """Initialize Redis connection with pooling (connection is lazy)."""
        if self.client is not None:
            return

        # Let concurrent commands wait for a connection when the pool is full.
        pool = BlockingConnectionPool.from_url(
            self.url,
            password=self.password,
            db=self.db,
            decode_responses=False,  # Return bytes, not strings
            max_connections=self.max_connections,
            timeout=None,
            protocol=3,  # Use RESP3 protocol for better performance
            # Keep timeouts controlled by the URL across redis-py versions.
            socket_timeout=None,
            socket_connect_timeout=None,
            **({"retry": Retry(NoBackoff(), 0)} if self._job_store is not None else {}),
            **redis_tls_options(self.url),
        )
        self.client = Redis.from_pool(pool)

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
        self._require_queue_only()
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

        self._delayed_queues.clear()
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    async def _run_script(self, script: str, num_keys: int, *parameters: str | bytes | int) -> Any:
        if self.client is None:
            await self.connect()
            assert self.client is not None
        try:
            return await maybe_await(
                self.client.evalsha(_script_digest(script), num_keys, *parameters)
            )
        except NoScriptError:
            return await maybe_await(self.client.eval(script, num_keys, *parameters))

    async def enqueue(
        self,
        queue_name: str,
        task_data: bytes,
        delay_seconds: int = 0,
        current_attempt: int = 0,
        visibility_timeout: int = DEFAULT_VISIBILITY_TIMEOUT,
        max_attempts: int = 3,
    ) -> None:
        """Enqueue an immediate job or schedule it using the Redis server clock."""
        self._require_queue_only()
        key = _queue_key(queue_name)
        entry = encode_entry(task_data, max(0, delay_seconds), visibility_timeout)
        if delay_seconds > 0:
            await self._run_script(SCHEDULE, 1, f"{key}:delayed", delay_seconds, entry)
        else:
            if self.client is None:
                await self.connect()
                assert self.client is not None
            await maybe_await(self.client.lpush(key, entry))

    async def dequeue(self, queue_name: str, poll_seconds: int = 0) -> bytes | None:
        """Claim a FIFO job and atomically record its visibility deadline."""
        self._require_queue_only()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + poll_seconds
        key = _queue_key(queue_name)
        keys = [key, f"{key}:leased", f"{key}:leases"]
        if queue_name not in self._delayed_queues:
            keys.append(f"{key}:delayed")
        try:
            while True:
                lease = uuid4().bytes
                body = await self._run_script(
                    CLAIM,
                    len(keys),
                    *keys,
                    lease,
                    DEFAULT_VISIBILITY_TIMEOUT,
                    ENTRY_PREFIX,
                    _DELAYED_BATCH_SIZE,
                )
                if body is not None:
                    return RedisReceipt(body, queue_name, lease)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                await asyncio.sleep(min(0.1, remaining))
        except AuthenticationError:
            raise
        except (RedisConnectionError, RedisTimeoutError) as error:
            raise ConnectionError("Redis dequeue failed") from error

    async def ack(self, queue_name: str, receipt_handle: bytes) -> None:
        """Remove the delivery and record its completion once."""
        await self._finish_task(queue_name, receipt_handle, "completed")

    async def nack(self, queue_name: str, receipt_handle: bytes) -> None:
        """Return the current lease to the queue without affecting a newer delivery."""
        self._require_queue_only()
        if not isinstance(receipt_handle, RedisReceipt):
            await self._requeue(queue_name, receipt_handle, "processing")
            return
        if receipt_handle.queue != queue_name:
            return

        key = _queue_key(queue_name)
        await self._run_script(
            REQUEUE, 3, f"{key}:leased", f"{key}:leases", key, receipt_handle.token
        )

    async def _requeue(
        self, queue_name: str, raw_bytes: bytes, source: Literal["processing", "dead"]
    ) -> bool:
        self._require_queue_only()
        key = _queue_key(queue_name)
        removed = await self._run_script(
            _REQUEUE_TASK,
            2,
            f"{key}:{source}",
            key,
            raw_bytes,
            "RPUSH" if source == "dead" else "LPUSH",
        )
        return bool(removed)

    async def mark_failed(self, queue_name: str, receipt_handle: bytes) -> None:
        """Remove the delivery and record its failure once."""
        await self._finish_task(queue_name, receipt_handle, "failed")

    async def _finish_task(self, queue_name: str, receipt_handle: bytes, status: str) -> None:
        self._require_queue_only()
        key = _queue_key(queue_name)
        if not isinstance(receipt_handle, RedisReceipt):
            keys = [f"{key}:processing", f"{key}:stats:{status}"]
            if status == "completed" and self.keep_completed_tasks:
                keys.append(f"{key}:completed")
            await self._run_script(_FINISH_TASK, len(keys), *keys, receipt_handle)
            return

        if receipt_handle.queue != queue_name:
            return
        keys = [f"{key}:leased", f"{key}:leases", f"{key}:stats:{status}"]
        args: list[bytes] = [receipt_handle.token]
        if status == "completed" and self.keep_completed_tasks:
            keys.append(f"{key}:completed")
            args.append(receipt_handle)
        await self._run_script(FINISH, len(keys), *keys, *args)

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
        self._require_queue_only()
        if self.client is None:
            await self.connect()
            assert self.client is not None

        key = _queue_key(queue_name)
        if not include_delayed and not include_in_flight:
            return await maybe_await(self.client.llen(key))
        async with self.client.pipeline(transaction=False) as pipe:
            pipe.llen(key)
            if include_delayed:
                pipe.zcard(f"{key}:delayed")
            if include_in_flight:
                pipe.llen(f"{key}:processing")
                pipe.zcard(f"{key}:leases")
            return sum(await pipe.execute())

    async def _process_delayed_tasks(self, queue_name: str) -> int:
        """Promote due jobs and reclaim expired leases in bounded batches."""
        key = _queue_key(queue_name)
        return await self._run_script(
            MAINTAIN,
            4,
            key,
            f"{key}:leased",
            f"{key}:leases",
            f"{key}:delayed",
            _DELAYED_BATCH_SIZE,
        )

    # --- Metadata / Inspection methods -------------------------------------------------

    async def get_queue_stats(self, queue: str) -> dict[str, Any]:
        """
        Basic stats for a specific queue.

        Note: This implementation uses simple counters derived from list/zset sizes.
        More advanced stats (avg_duration, throughput) are not collected here and
        will return defaults.
        """
        self._require_queue_only()
        if self.client is None:
            await self.connect()
            assert self.client is not None

        async with self.client.pipeline(transaction=False) as pipe:
            self._queue_stats_commands(pipe, queue)
            depth, legacy, leases, (completed, failed) = await pipe.execute()
        return {
            "name": queue,
            "depth": depth,
            "processing": legacy + leases,
            "completed_total": int(completed or 0),
            "failed_total": int(failed or 0),
            "avg_duration_ms": None,
            "throughput_per_minute": None,
        }

    @staticmethod
    def _queue_stats_commands(pipe: Pipeline, queue: str) -> None:
        key = _queue_key(queue)
        pipe.llen(key)
        pipe.llen(f"{key}:processing")
        pipe.zcard(f"{key}:leases")
        pipe.mget(f"{key}:stats:completed", f"{key}:stats:failed")

    async def get_all_queue_names(self) -> list[str]:
        """Return all queue names discovered by key patterns.

        Uses SCAN to avoid blocking Redis in production.
        """
        self._require_queue_only()
        if self.client is None:
            await self.connect()
            assert self.client is not None

        queues: set[str] = set()

        # Use scan_iter helper when available; redis-py provides scan_iter as sync and async
        # but to keep compatibility we'll use scan until cursor==0
        cur = 0
        while True:
            cur, keys = await maybe_await(self.client.scan(cur, match="queue:*"))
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
        self._require_queue_only()
        if self.client is None:
            await self.connect()
            assert self.client is not None

        queues = await self.get_all_queue_names()
        pending = 0
        running = 0
        completed = 0
        failed = 0

        for batch in batched(queues, 100):
            async with self.client.pipeline(transaction=False) as pipe:
                for queue in batch:
                    self._queue_stats_commands(pipe, queue)
                results = await pipe.execute()
            for depth, legacy, leases, (done_count, failed_count) in batched(results, 4):
                pending += depth
                running += legacy + leases
                completed += int(done_count or 0)
                failed += int(failed_count or 0)

        total = pending + running + completed + failed
        return {
            "pending": pending,
            "running": running,
            "completed": completed,
            "failed": failed,
            "total": total,
        }

    async def get_running_tasks(self, limit: int = 50, offset: int = 0) -> list[tuple[bytes, str]]:
        """Return raw task bytes for in-flight deliveries.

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
        self._require_queue_only()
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
            for task_status, list_key in (
                ("pending", key),
                ("running", f"{key}:processing"),
                ("running", f"{key}:leases"),
            ):
                if status is not None and status != task_status:
                    continue
                is_lease_set = list_key.endswith(":leases")
                count = await maybe_await(
                    self.client.zcard(list_key) if is_lease_set else self.client.llen(list_key)
                )
                start = max(0, offset - total)
                total += count
                remaining = limit - len(results)
                if start >= count or remaining <= 0:
                    continue
                end = min(start + remaining, count) - 1
                if is_lease_set:
                    ids = await maybe_await(self.client.zrange(list_key, start, end, desc=True))
                    items = (
                        await maybe_await(self.client.hmget(f"{key}:leased", ids)) if ids else []
                    )
                else:
                    items = await maybe_await(self.client.lrange(list_key, start, end))
                results.extend(
                    (entry_body(raw), name, task_status) for raw in items if raw is not None
                )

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

        Matches pending, in-flight and dead-letter deliveries.

        Args:
            queue_name: Name of the queue containing the task
            raw_bytes: The exact raw bytes of the task to delete

        Returns:
            True if deleted from any list, False if not found
        """
        self._require_queue_only()
        if self.client is None:
            await self.connect()
            assert self.client is not None

        key = _queue_key(queue_name)
        async with self.client.pipeline(transaction=False) as pipe:
            for suffix in ("", ":processing", ":dead"):
                pipe.lrem(f"{key}{suffix}", 1, raw_bytes)  # type: ignore[arg-type]
            removed = any(await pipe.execute())
        if removed:
            return True

        # Framed jobs carry scheduling metadata ahead of the serialized task body.
        pending = await maybe_await(self.client.llen(key))
        for start in range(0, pending, _DELAYED_BATCH_SIZE):
            entries = await maybe_await(
                self.client.lrange(key, start, start + _DELAYED_BATCH_SIZE - 1)
            )
            for entry in entries:
                if entry_body(entry) == raw_bytes and await maybe_await(
                    self.client.lrem(key, 1, entry)
                ):
                    return True

        cursor = 0
        while True:
            cursor, entries = await maybe_await(self.client.hscan(f"{key}:leased", cursor))
            for lease, entry in entries.items():
                if entry_body(entry) == raw_bytes and await self._run_script(
                    FINISH, 2, f"{key}:leased", f"{key}:leases", lease
                ):
                    return True
            if cursor == 0:
                return False

    async def retry_raw_task(self, queue_name: str, raw_bytes: bytes) -> bool:
        """Move the matching dead-letter entry to the front of the queue."""
        return await self._requeue(queue_name, raw_bytes, "dead")

    async def get_worker_stats(self) -> list[dict[str, Any]]:
        """Return worker heartbeats stored in `workers:{id}` hashes.

        Best-effort: scans keys `worker:*` and builds worker dicts.
        """
        if self._job_store is not None:
            return []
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
