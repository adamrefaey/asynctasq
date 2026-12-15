"""Unit tests for TaskSerializer.

Testing Strategy:
- pytest 9.0.1 with asyncio_mode="auto"
- Test serialization/deserialization of BaseTask subclasses
- Test FunctionTask serialization with func metadata
- Test edge cases: __main__ modules, missing func metadata
- Test config restoration and metadata preservation
"""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import AsyncMock

from msgspec import msgpack
from pydantic import SecretStr
from pytest import MonkeyPatch, main, mark, raises

from asynctasq.config import Config
from asynctasq.serializers import msgspec_serializer
from asynctasq.serializers.base_serializer import BaseSerializer, InvalidTaskPayload
from asynctasq.serializers.hooks import AsyncTypeHook
from asynctasq.serializers.msgspec_serializer import MsgspecSerializer
from asynctasq.tasks import AsyncTask, SyncTask
from asynctasq.tasks import task as queued_task
from asynctasq.tasks.core.task_config import TaskConfig
from asynctasq.tasks.services.serializer import TaskSerializer
from asynctasq.tasks.types.function_task import FunctionTask


@queued_task
def sample_function(
    value: int | str | dict[str, str], *, b: str = "test", indent: int = 0
) -> int | str | dict[str, str]:
    return value


class SimpleAsyncTask(AsyncTask):
    """Simple async task for testing serialization."""

    config: TaskConfig = {"queue": "test-queue", "max_attempts": 5, "timeout": 60}

    def __init__(self, value: str, count: int = 1) -> None:
        super().__init__()
        self.value = value
        self.count = count

    async def execute(self) -> str:
        return f"{self.value}_{self.count}"


class SimpleSyncTask(SyncTask):
    """Simple sync task for testing serialization."""

    def __init__(self, x: int, y: int) -> None:
        super().__init__()
        self.x = x
        self.y = y

    def execute(self) -> int:
        return self.x + self.y


