"""Base ORM hook implementation."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from asynctasq.serializers.base_serializer import InvalidTaskPayload

from ..base import AsyncTypeHook


@lru_cache(maxsize=256)
def _cached_import_model_class(class_path: str) -> type:
    """Resolve an ORM reference against an application module already in memory."""
    from asynctasq.tasks.services.function_resolver import loaded_module_member

    module_name, _, class_name = class_path.rpartition(".")
    if not module_name or not class_name.isidentifier():
        raise InvalidTaskPayload("Invalid ORM model reference")

    try:
        model_class = loaded_module_member(module_name, class_name)
    except (ImportError, AttributeError) as exc:
        raise InvalidTaskPayload("ORM model is unavailable; load its application module") from exc
    if not isinstance(model_class, type):
        raise InvalidTaskPayload("ORM model reference must identify a class")
    return model_class


def clear_resolver_cache() -> None:
    """Clear the cached model references."""
    _cached_import_model_class.cache_clear()


# =============================================================================
# Base ORM Hook
# =============================================================================


class BaseOrmHook(AsyncTypeHook[Any]):
    """Base class for ORM-specific hooks.

    Provides common functionality for detecting and serializing ORM models.
    Subclasses implement ORM-specific detection, PK extraction, and fetching.

    """

    # Subclasses must define these
    orm_name: str = ""
    _type_key: str = ""  # Will be set dynamically

    @property
    def type_key(self) -> str:  # type: ignore[override]
        """Generate type key from ORM name."""
        return f"__orm:{self.orm_name}__"

    def _get_model_class_path(self, obj: Any) -> str:
        """Get the full class path for the model."""
        from asynctasq.tasks.services.function_resolver import wire_module_name

        return f"{wire_module_name(obj.__class__.__module__)}.{obj.__class__.__name__}"

    def _import_model_class(self, class_path: str, class_file: str | None = None) -> type:
        """Resolve a preloaded model class. Legacy file metadata is ignored."""
        model_class = _cached_import_model_class(class_path)
        if not self.is_model_class(model_class):
            raise InvalidTaskPayload("Model class does not match the ORM reference")
        return model_class

    def is_model_class(self, model_class: type) -> bool:
        """Return whether this hook can fetch the given class."""
        return True

    def can_decode(self, data: dict[str, Any]) -> bool:
        """Check if this is an ORM reference we can decode."""
        return self.type_key in data and "__orm_class__" in data

    def encode(self, obj: Any) -> dict[str, Any]:
        """Encode an ORM model as a class reference and primary key."""
        return {
            self.type_key: self._get_model_pk(obj),
            "__orm_class__": self._get_model_class_path(obj),
        }

    def _get_model_pk(self, obj: Any) -> Any:
        """Extract primary key from model. Override in subclasses."""
        raise NotImplementedError

    async def _fetch_model(self, model_class: type, pk: Any) -> Any:
        """Fetch model from database. Override in subclasses."""
        raise NotImplementedError

    async def decode_async(self, data: dict[str, Any]) -> Any:
        """Fetch a preloaded ORM model by primary key."""
        pk = data.get(self.type_key)
        class_path = data.get("__orm_class__")
        if pk is None or not isinstance(class_path, str):
            raise InvalidTaskPayload("Invalid ORM reference")

        model_class = self._import_model_class(class_path)
        return await self._fetch_model(model_class, pk)
