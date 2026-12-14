"""MessagePack serialization with extension types and batched ORM lookups.

Encoding prepares Python types that MessagePack cannot preserve by default.
Decoding restores extensions directly and defers registered type hooks until
the worker has validated the task envelope.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from inspect import getattr_static, isdatadescriptor
from types import GetSetDescriptorType, MemberDescriptorType
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID

from msgspec import UNSET, DecodeError
from msgspec import msgpack as msgspec_msgpack
from msgspec.msgpack import Ext

from .base_serializer import BaseSerializer, InvalidTaskPayload
from .hooks import (
    AsyncTypeHook,
    BaseOrmHook,
    HookRegistry,
    create_default_registry,
    register_orm_hooks,
)
from .hooks.orm.sqlalchemy import SQLALCHEMY_AVAILABLE, is_mapped_class

if TYPE_CHECKING:
    from msgspec.msgpack import Decoder as MsgspecDecoder
    from msgspec.msgpack import Encoder as MsgspecEncoder

# MessagePack Extension Type Codes (0-127 available)
# Using extension types provides compact binary encoding and single-walk processing
_EXT_DATETIME: Final[int] = 1
_EXT_DATE: Final[int] = 2
_EXT_UUID: Final[int] = 3
_EXT_DECIMAL: Final[int] = 4
_EXT_SET: Final[int] = 5
_EXT_FROZENSET: Final[int] = 6

_MAX_NESTED_EXTENSIONS: Final[int] = 64
_MAX_ASYNC_REFERENCES: Final[int] = 1024


# Type tuple for fast isinstance checks (single C-level check vs multiple)
_PRIMITIVES: Final[tuple[type, ...]] = (bool, int, float, str, bytes)
_CONTAINERS: Final[tuple[type, ...]] = (dict, list, tuple)
_EXTENSION_SCALARS: Final[tuple[type, ...]] = (date, UUID, Decimal)
_SET_TYPES: Final[tuple[type, ...]] = (set, frozenset)
_MISSING_FIELD = object()


@dataclass(frozen=True, slots=True)
class _PendingReference:
    index: int


def _instance_namespace(obj: Any, cls: type) -> dict[str, Any]:
    """Read instance storage even when the class exposes its own __dict__ attribute."""
    for base in cls.__mro__:
        descriptor = vars(base).get("__dict__")
        if isinstance(descriptor, GetSetDescriptorType):
            return descriptor.__get__(obj, cls)
    state = object.__getstate__(obj)
    if isinstance(state, tuple):
        state = state[0]
    return state if isinstance(state, dict) else {}


def _encode_dataclass(obj: Any, fields: dict[str, Any], enc_hook: Any) -> Any:
    """Prepare dataclass fields while preserving msgspec's native field selection."""
    cls = type(obj)
    class_namespace = vars(cls)
    # With standard attribute access, msgspec reads instance values and data descriptors.
    namespace = None
    try:
        if cls.__getattribute__ is not object.__getattribute__ or hasattr(cls, "__getattr__"):
            fields = obj.__dataclass_fields__
            if type(fields) is not dict:
                return obj
        elif isinstance(class_namespace.get("__dict__"), GetSetDescriptorType):
            namespace = obj.__dict__
        elif getattr(cls, "__dictoffset__", None) == 0:
            namespace = {}
        else:
            namespace = _instance_namespace(obj, cls)
    except Exception:
        # Let msgspec handle objects whose field storage cannot be read here.
        return obj

    encoded = {}
    for name in fields:
        if type(name) is not str:
            continue
        try:
            if namespace is None:
                value = getattr(obj, name)
            else:
                value = namespace.get(name, _MISSING_FIELD)
                if value is _MISSING_FIELD:
                    descriptor = class_namespace.get(name, _MISSING_FIELD)
                    if descriptor is _MISSING_FIELD:
                        descriptor = getattr_static(cls, name, None)
                    if not isinstance(descriptor, MemberDescriptorType) and (
                        not isdatadescriptor(descriptor) or not hasattr(type(descriptor), "__get__")
                    ):
                        continue
                    value = getattr(obj, name)
        except (AttributeError, KeyError):
            continue
        if value is not UNSET:
            encoded[name] = (
                value
                if value is None or isinstance(value, _PRIMITIVES)
                else _encode_types(value, enc_hook, native=True)
            )
    return encoded


