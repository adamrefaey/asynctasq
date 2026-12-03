"""Process pool management for CPU-bound task execution.

Provides thread-safe process pool managers with support for both synchronous
and asynchronous workloads. Designed for multiprocessing environments where
each worker process maintains isolated state and resources.

Key features:
- Separate pools for sync and async tasks with warm event loops
- Automatic resource cleanup and lifecycle management
- Thread-safe operations with proper locking
- Context manager support for RAII pattern
- Configurable worker limits and task recycling
- Process-local state management for multiprocessing safety
- Secure 'spawn' context by default for cross-platform safety
- Graceful signal handling in subprocesses

Best Practices Applied (2025):
- Uses 'spawn' start method for safer multiprocessing (avoids fork corruption)
- Implements SIGINT handlers for clean shutdown without tracebacks
- Uses max_tasks_per_child to prevent memory leaks
- Provides context manager for proper resource cleanup
- Thread-safe operations with proper locking primitives
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import multiprocessing
import multiprocessing.context
import os
import signal
import sys
import threading
import types
from typing import Any, Final, Literal, Self, TypedDict

logger = logging.getLogger(__name__)


class PoolStats(TypedDict):
    """Type definition for pool statistics."""

    status: Literal["initialized", "not_initialized"]
    pool_size: int
    max_tasks_per_child: int
    recycling_enabled: bool


ProcessPoolStats = dict[Literal["sync", "async"], PoolStats]


# Global variables for warm event loop (set by process initializer)
# These are process-local by design - each subprocess gets its own event loop
_process_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None

# Metrics: Track fallback usage for observability (process-local)
_fallback_count = 0
_fallback_lock = threading.Lock()

# Default max_tasks_per_child to prevent memory leaks (Python 3.11+ feature)
# Research shows 100-1000 is optimal for most workloads to balance overhead vs memory safety
DEFAULT_MAX_TASKS_PER_CHILD: Final = 100
_WINDOWS_MAX_WORKERS: Final = 61


def _recycle_limit(requested: int) -> int | None:
    # CPython gh-115634 can hang pending work when a child reaches its recycle limit.
    version = sys.version_info[:3]
    affected = version < (3, 13, 15) or ((3, 14, 0) <= version < (3, 14, 7))
    if requested > 1 and affected:
        return None
    return requested


def _get_safe_mp_context() -> multiprocessing.context.BaseContext:
    """Get the safest multiprocessing context for the current platform.

    Returns 'spawn' context which is:
    - Cross-platform compatible (works on Windows, macOS, Linux)
    - Safer than 'fork' (avoids inheriting locks/state from parent)
    - Required for CUDA/GPU workloads

    Note:
        While 'spawn' is slower than 'fork' due to fresh interpreter startup,
        it prevents deadlocks, corruption, and crashes that can occur with fork.

    Returns:
        Multiprocessing context configured for spawn start method
    """
    return multiprocessing.get_context("spawn")


def _setup_subprocess_io() -> None:
    """Configure subprocess environment for safe execution.

    Sets up:
    1. Unbuffered I/O for immediate output visibility
    2. SIGINT handler for graceful shutdown without tracebacks
    3. SIGTERM handler for clean termination

    This is especially important on macOS/Windows where 'spawn' context
    creates fresh processes that need proper signal handling.

    Called by ProcessPoolExecutor as the worker initializer function.

    Best Practice:
        Child processes should not handle SIGINT/SIGTERM directly - the parent
        process controls shutdown sequencing. This prevents race conditions and
        ensures orderly resource cleanup.
    """

    # Suppress KeyboardInterrupt traceback in subprocess workers
    # Prevents noisy output when parent process shuts down pool
    def _silent_signal_handler(signum: int, frame: Any) -> None:
        """Silently exit on signal without printing traceback.

        This gives the parent process full control over shutdown sequencing
        while avoiding confusing subprocess tracebacks in the terminal.
        """
        sys.exit(0)

    # Install handlers for common termination signals
    signal.signal(signal.SIGINT, _silent_signal_handler)
    signal.signal(signal.SIGTERM, _silent_signal_handler)

    # Force unbuffered output for immediate visibility
    # Critical for debugging and monitoring subprocess behavior
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)  # type: ignore[attr-defined]


def init_warm_event_loop() -> None:
    """Initialize persistent event loop in subprocess.

    Called by ProcessPoolExecutor as the worker initializer function.
    Creates a dedicated event loop running in a background daemon thread
    to avoid the overhead of creating new loops for each async task.

    This function is automatically invoked once per worker process during
    pool initialization. The event loop remains active for the lifetime
    of the worker process.

    Note:
        This function sets global variables that are process-local.
        Each worker process gets its own independent event loop.
    """
    global _process_loop, _loop_thread

    # Setup subprocess I/O for proper print() visibility
    # (also sets up signal handler for clean shutdown)
    _setup_subprocess_io()

    # Create new event loop for this process
    _process_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_process_loop)

    # Run event loop in background thread
    _loop_thread = threading.Thread(target=_process_loop.run_forever, daemon=True)
    _loop_thread.start()

    # Register cleanup function to stop the event loop gracefully
    import atexit

    atexit.register(_cleanup_warm_event_loop)

    logger.debug(
        "Warm event loop initialized in subprocess",
        extra={
            "thread_id": _loop_thread.ident,
            "loop_id": id(_process_loop),
        },
    )


def _cleanup_warm_event_loop() -> None:
    """Clean up the warm event loop when the process exits.

    This function is registered with atexit to ensure proper cleanup
    of the event loop and its thread when the worker process terminates.
    """
    global _process_loop, _loop_thread

    if _process_loop is not None and _process_loop.is_running():
        # Stop the event loop gracefully
        _process_loop.call_soon_threadsafe(_process_loop.stop)

        # Wait for the thread to finish (with timeout to avoid hanging)
        if _loop_thread is not None and _loop_thread.is_alive():
            _loop_thread.join(timeout=1.0)

        # Close the event loop to free resources
        if not _process_loop.is_closed():
            _process_loop.close()

        logger.debug("Warm event loop cleaned up")


def get_warm_event_loop() -> asyncio.AbstractEventLoop | None:
    """Get the warm event loop for the current process.

    Returns:
        The active event loop if running in a worker process with
        warm event loop initialized, None otherwise.

    Note:
        Returns None if called outside a process pool worker or
        if the warm event loop was not properly initialized.
    """
    return _process_loop


def get_fallback_count() -> int:
    """Get the asyncio.run() fallback counter for this process.

    Returns:
        Number of times async tasks fell back to asyncio.run() instead
        of using the warm event loop. High counts may indicate missing
        proper pool initialization.

    Note:
        This is a process-local counter. Each worker maintains its own count.
    """
    with _fallback_lock:
        return _fallback_count


def increment_fallback_count() -> int:
    """Thread-safely increment and return the fallback counter.

    Returns:
        The new counter value after incrementing.

    Note:
        Used internally to track async task execution patterns.
        Higher values suggest suboptimal event loop usage.
    """
    global _fallback_count
    with _fallback_lock:
        _fallback_count += 1
        return _fallback_count


@dataclass(kw_only=True)
class ProcessPoolManager:
    """Instance-based manager for sync and async process pools with context manager support.

    Provides thread-safe process pool management with automatic cleanup.
    Implements 2025 best practices for safe multiprocessing:
    - Uses 'spawn' context by default (safer than 'fork')
    - Graceful signal handling in subprocesses
    - Memory leak prevention via max_tasks_per_child
    - Proper resource cleanup via context manager

    Example (Recommended):
        ```python
        async with ProcessPoolManager() as manager:
            pool = manager.get_sync_pool()
            result = await loop.run_in_executor(pool, sync_func)
        # Pools automatically shut down
        ```

    Or manage lifecycle manually:
        ```python
        manager = ProcessPoolManager()
        await manager.initialize()
        pool = manager.get_sync_pool()
        # ... use pools ...
        await manager.shutdown()
        ```

    Attributes:
        sync_max_workers: Max workers for sync pool (default: CPU count)
        async_max_workers: Max workers for async pool (default: CPU count)
        sync_max_tasks_per_child: Tasks before worker restart (default: 100)
        async_max_tasks_per_child: Tasks before worker restart (default: 100)
        mp_context: Multiprocessing context (default: spawn for safety)
    """

    # Configuration parameters
    sync_max_workers: int | None = None
    async_max_workers: int | None = None
    sync_max_tasks_per_child: int | None = None
    async_max_tasks_per_child: int | None = None
    mp_context: multiprocessing.context.BaseContext | None = None

    # Runtime state (not part of init, created automatically)
    _sync_pool: ProcessPoolExecutor | None = field(default=None, init=False)
    _async_pool: ProcessPoolExecutor | None = field(default=None, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    async def __aenter__(self) -> Self:
        """Enter async context manager (initializes pools)."""
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Exit async context manager (shuts down pools)."""
        await self.shutdown()

    async def initialize(self) -> None:
        """Ensure both pools exist, keeping any pool already in use."""
        with self._lock:
            self._sync_pool = self._sync_pool or self._create_pool("sync")
            self._async_pool = self._async_pool or self._create_pool("async")

    def get_sync_pool(self) -> ProcessPoolExecutor:
        """Return the sync process pool, creating it on first use."""
        with self._lock:
            if self._sync_pool is None:
                self._sync_pool = self._create_pool("sync")
            return self._sync_pool

    def get_async_pool(self) -> ProcessPoolExecutor:
        """Return the process pool with warm event loops."""
        with self._lock:
            if self._async_pool is None:
                self._async_pool = self._create_pool("async")
            return self._async_pool

    def discard_broken_pool(self, pool: ProcessPoolExecutor) -> None:
        """Retire a failed executor so subsequent tasks use a fresh pool."""
        with self._lock:
            if self._sync_pool is pool:
                self._sync_pool = None
            elif self._async_pool is pool:
                self._async_pool = None
            else:
                return
        pool.shutdown(wait=False, cancel_futures=True)

    def _create_pool(self, pool_type: Literal["sync", "async"]) -> ProcessPoolExecutor:
        if pool_type == "sync":
            max_workers = self.sync_max_workers
            max_tasks_per_child = self.sync_max_tasks_per_child
            initializer = _setup_subprocess_io
        else:
            max_workers = self.async_max_workers
            max_tasks_per_child = self.async_max_tasks_per_child
            initializer = init_warm_event_loop

        worker_count = max_workers if max_workers is not None else self._get_cpu_count()
        task_limit = max_tasks_per_child or DEFAULT_MAX_TASKS_PER_CHILD
        context = self.mp_context if self.mp_context is not None else _get_safe_mp_context()
        recycle_limit = _recycle_limit(task_limit)
        if recycle_limit is None:
            logger.warning(
                "Process recycling is disabled on this Python version (CPython gh-115634)"
            )

        pool = ProcessPoolExecutor(
            max_workers=worker_count,
            max_tasks_per_child=recycle_limit,
            mp_context=context,
            initializer=initializer,
        )
        logger.info(
            "%s process pool created",
            pool_type.capitalize(),
            extra={
                "pool_size": worker_count,
                "max_tasks_per_child": recycle_limit,
                "pool_type": pool_type,
                "mp_context": context.get_start_method(),
            },
        )
        return pool

    def _get_cpu_count(self) -> int:
        """Size the default pool to available CPUs within platform limits."""
        count = getattr(os, "process_cpu_count", os.cpu_count)() or 4
        return min(count, _WINDOWS_MAX_WORKERS) if sys.platform == "win32" else count

    async def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        """Detach both pools before joining them outside the event loop."""
        with self._lock:
            pools = tuple(pool for pool in (self._sync_pool, self._async_pool) if pool is not None)
            self._sync_pool = self._async_pool = None
        if not pools:
            return

        def close_pools() -> None:
            errors: list[Exception] = []
            for pool in pools:
                try:
                    pool.shutdown(wait=wait, cancel_futures=cancel_futures)
                except Exception as error:
                    logger.exception("Error during process pool shutdown")
                    errors.append(error)
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise ExceptionGroup("Multiple errors during pool shutdown", errors)

        await asyncio.shield(asyncio.to_thread(close_pools))

    def is_initialized(self) -> bool:
        """Check if pools are initialized.

        Returns True if either sync or async pool exists, regardless of whether
        initialize() was called explicitly or pools were auto-created lazily.
        """
        with self._lock:
            return self._sync_pool is not None or self._async_pool is not None

    def get_stats(self) -> ProcessPoolStats:
        """Get pool statistics.

        Returns:
            Dict with sync/async pool status and configuration
        """
        with self._lock:
            # Get actual pool sizes (resolve None to CPU count)
            sync_pool_size = (
                self.sync_max_workers
                if self.sync_max_workers is not None
                else self._get_cpu_count()
            )
            async_pool_size = (
                self.async_max_workers
                if self.async_max_workers is not None
                else self._get_cpu_count()
            )

            sync_status: Literal["initialized", "not_initialized"] = (
                "initialized" if self._sync_pool is not None else "not_initialized"
            )
            async_status: Literal["initialized", "not_initialized"] = (
                "initialized" if self._async_pool is not None else "not_initialized"
            )

            sync_limit = self.sync_max_tasks_per_child or DEFAULT_MAX_TASKS_PER_CHILD
            async_limit = self.async_max_tasks_per_child or DEFAULT_MAX_TASKS_PER_CHILD

            return {
                "sync": PoolStats(
                    status=sync_status,
                    pool_size=sync_pool_size,
                    max_tasks_per_child=sync_limit,
                    recycling_enabled=_recycle_limit(sync_limit) is not None,
                ),
                "async": PoolStats(
                    status=async_status,
                    pool_size=async_pool_size,
                    max_tasks_per_child=async_limit,
                    recycling_enabled=_recycle_limit(async_limit) is not None,
                ),
            }