@mark.unit
class TestTaskSerializerSerialize:
    """Test TaskSerializer.serialize() method."""

    def test_serialize_async_task(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("hello", count=42)
        task._task_id = "task-123"
        task._current_attempt = 2
        task._dispatched_at = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

        # Act
        result = serializer.serialize(task)

        # Assert
        assert isinstance(result, bytes)
        assert b"SimpleAsyncTask" in result
        assert b"task-123" in result
        assert b"hello" in result

    def test_serialize_sync_task(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleSyncTask(x=10, y=20)
        task._task_id = "sync-task-456"

        # Act
        result = serializer.serialize(task)

        # Assert
        assert isinstance(result, bytes)
        assert b"SimpleSyncTask" in result
        assert b"sync-task-456" in result

    def test_serialize_function_task(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = sample_function(10, b="test")
        task._task_id = "func-task-789"

        # Act
        result = serializer.serialize(task)

        # Assert
        assert isinstance(result, bytes)
        assert b"FunctionTask" in result
        assert b"func-task-789" in result
        assert b"sample_function" in result

    def test_keyed_durable_submission_encodes_once_with_the_v1_fingerprint(
        self, monkeypatch: MonkeyPatch
    ) -> None:
        codec = MsgspecSerializer()
        serializer = TaskSerializer(codec)
        task = sample_function({"second": "value", "first": "value"})
        options = {"delay": 30, "max_attempts": 2, "retry_strategy": "fixed"}
        comparison = serializer._envelope(task, "test-queue")
        for key in ("task_id", "current_attempt", "dispatched_at"):
            del comparison["metadata"][key]
        comparison["metadata"].update(options)
        encoded = msgpack.decode(codec.serialize(comparison))
        expected = sha256(msgpack.encode(msgspec_serializer._canonical_msgpack(encoded))).digest()

        calls = 0
        serialize = MsgspecSerializer.serialize

        def count_calls(self, obj):
            nonlocal calls
            calls += 1
            return serialize(self, obj)

        monkeypatch.setattr(MsgspecSerializer, "serialize", count_calls)
        _, _, fingerprint = serializer._durable_message(task, "test-queue", options, keyed=True)
        assert fingerprint == expected
        assert calls == 1

    def test_serialize_preserves_config(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("test")
        task._task_id = "config-task"
        task.config["queue"] = "custom-queue"
        task.config["max_attempts"] = 10

        # Act
        result = serializer.serialize(task)

        # Assert
        assert b"custom-queue" in result

    def test_serialize_handles_none_dispatched_at(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("test")
        task._task_id = "no-dispatch"
        task._dispatched_at = None

        # Act
        result = serializer.serialize(task)

        # Assert
        assert isinstance(result, bytes)


@mark.unit
class TestTaskSerializerDeserialize:
    """Test TaskSerializer.deserialize() method."""

    @mark.asyncio
    async def test_deserialize_async_task(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        original = SimpleAsyncTask("world", count=99)
        original._task_id = "deserialize-123"
        original._current_attempt = 3
        original._dispatched_at = datetime(2025, 6, 15, 8, 30, 0, tzinfo=UTC)

        serialized = serializer.serialize(original)

        # Act
        result = await serializer.deserialize(serialized)

        # Assert
        assert isinstance(result, SimpleAsyncTask)
        assert result._task_id == "deserialize-123"
        assert result._current_attempt == 3
        assert result.value == "world"
        assert result.count == 99
        assert result._dispatched_at == datetime(2025, 6, 15, 8, 30, 0, tzinfo=UTC)

    @mark.asyncio
    async def test_deserialize_sync_task(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        original = SimpleSyncTask(x=5, y=7)
        original._task_id = "sync-deserialize"

        serialized = serializer.serialize(original)

        # Act
        result = await serializer.deserialize(serialized)

        # Assert
        assert isinstance(result, SimpleSyncTask)
        assert result.x == 5
        assert result.y == 7

    @mark.asyncio
    async def test_deserialize_function_task(self) -> None:
        # Arrange - use a module-level function that can be resolved
        # Local functions inside test methods cannot be deserialized
        # because they're not accessible at module level
        serializer = TaskSerializer(MsgspecSerializer())
        original = sample_function("/tmp")
        original._task_id = "func-deserialize"

        serialized = serializer.serialize(original)

        # Act
        result = await serializer.deserialize(serialized)

        # Assert
        assert isinstance(result, FunctionTask)
        assert result._task_id == "func-deserialize"
        assert result.args == ("/tmp",)

    @mark.asyncio
    async def test_deserialize_restores_config(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        original = SimpleAsyncTask("config-test")
        original._task_id = "config-deserialize"
        original.config["queue"] = "restored-queue"
        original.config["max_attempts"] = 7
        original.config["retry_delay"] = 30
        original.config["timeout"] = 120
        original.config["visibility_timeout"] = 7200

        serialized = serializer.serialize(original)

        # Act
        result = await serializer.deserialize(serialized)

        # Assert
        assert result.config.get("queue") == "restored-queue"
        assert result.config.get("max_attempts") == 7
        assert result.config.get("retry_delay") == 30
        assert result.config.get("timeout") == 120
        assert result.config.get("visibility_timeout") == 7200

    @mark.asyncio
    async def test_deserialize_handles_none_dispatched_at(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        original = SimpleAsyncTask("no-dispatch")
        original._task_id = "no-dispatch-deserialize"
        original._dispatched_at = None

        serialized = serializer.serialize(original)

        # Act
        result = await serializer.deserialize(serialized)

        # Assert
        assert result._dispatched_at is None

    @mark.asyncio
    async def test_deserialize_handles_invalid_dispatched_at(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        # Manually create task data with invalid dispatched_at
        task_data = {
            "class": f"{SimpleAsyncTask.__module__}.SimpleAsyncTask",
            "params": {"value": "test", "count": 1},
            "metadata": {
                "task_id": "invalid-date",
                "current_attempt": 0,
                "dispatched_at": "not-a-valid-date",
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                "visibility_timeout": 3600,
            },
        }
        serialized = MsgspecSerializer().serialize(task_data)

        # Act
        result = await serializer.deserialize(serialized)

        # Assert
        assert result._dispatched_at is None


@mark.unit
class TestTaskSerializerRoundTrip:
    """Test full serialization/deserialization roundtrip."""

    @mark.asyncio
    async def test_roundtrip_preserves_all_attributes(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        original = SimpleAsyncTask("roundtrip", count=123)
        original._task_id = "roundtrip-task"
        original._current_attempt = 5
        original._dispatched_at = datetime(2025, 12, 25, 0, 0, 0, tzinfo=UTC)
        original.config["queue"] = "special-queue"
        original.config["max_attempts"] = 10
        original.config["timeout"] = 300

        # Act
        serialized = serializer.serialize(original)
        restored = await serializer.deserialize(serialized)

        # Assert
        assert restored._task_id == original._task_id
        assert restored._current_attempt == original._current_attempt
        assert restored._dispatched_at == original._dispatched_at
        assert isinstance(restored, SimpleAsyncTask)
        assert restored.value == original.value
        assert restored.count == original.count
        assert restored.config.get("queue") == original.config.get("queue")
        assert restored.config.get("max_attempts") == original.config.get("max_attempts")
        assert restored.config.get("timeout") == original.config.get("timeout")

    @mark.asyncio
    async def test_roundtrip_function_task_with_kwargs(self) -> None:
        # Arrange - use a module-level function
        # Local functions inside test methods cannot be deserialized
        serializer = TaskSerializer(MsgspecSerializer())
        original = sample_function({"key": "value"}, indent=2)
        original._task_id = "complex-func"

        # Act
        serialized = serializer.serialize(original)
        restored = await serializer.deserialize(serialized)

        # Assert
        assert isinstance(restored, FunctionTask)
        assert restored.args == ({"key": "value"},)
        assert restored.kwargs == {"indent": 2}


@mark.unit
class TestTaskSerializerEdgeCases:
    """Test edge cases and error conditions."""

    @mark.asyncio
    async def test_deserialize_function_task_missing_func_module_raises(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        # Create task data without func_module
        task_data = {
            "class": f"{FunctionTask.__module__}.FunctionTask",
            "params": {"args": (), "kwargs": {}},
            "metadata": {
                "task_id": "bad-func",
                "current_attempt": 0,
                "dispatched_at": None,
                "queue": "default",
                "max_attempts": 3,
                "retry_delay": 60,
                "timeout": None,
                "visibility_timeout": 3600,
                # Missing func_module and func_name
            },
        }
        serialized = MsgspecSerializer().serialize(task_data)

        # Act & Assert
        with raises(ValueError, match="FunctionTask missing func_module or func_name"):
            await serializer.deserialize(serialized)

    @mark.asyncio
    async def test_to_task_info_delegates_to_converter(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("info-test")
        task._task_id = "info-task-id"
        task._dispatched_at = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)

        serialized = serializer.serialize(task)

        # Act
        result = await serializer.to_task_info(serialized, "info-queue", "pending")

        # Assert
        assert result.id == "info-task-id"
        assert result.name == "SimpleAsyncTask"
        assert result.queue == "info-queue"

    def test_serialize_filters_private_attributes(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("private-test")
        task._task_id = "private-task"
        task._some_internal_attr = "should-not-serialize"  # type: ignore[attr-defined]

        # Act
        result = serializer.serialize(task)

        # Assert
        # Private attributes starting with _ should not be in params
        assert b"_some_internal_attr" not in result

    def test_serialize_filters_callable_attributes(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("callable-test")
        task._task_id = "callable-task"

        # Add a method-like callable (shouldn't be serialized)
        task.custom_method = lambda: None  # type: ignore[attr-defined]

        # Act
        result = serializer.serialize(task)

        # Assert
        assert b"custom_method" not in result


@mark.unit
class TestTaskSerializerMainModule:
    """Test serialization with __main__ modules (normalized to __main__)."""

    @mark.asyncio
    async def test_serialize_normalizes_asynctasq_main_module(self) -> None:
        # Arrange
        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("main-test")
        task._task_id = "main-task"

        # Simulate the task class coming from an __asynctasq_main_ module
        original_module = task.__class__.__module__

        # Act
        serialized = serializer.serialize(task)

        # Assert - module name should be preserved as-is (not __asynctasq_main_)
        # since SimpleAsyncTask is from the test module
        assert original_module.encode() in serialized

    @mark.asyncio
    async def test_serialize_task_from_asynctasq_main_module(self) -> None:
        """Test that __asynctasq_main_ prefix is normalized to __main__."""
        from unittest.mock import patch

        serializer = TaskSerializer(MsgspecSerializer())
        task = SimpleAsyncTask("asynctasq-main-test")
        task._task_id = "asynctasq-main-task"

        # Patch the module name to simulate __asynctasq_main_ module
        with patch.object(task.__class__, "__module__", "__asynctasq_main_12345__"):
            serialized = serializer.serialize(task)

        # Assert - module name should be normalized to __main__
        assert b"__main__.SimpleAsyncTask" in serialized
        assert b"__asynctasq_main_" not in serialized


@mark.unit
@mark.asyncio
async def test_signed_task_is_authenticated_for_execution_and_inspection() -> None:
    config = Config(task_signing_key=SecretStr("12" * 32))
    serializer = TaskSerializer(config=config)
    task = SimpleAsyncTask("hello")
    task._task_id = "signed-task"
    raw = serializer.serialize(task, queue_name="inbound")
    tampered = raw[:-1] + bytes([raw[-1] ^ 1])

    assert (await serializer.deserialize(raw, queue_name="inbound"))._task_id == "signed-task"
    assert await serializer.get_task_id(raw, "inbound") == "signed-task"
    assert (await serializer.to_task_info(raw, "inbound", "pending")).id == "signed-task"
    for payload, queue in [(tampered, "inbound"), (raw, "other")]:
        with raises(InvalidTaskPayload):
            await serializer.deserialize(payload, queue_name=queue)
        assert await serializer.get_task_id(payload, queue) is None
        assert (await serializer.to_task_info(payload, queue, "pending")).id == "unknown"


@mark.asyncio
async def test_signed_context_round_trips_without_changing_submission_identity() -> None:
    serializer = TaskSerializer(config=Config(task_signing_key=SecretStr("15" * 32)))
    task = SimpleAsyncTask("hello")
    task._task_id = "signed-context"
    legacy, _, original = serializer._durable_message(task, "inbound", {}, keyed=True)
    traceparent = "00-11111111111111111111111111111111-2222222222222222-01"
    task.config["correlation_id"] = "request-1"
    raw, _, fingerprint = serializer._durable_message(
        task, "inbound", {}, keyed=True, traceparent=traceparent
    )
    assert fingerprint == original
    old = await serializer.deserialize(legacy, queue_name="inbound")
    restored = await serializer.deserialize(raw, queue_name="inbound")
    assert old._traceparent is None and old.config.get("correlation_id") is None
    assert restored.config.get("correlation_id") == "request-1"
    assert restored._traceparent == traceparent
    retry = await serializer.deserialize(serializer.serialize(restored, queue_name="inbound"))
    assert retry.config.get("correlation_id") == "request-1"
    assert retry._traceparent == traceparent
    with raises(InvalidTaskPayload, match="signature"):
        await serializer.deserialize(raw.replace(b"request-1", b"request-2"), queue_name="inbound")


@mark.asyncio
async def test_wire_context_is_bounded_and_unsigned_trace_context_is_ignored() -> None:
    unsigned = TaskSerializer()
    task = SimpleAsyncTask("hello")
    payload = msgpack.decode(unsigned.serialize(task))
    traceparent = "00-11111111111111111111111111111111-2222222222222222-01"
    payload["metadata"].update(correlation_id="x" * 129, traceparent=traceparent)
    restored = await unsigned.deserialize(msgpack.encode(payload))
    assert restored._traceparent is None and restored.config.get("correlation_id") is None

    signed = TaskSerializer(config=Config(task_signing_key=SecretStr("15" * 32)))
    payload["metadata"].update(
        correlation_id="request\n", traceparent=traceparent.replace("1", "0")
    )
    restored = await signed.deserialize(signed._seal(msgpack.encode(payload)))
    assert restored._traceparent is None and restored.config.get("correlation_id") is None


@mark.unit
@mark.asyncio
async def test_invalid_messages_are_rejected_before_calling_custom_decoder() -> None:
    custom_serializer = AsyncMock(spec=BaseSerializer)
    serializer = TaskSerializer(
        custom_serializer,
        config=Config(task_signing_key=SecretStr("12" * 32), max_task_payload_bytes=128),
    )
    for raw in (b"unsigned message", b"X" * 129):
        with raises(InvalidTaskPayload):
            await serializer.deserialize(raw, queue_name="inbound")
        assert await serializer.get_task_id(raw, "inbound") is None
    custom_serializer.deserialize.assert_not_awaited()


@mark.unit
@mark.asyncio
async def test_function_arguments_share_the_async_reference_limit(monkeypatch: MonkeyPatch) -> None:
    decode = AsyncMock(return_value="resolved")

    class ReferenceHook(AsyncTypeHook[str]):
        type_key = "reference"

        def can_encode(self, obj: object) -> bool:
            return False

        def encode(self, obj: str) -> dict[str, str]:
            return {self.type_key: obj}

        async def decode_async(self, data: dict[str, str]) -> str:
            return await decode(data)

    codec = MsgspecSerializer()
    codec.register_hook(ReferenceHook())
    serializer = TaskSerializer(codec)
    wire = serializer.serialize(sample_function({"reference": "one"}, b="test"))
    message = codec.decode_data(wire)
    message["params"]["kwargs"]["b"] = {"reference": "two"}
    monkeypatch.setattr(msgspec_serializer, "_MAX_ASYNC_REFERENCES", 1)

    with raises(InvalidTaskPayload, match="Too many asynchronous references"):
        await serializer.deserialize(codec.serialize(message))
    decode.assert_not_called()


@mark.unit
@mark.parametrize(
    ("overrides", "queue", "error"),
    [
        ({"params": {"_private": "value"}}, None, "Invalid task parameter name"),
        ({"metadata": {"task_id": 17}}, None, "Invalid task ID"),
        ({"metadata": {}}, "test-queue", "Task ID is required"),
        ({"metadata": {"current_attempt": -1}}, None, "Invalid task attempt count"),
        ({"metadata": {"max_attempts": -1}}, None, "Invalid max_attempts"),
        ({"metadata": {"queue": "bad\nqueue"}}, None, "Invalid queue in task metadata"),
        ({"class": f"{__name__}.MissingTask"}, None, "Task class is unavailable"),
        ({"class": "asynctasq.tasks.AsyncTask"}, None, "must be a concrete BaseTask"),
        ({"params": {"config": "bad"}}, None, "Task parameters contain a reserved name"),
        ({"params": {"unexpected": "value"}}, None, "Task constructor rejected"),
    ],
)
@mark.asyncio
async def test_task_serializer_rejects_invalid_envelopes(
    overrides: dict[str, object], queue: str | None, error: str
) -> None:
    codec = MsgspecSerializer()
    message = {
        "class": f"{__name__}.SimpleAsyncTask",
        "params": {"value": "hello"},
        "metadata": {},
        **overrides,
    }
    with raises(InvalidTaskPayload, match=error):
        await TaskSerializer(codec).deserialize(codec.serialize(message), queue_name=queue)


@mark.unit
@mark.asyncio
async def test_signed_task_requires_a_key_to_read() -> None:
    signed = TaskSerializer(config=Config(task_signing_key=SecretStr("12" * 32)))
    data = signed.serialize(SimpleAsyncTask("hello"))

    with raises(InvalidTaskPayload, match="signing key is required"):
        await TaskSerializer(config=Config(task_signing_key=None)).deserialize(data)


@mark.unit
@mark.asyncio
async def test_task_serializer_rejects_non_mapping_custom_decoder_result() -> None:
    codec = AsyncMock(spec=BaseSerializer)
    codec.deserialize.return_value = []

    with raises(InvalidTaskPayload, match="must be a mapping"):
        await TaskSerializer(codec).deserialize(b"test")


@mark.unit
@mark.asyncio
async def test_deserialization_rejects_invalid_function_arguments() -> None:
    codec = MsgspecSerializer()
    serializer = TaskSerializer(codec)
    message = codec.decode_data(serializer.serialize(sample_function(17)))
    message["params"]["args"] = "invalid"

    with raises(InvalidTaskPayload, match="Invalid FunctionTask arguments"):
        await serializer.deserialize(codec.serialize(message))


@mark.unit
def test_serialization_rejects_a_function_that_no_longer_matches_its_wrapper(
    monkeypatch: MonkeyPatch,
) -> None:
    task = sample_function(17)
    monkeypatch.setattr(sample_function, "__wrapped__", lambda: None)

    with raises(InvalidTaskPayload, match="module scope"):
        TaskSerializer().serialize(task)


if __name__ == "__main__":
    main([__file__, "-s", "-m", "unit"])
