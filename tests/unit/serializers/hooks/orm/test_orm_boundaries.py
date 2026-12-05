"""Exercise optional ORM dependencies and the lifecycle of serialized references."""

from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy import Uuid
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from tortoise import Tortoise

from asynctasq.config import Config
from asynctasq.serializers.base_serializer import InvalidTaskPayload
from asynctasq.serializers.hooks.orm import base, clear_model_class_cache, sqlalchemy
from asynctasq.serializers.hooks.orm.lazy_proxy import LazyOrmProxy
from asynctasq.serializers.hooks.orm.lazy_proxy_hook import LazyOrmProxyHook
from asynctasq.serializers.hooks.orm.tortoise import tortoise_worker_context

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("name", "dependency", "availability"),
    [
        ("sqlalchemy", "sqlalchemy.orm", "SQLALCHEMY_AVAILABLE"),
        ("django", "django.db.models", "DJANGO_AVAILABLE"),
        ("tortoise", "tortoise.models", "TORTOISE_AVAILABLE"),
    ],
)
def test_orm_hook_module_imports_without_optional_dependency(
    monkeypatch: pytest.MonkeyPatch, name: str, dependency: str, availability: str
) -> None:
    package = "asynctasq.serializers.hooks.orm"
    original = import_module(f"{package}.{name}")
    spec = spec_from_file_location(f"{package}._test_missing_{name}", original.__file__)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, dependency, None)

    spec.loader.exec_module(module)

    assert getattr(module, availability) is False


class _Base(DeclarativeBase):
    pass


class _UuidRecord(_Base):
    __tablename__ = "coverage_record"
    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)


def test_sqlalchemy_helpers_tolerate_unavailable_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sqlalchemy, "sqlalchemy", None)
    pk = "key"
    assert sqlalchemy.is_mapped_class(_UuidRecord) is False
    assert sqlalchemy.SqlalchemyOrmHook().is_model_class(_UuidRecord) is False
    assert sqlalchemy._restore_legacy_uuid_key(MagicMock(), _UuidRecord.__mapper__, pk) == pk


def test_uuid_key_restore_checks_arity_and_rejects_malformed_values() -> None:
    session = MagicMock()
    session.get_bind.return_value.dialect = dialect()
    mapper = _UuidRecord.__mapper__
    unexpected_key = ("too", "many")

    assert sqlalchemy._restore_legacy_uuid_key(session, mapper, unexpected_key) is unexpected_key
    session.get_bind.assert_not_called()
    with pytest.raises(InvalidTaskPayload, match="Invalid SQLAlchemy UUID primary key"):
        sqlalchemy._restore_legacy_uuid_key(session, mapper, "invalid")


@pytest.mark.asyncio
async def test_missing_async_sqlalchemy_record_uses_dialect_normalized_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sync_session = MagicMock()
    sync_session.get_bind.return_value.dialect = dialect()
    session = AsyncMock()
    session.run_sync.side_effect = lambda convert, *args: convert(sync_session, *args)
    session.get.return_value = None
    factory = MagicMock(spec=async_sessionmaker)
    factory.kw = {}
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr(_UuidRecord, "_asynctasq_session_factory", factory, raising=False)
    identifier = UUID(int=42)

    assert await sqlalchemy.SqlalchemyOrmHook()._fetch_model(_UuidRecord, str(identifier)) is None
    session.get.assert_awaited_once_with(_UuidRecord, identifier)
    assert "Model not found" in caplog.text


@pytest.mark.asyncio
async def test_missing_sync_sqlalchemy_record_is_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = MagicMock()
    session.get.return_value = None
    factory = MagicMock(spec=sessionmaker)
    factory.return_value.__enter__.return_value = session
    monkeypatch.setattr(_UuidRecord, "_asynctasq_session_factory", factory, raising=False)
    identifier = UUID(int=42)

    assert await sqlalchemy.SqlalchemyOrmHook()._fetch_model(_UuidRecord, identifier) is None
    session.get.assert_called_once_with(_UuidRecord, identifier)
    assert "Model not found" in caplog.text


