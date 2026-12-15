"""Task configuration TypedDict.

This module provides a type-safe configuration structure for AsyncTasQ tasks
using TypedDict for flexible, dictionary-based configuration.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from asynctasq.drivers import DriverType
    from asynctasq.drivers.base_driver import BaseDriver


class TaskConfig(TypedDict, total=False):
    """Type-safe task configuration dictionary.

    Set these optional fields in a task class's config dictionary.

    Examples
    --------
    Define task defaults using class-level configuration:

    >>> class SendEmailTask(AsyncTask):
    ...     config: TaskConfig = {
    ...         "queue": "emails",
    ...         "max_attempts": 5,
    ...         "timeout": 30,
    ...     }

    Override specific settings:

    >>> class ProcessData(AsyncProcessTask):
    ...     config: TaskConfig = {
    ...         "queue": "cpu_intensive",
    ...         "max_attempts": 3,
    ...         "retry_delay": 120,
    ...         "timeout": 600,
    ...     }

    Attributes
    ----------
    queue : str, optional
        Queue name for task dispatch (default: "default")
    max_attempts : int, optional
        Maximum total attempts including initial execution (default: 3)
    retry_delay : int, optional
        Base retry delay in seconds (default: 60)
    timeout : int | None, optional
        Seconds before the worker requests cancellation (default: None)
    visibility_timeout : int, optional
        Delivery lease in seconds for Redis, PostgreSQL, MySQL, and SQS (default: 3600)
    driver : DriverType | BaseDriver | None, optional
        Optional driver override for routing this task to a specific backend (default: None)
    correlation_id : str | None, optional
        Optional correlation ID of up to 128 printable ASCII characters.
        Tasks dispatched within an attempt inherit its ID unless they supply their own.

    Notes
    -----
    Queue name, attempt limit, retry delay, and both timeouts can also be set
    through method chaining. Set the visibility timeout above expected
    execution and settlement time.
    """

    queue: NotRequired[str]
    max_attempts: NotRequired[int]
    retry_delay: NotRequired[int]
    timeout: NotRequired[int | None]
    visibility_timeout: NotRequired[int]
    driver: NotRequired[DriverType | BaseDriver | None]
    correlation_id: NotRequired[str | None]
