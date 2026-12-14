"""Track a live durable job independently of its execution timeout."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from asynctasq.drivers._jobs import JobClaim, JobLease

logger = logging.getLogger(__name__)
_CANCELLATION_POLL = 1.0
_CONFIRMATION_BACKOFF = 0.1


class _LeaseStore(Protocol):
    async def lease(self, claim: JobClaim, *, renew: bool = False) -> JobLease | None: ...


class ActiveJobLease:
    def __init__(self, claim: JobClaim, store: _LeaseStore) -> None:
        self._claim = claim
        self._store = store
        self._loop = asyncio.get_running_loop()
        self._deadline = claim.deadline
        self._wake = asyncio.Event()
        self._execution: asyncio.Timeout | None = None
        self._probe_at: float | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._timer = self._loop.call_at(self._renew_at(), self._start)
        self.lost = False
        self.cancel_requested = False

    def _renew_at(self) -> float:
        return self._deadline - self._claim.visibility_timeout * (2 / 3)

    def _start(self) -> None:
        self._watcher = asyncio.create_task(self._maintain())

    def live(self) -> bool:
        return not self.lost and self._loop.time() < self._deadline

    def track(self, execution: asyncio.Timeout | None) -> None:
        self._execution = execution
        self._probe_at = self._loop.time() + _CANCELLATION_POLL if execution is not None else None
        if self.cancel_requested or not self.live():
            self._interrupt()
        if self._watcher is not None:
            self._wake.set()
        elif self._probe_at is not None and self._probe_at < self._timer.when():
            self._timer.cancel()
            self._timer = self._loop.call_at(self._probe_at, self._start)

    def _interrupt(self) -> None:
        if self._execution is not None and not self._execution.expired():
            self._execution.reschedule(self._loop.time())

    async def close(self) -> None:
        self._timer.cancel()
        if self._watcher is not None:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)

    async def _maintain(self) -> None:
        """Use the last confirmed deadline until a response proves continuing ownership."""
        confirm = False
        try:
            while self.live():
                now = self._loop.time()
                renew_at = self._renew_at()
                wake_at = max(now, renew_at)
                if confirm:
                    wake_at = min(self._deadline, now + _CONFIRMATION_BACKOFF)
                elif self._probe_at is not None and not self.cancel_requested:
                    wake_at = min(wake_at, self._probe_at)

                if wake_at > now:
                    try:
                        async with asyncio.timeout_at(wake_at):
                            await self._wake.wait()
                    except TimeoutError:
                        pass
                    else:
                        self._wake.clear()
                        continue
                if not self.live():
                    break
                try:
                    async with asyncio.timeout_at(self._deadline):
                        lease = await self._store.lease(
                            self._claim, renew=not confirm and self._loop.time() >= renew_at
                        )
                except (ConnectionError, TimeoutError):
                    # The update may have committed. A read may confirm it before our old deadline.
                    confirm = True
                    continue
                if lease is None or not self.live():
                    break
                self._deadline = lease.deadline
                confirm = False
                if self._probe_at is not None:
                    self._probe_at = self._loop.time() + _CANCELLATION_POLL
                if lease.cancel_requested and not self.cancel_requested:
                    self.cancel_requested = True
                    self._interrupt()
        except Exception:
            logger.warning("Could not maintain durable ownership for task %s", self._claim.task_id)
        self.lost = True
        self._interrupt()