async def run_in_process_pool(
    manager: ProcessPoolManager,
    pool: ProcessPoolExecutor,
    function: Callable[..., Any],
    *args: Any,
) -> Any:
    try:
        return await asyncio.get_running_loop().run_in_executor(pool, function, *args)
    except BrokenProcessPool:
        manager.discard_broken_pool(pool)
        raise


# Process-local default instance for convenience
# Note: In multiprocessing, each process gets its own copy of this global
_default_manager: ProcessPoolManager | None = None
_default_manager_lock = threading.Lock()
_local_manager: ContextVar[ProcessPoolManager | None] = ContextVar("process_pool", default=None)


@contextmanager
def use_process_pool(manager: ProcessPoolManager) -> Iterator[None]:
    """Select the worker's pool for the lifetime of its asyncio tasks."""
    token = _local_manager.set(manager)
    try:
        yield
    finally:
        _local_manager.reset(token)


def get_default_manager() -> ProcessPoolManager:
    """Get or create default ProcessPoolManager instance for this process.

    Important: In multiprocessing contexts, each process maintains its own
    default manager instance. This is usually the desired behavior for
    process pools, but be aware that managers are not shared between processes.

    For shared state across processes, consider explicit manager passing
    or process-safe alternatives like Manager() objects.

    Returns:
        Default ProcessPoolManager instance for this process
    """
    global _default_manager
    if (manager := _local_manager.get()) is not None:
        return manager
    with _default_manager_lock:
        if _default_manager is None:
            _default_manager = ProcessPoolManager()
        return _default_manager


def set_default_manager(manager: ProcessPoolManager) -> None:
    """Set custom default manager for this process.

    Warning: In multiprocessing contexts, this only affects the current process.
    Other processes will maintain their own default managers.

    Args:
        manager: ProcessPoolManager instance to use as default in this process
    """
    global _default_manager
    with _default_manager_lock:
        _default_manager = manager
