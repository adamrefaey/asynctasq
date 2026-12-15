"""Context and progress scoped to one managed execution attempt."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    type _ProgressWriter = Callable[[int], Awaitable[bool]]

_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}")


@dataclass(frozen=True, slots=True)
class TaskContext:
    """Identifiers for the active attempt. Correlation IDs are diagnostic metadata."""

    task_id: str
    queue: str
    attempt: int
    correlation_id: str | None = None


@dataclass(slots=True)
class _Attempt:
    context: TaskContext
    loop: asyncio.AbstractEventLoop
    progress: _ProgressWriter | None
    active: bool = True


_current_attempt: ContextVar[_Attempt | None] = ContextVar("asynctasq_attempt", default=None)


def get_task_context() -> TaskContext | None:
    """Return the active task context inside managed execution."""
    attempt = _current_attempt.get()
    return attempt.context if attempt is not None and attempt.active else None


async def report_progress(percent: int) -> bool:
    """Persist a percentage for a live native async PostgreSQL attempt.

    Return False if the claim has expired or cancellation prevents further progress.
    """
    if type(percent) is not int or not 0 <= percent <= 100:
        raise ValueError("Task progress must be an integer from 0 to 100")
    attempt = _current_attempt.get()
    if (
        attempt is None
        or not attempt.active
        or attempt.progress is None
        or attempt.loop is not asyncio.get_running_loop()
    ):
        raise RuntimeError("Progress reporting requires a native async PostgreSQL task attempt")
    return await attempt.progress(percent)


@contextmanager
def _bind_attempt(context: TaskContext, writer: _ProgressWriter | None) -> Iterator[None]:
    attempt = _Attempt(context, asyncio.get_running_loop(), writer)
    token = _current_attempt.set(attempt)
    try:
        yield
    finally:
        attempt.active = False
        _current_attempt.reset(token)


def _correlation_id(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= 128 and value.isascii() and value.isprintable():
        return value
    return None


def _traceparent(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 55:
        match = _TRACEPARENT.fullmatch(value)
        if match is not None and int(match[1], 16) and int(match[2], 16):
            return value
    return None
