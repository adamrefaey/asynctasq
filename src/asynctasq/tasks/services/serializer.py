"""Encode task messages and validate them before resolving application code."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import hmac
import inspect
from sys import maxsize
from typing import TYPE_CHECKING, Any, cast

from asynctasq.config import DEFAULT_MAX_TASK_PAYLOAD_BYTES
from asynctasq.serializers.base_serializer import BaseSerializer, InvalidTaskPayload
from asynctasq.serializers.msgspec_serializer import MsgspecSerializer
from asynctasq.tasks.context import _correlation_id, _traceparent, get_task_context
from asynctasq.tasks.core.base_task import RESERVED_NAMES, BaseTask
from asynctasq.tasks.services.function_resolver import loaded_module_member, wire_module_name
from asynctasq.tasks.services.task_info_converter import TaskInfoConverter
from asynctasq.tasks.types.sync_process_task import SyncProcessTask
from asynctasq.tasks.utils.type_guards import is_function_task_class, is_function_task_instance

if TYPE_CHECKING:
    from asynctasq.config import Config
    from asynctasq.core.models import TaskInfo
    from asynctasq.tasks.core.task_config import TaskConfig
    from asynctasq.tasks.types.function_task import TaskFunctionWrapper

_SIGNATURE_PREFIX = b"ASYNCTASQ\x00\x01"
_SIGNATURE_END = len(_SIGNATURE_PREFIX) + 32
_CONFIG_FIELDS = ("max_attempts", "retry_delay", "timeout", "visibility_timeout")
_VOLATILE_FIELDS = frozenset(
    {"task_id", "current_attempt", "dispatched_at", "correlation_id", "traceparent"}
)
_FUNCTION_RESERVED_NAMES = RESERVED_NAMES | {"func", "args", "kwargs", "use_process"}


class TaskSerializer:
    """Serialize messages for the worker and monitoring service."""

    def __init__(
        self, serializer: BaseSerializer | None = None, *, config: Config | None = None
    ) -> None:
        """Initialize with optional custom serializer (defaults to MsgspecSerializer)."""
        self.serializer = serializer or MsgspecSerializer()
        self._task_info_converter = TaskInfoConverter()
        self._task_modules = config.task_modules if config is not None else None
        self._max_payload_bytes = (
            config.max_task_payload_bytes if config is not None else DEFAULT_MAX_TASK_PAYLOAD_BYTES
        )
        key = config.task_signing_key if config is not None else None
        self._signer = (
            hmac.new(bytes.fromhex(key.get_secret_value()), _SIGNATURE_PREFIX, "sha256")
            if key is not None
            else None
        )

    @classmethod
    def _for_local_process(cls) -> TaskSerializer:
        """Make a codec for the private process pool pipe after broker validation."""
        codec = cls()
        codec._max_payload_bytes = maxsize
        return codec

    def serialize(
        self, task: BaseTask, *, queue_name: str | None = None, traceparent: str | None = None
    ) -> bytes:
        """Serialize a task and apply its configured signature and size limit."""
        return self._seal(self.serializer.serialize(self._envelope(task, queue_name, traceparent)))

    def _envelope(
        self, task: BaseTask, queue_name: str | None, traceparent: str | None = None
    ) -> dict[str, Any]:
        config = task.config
        dispatched_at = task._dispatched_at
        metadata: dict[str, Any] = {
            "task_id": task._task_id,
            "current_attempt": task._current_attempt,
            "dispatched_at": dispatched_at.isoformat() if dispatched_at else None,
            "queue": queue_name if queue_name is not None else config.get("queue"),
            "max_attempts": config.get("max_attempts"),
            "retry_delay": config.get("retry_delay"),
            "timeout": config.get("timeout"),
            "visibility_timeout": config.get("visibility_timeout"),
        }
        correlation = config.get("correlation_id")
        if correlation is None and task.current_attempt == 0 and (parent := get_task_context()):
            correlation = parent.correlation_id
        if (correlation := _correlation_id(correlation)) is not None:
            metadata["correlation_id"] = correlation
        if self._signer is not None and (trace := _traceparent(traceparent or task._traceparent)):
            metadata["traceparent"] = trace

        params: dict[str, Any]
        if is_function_task_instance(task):
            func = task.func
            func_module = wire_module_name(func.__module__)
            func_name = func.__name__
            if self._resolve_task_function(func_module, func_name).__wrapped__ is not func:
                raise InvalidTaskPayload("Function must be defined with @task at module scope")
            params = {"args": task.args, "kwargs": task.kwargs}
            metadata["func_module"] = func_module
            metadata["func_name"] = func_name
        else:
            params = {
                key: value
                for key, value in vars(task).items()
                if key and key != "config" and not key.startswith("_") and not callable(value)
            }

        task_type = type(task)
        return {
            "class": f"{wire_module_name(task_type.__module__)}.{task_type.__name__}",
            "params": params,
            "metadata": metadata,
        }

    def _seal(self, data: bytes) -> bytes:
        if self._signer is None:
            self._check_size(len(data))
            return data
        self._check_size(len(data) + _SIGNATURE_END)
        return b"".join((_SIGNATURE_PREFIX, self._signature(data), data))

    def _durable_message(
        self,
        task: BaseTask,
        queue_name: str,
        execution_options: dict[str, Any],
        *,
        keyed: bool,
        traceparent: str | None = None,
    ) -> tuple[bytes, str, bytes | None]:
        envelope = self._envelope(task, queue_name, traceparent)
        serializer = self.serializer
        metadata = envelope["metadata"]
        metadata["current_attempt"] = 0
        body = serializer.serialize(envelope)
        payload = self._seal(body)
        task_name = envelope["class"]
        if "func_module" in metadata:
            task_name = f"{metadata['func_module']}.{metadata['func_name']}"

        if not keyed:
            return payload, task_name, None

        stable_metadata = {
            key: value for key, value in metadata.items() if key not in _VOLATILE_FIELDS
        }
        stable_metadata.update(execution_options)
        if type(serializer) is MsgspecSerializer:
            encoded = serializer._stable_bytes(body, stable_metadata)
        else:
            encoded = serializer.serialize({**envelope, "metadata": stable_metadata})
        return payload, task_name, sha256(encoded).digest()

    def _signature(self, data: bytes | memoryview) -> bytes:
        assert self._signer is not None
        signature = self._signer.copy()
        signature.update(data)
        return signature.digest()

    def _check_size(self, size: int) -> None:
        if size > self._max_payload_bytes:
            raise InvalidTaskPayload("Task message exceeds the configured size limit")

    def _verified_data(self, data: bytes) -> bytes | memoryview:
        self._check_size(len(data))
        if self._signer is None:
            if data.startswith(_SIGNATURE_PREFIX):
                raise InvalidTaskPayload("A task signing key is required to read signed messages")
            return data

        if len(data) <= _SIGNATURE_END or not data.startswith(_SIGNATURE_PREFIX):
            raise InvalidTaskPayload("Task message signature is missing or invalid")
        view = memoryview(data)
        body = view[_SIGNATURE_END:]
        signature = view[len(_SIGNATURE_PREFIX) : _SIGNATURE_END]
        if not hmac.compare_digest(signature, self._signature(body)):
            raise InvalidTaskPayload("Task message signature is missing or invalid")
        return body

    async def _decode_data(self, data: bytes, queue_name: str | None) -> dict[str, Any]:
        body = self._verified_data(data)
        if type(self.serializer) is MsgspecSerializer:
            task_dict = self.serializer.decode_data(body)
        else:
            task_dict = await self.serializer.deserialize(bytes(body))
        if not isinstance(task_dict, dict):
            raise InvalidTaskPayload("Task data must be a mapping")
        if self._signer is not None and queue_name is not None:
            metadata = task_dict.get("metadata")
            if not isinstance(metadata, dict) or metadata.get("queue") != queue_name:
                raise InvalidTaskPayload("Signed task message is for a different queue")
        return task_dict

    @staticmethod
    def _resolve_task_function(module_name: str, name: str) -> TaskFunctionWrapper:
        from asynctasq.tasks.types.function_task import TaskFunctionWrapper

        try:
            wrapper = loaded_module_member(module_name, name)
        except (ImportError, AttributeError) as exc:
            raise InvalidTaskPayload(
                "Task function is unavailable; load its application module"
            ) from exc
        if not isinstance(wrapper, TaskFunctionWrapper):
            raise InvalidTaskPayload("Only functions registered with @task can run from the queue")
        return wrapper

    async def deserialize(
        self,
        task_data: bytes,
        *,
        queue_name: str | None = None,
        expected_task_id: str | None = None,
    ) -> BaseTask:
        """Deserialize bytes to task instance.

        Returns:
            Task ready for execution

        Raises:
            InvalidTaskPayload: If the envelope or task reference is invalid
        """
        task_dict = await self._decode_data(task_data, queue_name)
        class_path = task_dict.get("class")
        params = task_dict.get("params")
        metadata = task_dict.get("metadata")
        if (
            not isinstance(class_path, str)
            or not isinstance(params, dict)
            or not isinstance(metadata, dict)
        ):
            raise InvalidTaskPayload("Task class, parameters, or metadata is missing or invalid")
        module_name, _, class_name = class_path.rpartition(".")
        if not module_name or not class_name.isidentifier():
            raise InvalidTaskPayload("Invalid class path format (expected module.ClassName)")
        if any(not isinstance(key, str) or not key or key.startswith("_") for key in params):
            raise InvalidTaskPayload("Invalid task parameter name")

        task_id = metadata.get("task_id")
        if task_id is not None and (
            not isinstance(task_id, str) or len(task_id) > 256 or not task_id.isprintable()
        ):
            raise InvalidTaskPayload("Invalid task ID")
        if queue_name is not None and task_id is None:
            raise InvalidTaskPayload("Task ID is required")
        if expected_task_id is not None and task_id != expected_task_id:
            raise InvalidTaskPayload("Task ID does not match the claimed job")
        current_attempt = metadata.get("current_attempt", 0)
        if type(current_attempt) is not int or current_attempt < 0:
            raise InvalidTaskPayload("Invalid task attempt count")
        config_overrides: dict[str, Any] = {}
        for field in _CONFIG_FIELDS:
            value = metadata.get(field)
            if value is not None:
                if type(value) is not int or value < 0:
                    raise InvalidTaskPayload(f"Invalid {field} in task metadata")
                config_overrides[field] = value
        if "timeout" in metadata and metadata["timeout"] is None:
            config_overrides["timeout"] = None
        queue = metadata.get("queue")
        if queue is not None and (not isinstance(queue, str) or not queue.isprintable()):
            raise InvalidTaskPayload("Invalid queue in task metadata")
        if queue_name or queue:
            config_overrides["queue"] = queue_name or queue
        if (correlation := _correlation_id(metadata.get("correlation_id"))) is not None:
            config_overrides["correlation_id"] = correlation
        try:
            task_class = loaded_module_member(module_name, class_name)
        except (ImportError, AttributeError) as exc:
            raise InvalidTaskPayload(
                "Task class is unavailable; load its application module"
            ) from exc
        if (
            not isinstance(task_class, type)
            or not issubclass(task_class, BaseTask)
            or inspect.isabstract(task_class)
        ):
            raise InvalidTaskPayload("Task class must be a concrete BaseTask subclass")

        if is_function_task_class(task_class):
            func_module = metadata.get("func_module")
            func_name = metadata.get("func_name")
            if (
                not isinstance(func_module, str)
                or not func_module
                or not isinstance(func_name, str)
                or not func_name.isidentifier()
            ):
                raise InvalidTaskPayload(
                    "FunctionTask missing func_module or func_name in metadata"
                )
            wrapper = self._resolve_task_function(func_module, func_name)
            args = params.get("args", ())
            kwargs = params.get("kwargs", {})
            if (
                not isinstance(args, (list, tuple))
                or not isinstance(kwargs, dict)
                or any(not isinstance(key, str) or key.startswith("_") for key in kwargs)
                or not _FUNCTION_RESERVED_NAMES.isdisjoint(kwargs)
            ):
                raise InvalidTaskPayload("Invalid FunctionTask arguments")
            if type(self.serializer) is MsgspecSerializer:
                kwargs = await self.serializer.restore_params({"args": args, **kwargs})
                args = kwargs.pop("args")
            task = wrapper(*args, **kwargs)
        else:
            if not RESERVED_NAMES.isdisjoint(params):
                raise InvalidTaskPayload("Task parameters contain a reserved name")
            if type(self.serializer) is MsgspecSerializer:
                params = await self.serializer.restore_params(params)
            try:
                task = task_class(**params)
            except (TypeError, ValueError, AttributeError) as exc:
                raise InvalidTaskPayload(
                    "Task constructor rejected the message parameters"
                ) from exc
            if self._task_modules is not None and isinstance(task, SyncProcessTask):
                task._process_task_modules = self._task_modules

        task._task_id = task_id
        task._current_attempt = current_attempt
        if self._signer is not None:
            task._traceparent = _traceparent(metadata.get("traceparent"))

        # Parse dispatched_at
        dispatched_at_str = metadata.get("dispatched_at")
        if dispatched_at_str:
            try:
                task._dispatched_at = datetime.fromisoformat(dispatched_at_str)
            except (ValueError, TypeError):
                task._dispatched_at = None
        else:
            task._dispatched_at = None

        task.config = cast("TaskConfig", {**task.config, **config_overrides})

        return task

    async def to_task_info(
        self, raw_bytes: bytes, queue_name: str | None, status: str | None
    ) -> TaskInfo:
        """Convert raw bytes to TaskInfo (delegates to TaskInfoConverter).

        Returns:
            TaskInfo model with extracted metadata
        """
        try:
            task_dict = await self._decode_data(raw_bytes, queue_name)
            return self._task_info_converter.convert(task_dict, queue_name, status)
        except Exception:
            return self._task_info_converter.unknown_task(queue_name, status)

    async def get_task_id(self, raw_bytes: bytes, queue_name: str) -> str | None:
        """Read an ID for a repository lookup without restoring task arguments."""
        try:
            data = await self._decode_data(raw_bytes, queue_name)
            metadata = data.get("metadata", data)
            task_id = metadata.get("task_id", metadata.get("id"))
        except Exception:
            return None
        return task_id if isinstance(task_id, str) else None
