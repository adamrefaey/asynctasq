"""Integration tests for Tortoise ORM hook."""

import asyncio
from unittest.mock import AsyncMock

import asyncpg
from pytest import mark
from tortoise import Tortoise

from asynctasq import Config, Dispatcher, Worker, task
from asynctasq.drivers.base_driver import BaseDriver
from asynctasq.serializers.hooks import TortoiseOrmHook

from .conftest import POSTGRES_DSN, TortoiseUser


@task(max_attempts=1)
async def update_tortoise_user(user: TortoiseUser) -> None:
    user.username = f"processed-{user.pk}"
    await user.save(update_fields=["username"])


@mark.integration
class TestTortoiseHookIntegration:
    """Integration tests for Tortoise ORM hook."""

    @mark.asyncio
    async def test_can_encode_real_tortoise_model(
        self,
        tortoise_hook: TortoiseOrmHook,
        postgres_conn: asyncpg.Connection,
        setup_tortoise,
    ) -> None:
        """Test can_encode with real Tortoise model."""
        await postgres_conn.execute(
            """
            INSERT INTO tortoise_test_users (id, username, email, created_at)
            VALUES (9001, 'tortoise_test', 'tortoise@test.com', NOW())
            ON CONFLICT (id) DO NOTHING
            """
        )

        try:
            user = await TortoiseUser.get(id=9001)
            assert tortoise_hook.can_encode(user) is True
        finally:
            await postgres_conn.execute("DELETE FROM tortoise_test_users WHERE id = 9001")

    @mark.asyncio
    async def test_encode_real_tortoise_model(
        self,
        tortoise_hook: TortoiseOrmHook,
        postgres_conn: asyncpg.Connection,
        setup_tortoise,
    ) -> None:
        """Test encoding a real Tortoise model."""
        await postgres_conn.execute(
            """
            INSERT INTO tortoise_test_users (id, username, email, created_at)
            VALUES (9002, 'tortoise_encode', 'encode@test.com', NOW())
            ON CONFLICT (id) DO NOTHING
            """
        )

        try:
            user = await TortoiseUser.get(id=9002)
            result = tortoise_hook.encode(user)

            assert result["__orm:tortoise__"] == 9002
            assert "TortoiseUser" in result["__orm_class__"]
        finally:
            await postgres_conn.execute("DELETE FROM tortoise_test_users WHERE id = 9002")

    @mark.asyncio
    async def test_round_trip_tortoise_model(
        self,
        tortoise_hook: TortoiseOrmHook,
        postgres_conn: asyncpg.Connection,
        setup_tortoise,
    ) -> None:
        """Test full round-trip encode/decode for Tortoise model."""
        await postgres_conn.execute(
            """
            INSERT INTO tortoise_test_users (id, username, email, created_at)
            VALUES (9003, 'tortoise_rt', 'rt@test.com', NOW())
            ON CONFLICT (id) DO NOTHING
            """
        )

        try:
            user = await TortoiseUser.get(id=9003)
            encoded = tortoise_hook.encode(user)
            decoded = await tortoise_hook.decode_async(encoded)

            assert decoded.id == user.id
            assert decoded.username == user.username
            assert decoded.email == user.email
        finally:
            await postgres_conn.execute("DELETE FROM tortoise_test_users WHERE id = 9003")

    @mark.asyncio
    async def test_worker_shares_tortoise_context_with_tasks(
        self, postgres_conn: asyncpg.Connection
    ) -> None:
        user_ids = [9004, 9005]
        await postgres_conn.executemany(
            "INSERT INTO tortoise_test_users (id, username, email, created_at) "
            "VALUES ($1, $2, $3, NOW())",
            [
                (user_id, f"pending-{user_id}", f"worker-{user_id}@example.test")
                for user_id in user_ids
            ],
        )
        try:
            config = Config(
                tortoise_orm={
                    "db_url": POSTGRES_DSN,
                    "modules": {"models": [TortoiseUser.__module__]},
                }
            )
            driver = AsyncMock(spec=BaseDriver)
            dispatcher = Dispatcher(driver, config=config)
            for user_id in user_ids:
                await dispatcher.dispatch(update_tortoise_user(TortoiseUser(id=user_id)))
            driver.dequeue.side_effect = [call.args[1] for call in driver.enqueue.await_args_list]
            worker = Worker(driver, concurrency=2, max_tasks=len(user_ids), config=config)

            async with asyncio.timeout(10):
                await worker.start(handle_signals=False)

            assert driver.ack.await_count == len(user_ids)
            assert not Tortoise.is_inited()
            rows = await postgres_conn.fetch(
                "SELECT username FROM tortoise_test_users WHERE id = ANY($1) ORDER BY id", user_ids
            )
            assert [row["username"] for row in rows] == [
                f"processed-{user_id}" for user_id in user_ids
            ]
        finally:
            await postgres_conn.execute(
                "DELETE FROM tortoise_test_users WHERE id = ANY($1)", user_ids
            )