@pytest.mark.asyncio
async def test_sqlalchemy_reports_missing_session_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sqlalchemy.ext.asyncio", None)
    monkeypatch.setitem(sys.modules, "sqlalchemy.orm", None)
    monkeypatch.setattr(_UuidRecord, "_asynctasq_session_factory", object(), raising=False)
    with pytest.raises(ImportError, match="async support required"):
        sqlalchemy.create_worker_session_factory("postgresql+asyncpg://localhost/tasks")
    result = sqlalchemy.validate_session_factory(object())
    assert result["valid"] is False
    assert "SQLAlchemy not installed" in result["warnings"]
    with pytest.raises(RuntimeError, match="Invalid session factory type"):
        await sqlalchemy.SqlalchemyOrmHook()._fetch_model(_UuidRecord, UUID(int=42))


@pytest.mark.asyncio
async def test_worker_reuses_an_initialized_tortoise_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_context = MagicMock()
    monkeypatch.setattr(Tortoise, "is_inited", lambda: True)
    monkeypatch.setattr("tortoise.context.TortoiseContext", open_context)

    async with tortoise_worker_context({}):
        open_context.assert_not_called()


@pytest.mark.asyncio
async def test_worker_resumes_after_tortoise_schema_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    open_context = MagicMock()
    context = AsyncMock()
    context.generate_schemas.side_effect = OSError("schema unavailable")
    open_context.return_value.__aenter__.return_value = context
    monkeypatch.setattr(Tortoise, "is_inited", lambda: False)
    monkeypatch.setattr("tortoise.context.TortoiseContext", open_context)

    async with tortoise_worker_context({"connections": {}}):
        context.init.assert_awaited_once_with(connections={})

    context.generate_schemas.assert_awaited_once_with(safe=True)
    open_context.return_value.__aexit__.assert_awaited_once()
    assert "Tortoise schema creation failed" in caplog.text


@pytest.mark.asyncio
async def test_lazy_orm_proxy_initializes_configured_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(tortoise_orm={"connections": {}})
    start = AsyncMock()
    schema = AsyncMock()
    load = AsyncMock(return_value="resolved")
    monkeypatch.setattr(Config, "get", lambda: config)
    monkeypatch.setattr(Tortoise, "is_inited", lambda: False)
    monkeypatch.setattr(Tortoise, "init", start)
    monkeypatch.setattr(Tortoise, "generate_schemas", schema)

    assert await LazyOrmProxy(int, 17, load) == "resolved"
    start.assert_awaited_once_with(connections={})
    schema.assert_awaited_once_with(safe=True)
    load.assert_awaited_once_with(int, 17)


@pytest.mark.parametrize(
    ("reference", "error"),
    [
        ("missing_module_separator", "Invalid ORM model reference"),
        ("sys.version", "ORM model reference must identify a class"),
    ],
)
def test_orm_model_reference_requires_a_qualified_class(reference: str, error: str) -> None:
    with pytest.raises(InvalidTaskPayload, match=error):
        base._cached_import_model_class(reference)


def test_both_cache_clearers_reset_orm_model_resolution() -> None:
    for clear_cache in (clear_model_class_cache, base.clear_resolver_cache):
        assert base._cached_import_model_class("builtins.int") is int
        assert base._cached_import_model_class.cache_info().currsize > 0
        clear_cache()
        assert base._cached_import_model_class.cache_info().currsize == 0


@pytest.mark.asyncio
async def test_base_orm_hook_resolves_preloaded_classes_without_specialized_validation() -> None:
    class Hook(base.BaseOrmHook):
        def can_encode(self, obj: Any) -> bool:
            return False

        async def _fetch_model(self, model_class: type, pk: Any) -> Any:
            return model_class, pk

    hook = Hook()
    reference = {hook.type_key: 17, "__orm_class__": "builtins.int"}
    assert await hook.decode_async(reference) == (int, 17)


@pytest.mark.asyncio
async def test_lazy_orm_reference_requires_primary_key() -> None:
    with pytest.raises(InvalidTaskPayload, match="Invalid lazy ORM reference"):
        await LazyOrmProxyHook().decode_async({"__orm_class__": "builtins.int"})