def _encode_types(obj: Any, enc_hook: Any, native: bool = False) -> Any:
    """Prepare MessagePack extensions and ORM references.

    msgspec handles datetime/UUID/Decimal/set/frozenset natively during encoding,
    converting them to strings/lists. On schemaless decode, this loses type info.
    This function converts them to Ext objects BEFORE msgspec encoding, ensuring
    they're preserved as extension types with binary-efficient encoding.

    msgspec's enc_hook is only called for unsupported types. Walk dataclass
    fields to find mapped instances while preserving their native field encoding.

    Performance optimizations:
    - Fast path for None and primitives (most common case ~70%)
    - Type checks via tuple isinstance (single C-level check)
    - Containers only recreated when changes detected
    - Sentinel-based change detection avoids object comparisons

    Args:
        obj: The object to process
        enc_hook: The encoding hook for ORM models
        native: Preserve native msgspec encoding for values in dataclass fields

    Returns:
        Processed object (original if no changes needed, new object otherwise)
    """
    # Fast path for None (very common)
    if obj is None:
        return obj

    # Fast path for primitives (most common case - ~70% of values)
    # Use tuple isinstance for single C-level type check
    if isinstance(obj, _PRIMITIVES):
        return obj

    if not native and isinstance(obj, _EXTENSION_SCALARS):
        # datetime precedes date because datetime is a subclass of date.
        if isinstance(obj, datetime):
            return Ext(_EXT_DATETIME, obj.isoformat().encode("utf-8"))
        if isinstance(obj, date):
            return Ext(_EXT_DATE, obj.isoformat().encode("utf-8"))
        if isinstance(obj, UUID):
            return Ext(_EXT_UUID, obj.bytes)
        return Ext(_EXT_DECIMAL, str(obj).encode("utf-8"))

    if isinstance(obj, _SET_TYPES):
        processed = [_encode_types(item, enc_hook, native) for item in obj]
        if native:
            return processed
        code = _EXT_SET if isinstance(obj, set) else _EXT_FROZENSET
        nested_data = msgspec_msgpack.encode(processed, enc_hook=enc_hook)
        return Ext(code, nested_data)

    # Walk the same stored entries msgspec reads, including for container subclasses.
    if isinstance(obj, dict):
        result = obj
        for key, value in dict.items(obj):
            new_value = _encode_types(value, enc_hook, native)
            if new_value is not value:
                if result is obj:
                    result = obj.copy() if type(obj) is dict else dict(dict.items(obj))
                result[key] = new_value
        return result

    if isinstance(obj, list):
        result = obj
        for i, item in enumerate(list.__iter__(obj)):
            new_item = _encode_types(item, enc_hook, native)
            if new_item is not item:
                if result is obj:
                    result = list.copy(obj)
                result[i] = new_item
        return result

    # tuple -> convert to list for msgpack, process items
    if isinstance(obj, tuple):
        items = tuple.__iter__(obj) if native else obj
        return [_encode_types(item, enc_hook, native) for item in items]

    if not SQLALCHEMY_AVAILABLE:
        return obj

    cls = type(obj)
    fields = getattr(cls, "__dataclass_fields__", None)
    if type(fields) is dict and not issubclass(cls, Enum):
        if is_mapped_class(cls):
            reference = enc_hook(obj, allow_native=True)
            if reference is not obj:
                return reference
        return _encode_dataclass(obj, fields, enc_hook)

    return obj


# Type tuple for ext_hook decoded types (avoid re-decoding)
_EXT_DECODED_TYPES: Final[tuple[type, ...]] = (datetime, date, UUID, Decimal, set, frozenset)


def _canonical_msgpack(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _canonical_msgpack(value[key]) for key in sorted(value, key=msgspec_msgpack.encode)
        }
    if isinstance(value, list):
        return [_canonical_msgpack(item) for item in value]
    if isinstance(value, Ext) and value.code in (_EXT_SET, _EXT_FROZENSET):
        items = [_canonical_msgpack(item) for item in msgspec_msgpack.decode(value.data)]
        return Ext(value.code, msgspec_msgpack.encode(sorted(items, key=msgspec_msgpack.encode)))
    return value


def _create_enc_hook(registry: HookRegistry) -> Any:
    """Encode custom types and preserve primary-key types in ORM references."""
    find_encoder = registry.find_encoder

    def enc_hook(obj: Any, *, allow_native: bool = False) -> Any:
        hook = find_encoder(obj)
        if hook is not None:
            encoded = hook.encode(obj)
            if isinstance(hook, BaseOrmHook):
                key = hook.type_key
                primary_key = encoded.get(key)
                prepared = _encode_types(primary_key, enc_hook)
                if prepared is not primary_key:
                    encoded = {**encoded, key: prepared}
            elif allow_native:
                return _encode_types(encoded, enc_hook)
            return encoded
        if allow_native:
            return obj

        raise NotImplementedError(f"Object of type {type(obj)} is not serializable")

    return enc_hook


