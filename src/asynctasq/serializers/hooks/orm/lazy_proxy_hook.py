"""Round-trip deferred ORM references through queued retries."""

from __future__ import annotations

from typing import Any

from asynctasq.serializers.base_serializer import InvalidTaskPayload

from ..base import AsyncTypeHook
from .base import _cached_import_model_class
from .django import DjangoOrmHook
from .lazy_proxy import LazyOrmProxy
from .sqlalchemy import SqlalchemyOrmHook
from .tortoise import TortoiseOrmHook

_ORM_HOOKS = (TortoiseOrmHook(), DjangoOrmHook(), SqlalchemyOrmHook())


class LazyOrmProxyHook(AsyncTypeHook[Any]):
    type_key = "__lazy_orm_proxy__"
    priority = 150

    def can_encode(self, obj: Any) -> bool:
        return isinstance(obj, LazyOrmProxy)

    def encode(self, obj: LazyOrmProxy) -> dict[str, Any]:
        from asynctasq.tasks.services.function_resolver import wire_module_name

        model_class = object.__getattribute__(obj, "_model_class")
        return {
            self.type_key: object.__getattribute__(obj, "_pk"),
            "__orm_class__": f"{wire_module_name(model_class.__module__)}.{model_class.__name__}",
        }

    async def decode_async(self, data: dict[str, Any]) -> Any:
        class_path = data.get("__orm_class__", data.get("model_class"))
        pk = data.get(self.type_key, data.get("pk"))
        if not isinstance(class_path, str) or pk is None:
            raise InvalidTaskPayload("Invalid lazy ORM reference")

        model_class = _cached_import_model_class(class_path)
        for hook in _ORM_HOOKS:
            if hook.is_model_class(model_class):
                return await hook._fetch_model(model_class, pk)
        raise InvalidTaskPayload("Lazy ORM reference must identify a supported model")
