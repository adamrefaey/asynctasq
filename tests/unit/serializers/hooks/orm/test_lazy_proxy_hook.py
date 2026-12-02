"""Deferred model references survive serialization and retries."""

from unittest.mock import AsyncMock

from pytest import MonkeyPatch, mark, raises

from asynctasq.serializers import MsgspecSerializer
from asynctasq.serializers.base_serializer import InvalidTaskPayload
from asynctasq.serializers.hooks.orm import tortoise
from asynctasq.serializers.hooks.orm.lazy_proxy import LazyOrmProxy


class DeferredModel:
    pass


@mark.unit
@mark.asyncio
@mark.parametrize("legacy", [False, True])
async def test_deferred_model_reference_round_trip(monkeypatch: MonkeyPatch, legacy: bool) -> None:
    fetch = AsyncMock(return_value=DeferredModel())
    monkeypatch.setattr(tortoise, "TORTOISE_AVAILABLE", True)
    monkeypatch.setattr(tortoise, "TortoiseModel", DeferredModel)
    monkeypatch.setattr(tortoise.TortoiseOrmHook, "_fetch_model", fetch)

    if legacy:
        value = {
            "__type__": "__lazy_orm_proxy__",
            "model_class": f"{__name__}.DeferredModel",
            "pk": 42,
        }
    else:
        value = LazyOrmProxy(DeferredModel, 42, fetch)
    serializer = MsgspecSerializer()
    data = serializer.decode_data(serializer.serialize({"value": value}))

    assert await serializer.restore_params(data) == {"value": fetch.return_value}
    fetch.assert_awaited_once_with(DeferredModel, 42)


@mark.unit
@mark.asyncio
async def test_deferred_model_reference_rejects_non_orm_class() -> None:
    serializer = MsgspecSerializer()
    with raises(InvalidTaskPayload, match="supported model"):
        await serializer.restore_params(
            {"value": {"__lazy_orm_proxy__": 42, "__orm_class__": f"{__name__}.DeferredModel"}}
        )