def _create_ext_hook() -> Any:
    """Create an extension hook for decoding Ext types back to Python objects.

    This hook is called by msgspec for MessagePack extension types.
    It restores datetime/UUID/Decimal/set/frozenset from binary Ext data.
    """

    def ext_hook(code: int, data: memoryview, depth: int = 0) -> Any:
        if code == _EXT_DATETIME:
            return datetime.fromisoformat(bytes(data).decode("utf-8"))

        if code == _EXT_DATE:
            return date.fromisoformat(bytes(data).decode("utf-8"))

        if code == _EXT_UUID:
            return UUID(bytes=bytes(data))

        if code == _EXT_DECIMAL:
            return Decimal(bytes(data).decode("utf-8"))

        if code in (_EXT_SET, _EXT_FROZENSET):
            if depth >= _MAX_NESTED_EXTENSIONS:
                raise InvalidTaskPayload("Too many nested MessagePack extensions")

            def decode_nested(nested_code: int, nested_data: memoryview) -> Any:
                return ext_hook(nested_code, nested_data, depth + 1)

            items = msgspec_msgpack.decode(data, type=list, ext_hook=decode_nested)
            return set(items) if code == _EXT_SET else frozenset(items)

        raise NotImplementedError(f"Extension type code {code} is not supported")

    return ext_hook


class MsgspecSerializer(BaseSerializer):
    """High-performance msgspec-based serializer.

    This serializer uses msgspec's MessagePack encoding with Extension Types
    for round-trip fidelity in schemaless serialization scenarios.

    Performance optimizations:
    - Reusable Encoder/Decoder instances (avoids allocation overhead)
    - MessagePack Extension Types (compact binary encoding, single-walk)
    - ext_hook for binary-efficient decoding (direct type restoration)
    - Fast-path async detection (skip overhead when no ORM models)
    - Parallel ORM fetches with asyncio.gather

    Supported types:
    - All Python primitives (int, float, str, bytes, bool, None)
    - Collections (list, dict, tuple, set, frozenset)
    - datetime.datetime, datetime.date
    - uuid.UUID
    - decimal.Decimal
    - ORM models (SQLAlchemy, Django, Tortoise) via lazy loading

    Example:
        >>> from asynctasq.serializers import MsgspecSerializer
        >>> from datetime import datetime
        >>> from decimal import Decimal
        >>> from uuid import uuid4
        >>>
        >>> serializer = MsgspecSerializer()
        >>> data = {
        ...     "params": {
        ...         "timestamp": datetime.now(),
        ...         "id": uuid4(),
        ...         "amount": Decimal("99.99"),
        ...         "tags": {"a", "b", "c"}
        ...     }
        ... }
        >>> encoded = serializer.serialize(data)
        >>> decoded = await serializer.deserialize(encoded)
    """

    __slots__ = (
        "_registry",
        "_encoder",
        "_decoder",
        "_enc_hook",
    )

    _encoder: MsgspecEncoder
    _decoder: MsgspecDecoder
    _enc_hook: Any

    def __init__(self, registry: HookRegistry | None = None) -> None:
        """Initialize serializer with optional custom registry.

        Args:
            registry: Custom hook registry. If None, uses default with all built-in hooks
                      including ORM support.
        """
        self._registry = registry or self._create_full_registry()

        # Create enc_hook for ORM models (datetime/UUID/Decimal/set/frozenset handled by pre-processing)
        self._enc_hook = _create_enc_hook(self._registry)

        # Create encoder with enc_hook for ORM models
        self._encoder = msgspec_msgpack.Encoder(enc_hook=self._enc_hook)

        self._decoder = msgspec_msgpack.Decoder(ext_hook=_create_ext_hook())

    def _create_full_registry(self) -> HookRegistry:
        """Create a registry with all built-in hooks including ORM support."""
        registry = create_default_registry()
        register_orm_hooks(registry)
        return registry

    @property
    def registry(self) -> HookRegistry:
        """Get the hook registry for custom type registration."""
        return self._registry

    @property
    def pipeline(self) -> Any:
        """Get the serialization pipeline (for API compatibility with BaseSerializer)."""
        from .hooks import SerializationPipeline

        return SerializationPipeline(self._registry)

    @property
    def hook_registry(self) -> HookRegistry:
        """Alias for registry property for API consistency."""
        return self._registry

    def serialize(self, obj: dict[str, Any]) -> bytes:
        """Serialize task data dict to msgpack bytes.

        Pre-processes data to convert datetime/UUID/Decimal/set/frozenset to
        MessagePack Extension Types. This is necessary because msgspec handles
        these types natively (converting to strings/lists) but loses type info
        on schemaless decode. Using Ext objects preserves type information with
        compact binary encoding.

        Note: Pre-processing is required because msgspec's enc_hook is only called
        for types msgspec doesn't know how to handle - it converts datetime/UUID/Decimal
        to strings before enc_hook can intercept them.

        Performance optimizations:
        - _encode_types creates new containers only when needed

        Args:
            obj: Task data dictionary to serialize

        Returns:
            Msgpack-encoded bytes
        """
        processed = _encode_types(obj, self._enc_hook)
        return self._encoder.encode(processed)

    def _stable_bytes(self, data: bytes, metadata: dict[str, Any]) -> bytes:
        """Canonicalize encoded inputs without invoking application decoding hooks."""
        envelope = msgspec_msgpack.decode(data)
        envelope["metadata"] = metadata
        return msgspec_msgpack.encode(_canonical_msgpack(envelope))

    async def deserialize(self, data: bytes) -> dict[str, Any]:
        """Deserialize msgpack bytes back to task data dict.

        Two-phase deserialization:
        1. Decode msgpack with ext_hook -> Python objects with types restored
           (datetime/UUID/Decimal/set/frozenset handled by ext_hook)
        2. Process ORM dict markers via registry hooks (_decode_sync_types)
        3. Optional async processing for ORM models

        Args:
            data: Msgpack-encoded bytes

        Returns:
            Task data dictionary with all types restored
        """
        result = self.decode_data(data)
        result = self._decode_sync_types(result)

        # Only do async processing if ORM models might be present
        if "params" in result and self._needs_async_processing(result["params"]):
            result["params"] = await self._decode_async_types(result["params"])

        return result

    def decode_data(self, data: bytes | memoryview) -> dict[str, Any]:
        """Decode MessagePack data without invoking registered hooks."""
        try:
            result = self._decoder.decode(data)
        except (
            DecodeError,
            ValueError,
            TypeError,
            ArithmeticError,
            RecursionError,
            NotImplementedError,
        ) as exc:
            raise InvalidTaskPayload("Invalid MessagePack task data") from exc
        if not isinstance(result, dict):
            raise InvalidTaskPayload("Task data must be a mapping")
        return cast(dict[str, Any], result)

    async def restore_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """Restore values in the parameter mapping after the task envelope is validated."""
        try:
            restored = params.copy()
            needs_async = False
            for key, value in params.items():
                if isinstance(value, _CONTAINERS):
                    decoded = self._decode_sync_types(value)
                    restored[key] = decoded
                    needs_async = needs_async or self._needs_async_processing(decoded)
            if needs_async:
                return await self._decode_async_types(restored, decode_root=False)
            return restored
        except RecursionError as exc:
            raise InvalidTaskPayload("Task parameters are nested too deeply") from exc

    def _decode_sync_types(self, obj: Any) -> Any:
        """Process registry hooks for custom types (ORM models).

        Note: datetime/date/UUID/Decimal/set/frozenset are already restored
        by ext_hook during msgpack decoding. This method only handles
        registry-based hooks (ORM models use dict markers).

        Performance optimizations:
        - Tuple isinstance for primitives (single C-level check)
        - Tuple isinstance for ext_hook decoded types
        - Only create new containers when values change
        """
        # Fast path for None (very common in task params)
        if obj is None:
            return obj

        # Fast path for primitives (tuple isinstance = single C check)
        if isinstance(obj, _PRIMITIVES):
            return obj

        # Fast path for types already restored by ext_hook
        if isinstance(obj, _EXT_DECODED_TYPES):
            return obj

        if isinstance(obj, dict):
            # Check registry for custom sync hooks (ORM models use dict markers)
            hook = self._registry.find_decoder(obj)
            if hook is not None and not isinstance(hook, AsyncTypeHook):
                return hook.decode(obj)

            # Recursively process dict values, only create new if changes
            result = obj
            for key, value in obj.items():
                new_value = self._decode_sync_types(value)
                if new_value is not value:
                    if result is obj:
                        result = dict.copy(obj)
                    result[key] = new_value
            return result

        # Handle lists - only create new if changes
        if isinstance(obj, list):
            result = obj
            for i, item in enumerate(obj):
                new_item = self._decode_sync_types(item)
                if new_item is not item:
                    if result is obj:
                        result = list.copy(obj)
                    result[i] = new_item
            return result

        # Handle tuples (returned as tuples)
        if isinstance(obj, tuple):
            return tuple(self._decode_sync_types(item) for item in obj)

        return obj

    def _needs_async_processing(self, obj: Any) -> bool:
        """Check the live registry for async hooks before starting database work."""
        if isinstance(obj, dict):
            if isinstance(self._registry.find_decoder(obj), AsyncTypeHook):
                return True
            values = obj.values()
        elif isinstance(obj, (list, tuple)):
            values = obj
        else:
            return False

        for value in values:
            if isinstance(value, _CONTAINERS) and self._needs_async_processing(value):
                return True
        return False

    async def _decode_async_types(self, obj: Any, *, decode_root: bool = True) -> Any:
        """Decode types requiring async processing (ORM models).

        Performance optimizations:
        - Collects ALL async tasks first, then runs single batched gather
        - Avoids gather overhead for single items
        - Fast-path returns for primitives and already-decoded types
        - Uses in-place mutation where possible to avoid allocations
        - Tuple isinstance checks for single C-level type checks
        """
        # Collect all async tasks - simple list of awaitables
        references: list[tuple[AsyncTypeHook[Any], dict[str, Any]]] = []

        def collect_tasks(value: Any, *, decode_dict: bool = True) -> Any:
            """Recursively collect async tasks and return modified structure."""
            # Fast path for None
            if value is None:
                return value

            # Fast path for primitives (tuple isinstance = single C check)
            if isinstance(value, _PRIMITIVES):
                return value

            # Fast path for types already restored by ext_hook
            if isinstance(value, _EXT_DECODED_TYPES):
                return value

            if isinstance(value, dict):
                # Check for async hook (ORM models)
                hook = self._registry.find_decoder(value) if decode_dict else None
                if isinstance(hook, AsyncTypeHook):
                    if len(references) >= _MAX_ASYNC_REFERENCES:
                        raise InvalidTaskPayload(
                            "Too many asynchronous references in task parameters"
                        )
                    placeholder = _PendingReference(len(references))
                    references.append((hook, value))
                    return placeholder

                # Process dict values recursively (in-place mutation)
                for k, v in value.items():
                    new_v = collect_tasks(v)
                    if new_v is not v:
                        value[k] = new_v
                return value

            if isinstance(value, list):
                # Process list items (in-place mutation)
                for i, item in enumerate(value):
                    new_item = collect_tasks(item)
                    if new_item is not item:
                        value[i] = new_item
                return value

            if isinstance(value, tuple):
                # Convert to list, process, convert back
                return tuple(collect_tasks(item) for item in value)

            return value

        # First pass: collect all async tasks
        result = collect_tasks(obj, decode_dict=decode_root)

        # If no async tasks, return immediately
        if not references:
            return result

        # Bound concurrent database lookups even for messages with many model references.
        resolved_values = []
        batch_size = 16
        for offset in range(0, len(references), batch_size):
            batch = references[offset : offset + batch_size]
            if len(batch) == 1:
                hook, value = batch[0]
                resolved_values.append(await hook.decode_async(value))
            else:
                pending = [asyncio.create_task(hook.decode_async(value)) for hook, value in batch]
                try:
                    resolved_values.extend(await asyncio.gather(*pending))
                except BaseException:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    raise

        # Second pass: replace placeholders with resolved values
        def replace_placeholders(value: Any) -> Any:
            """Replace placeholder dicts with resolved values."""
            if isinstance(value, _PendingReference):
                return resolved_values[value.index]
            if isinstance(value, dict):
                # Process dict values (in-place mutation)
                for k, v in value.items():
                    new_v = replace_placeholders(v)
                    if new_v is not v:
                        value[k] = new_v
                return value

            if isinstance(value, list):
                for i, item in enumerate(value):
                    new_item = replace_placeholders(item)
                    if new_item is not item:
                        value[i] = new_item
                return value

            if isinstance(value, tuple):
                return tuple(replace_placeholders(item) for item in value)

            return value

        return replace_placeholders(result)
