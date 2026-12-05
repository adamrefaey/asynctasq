"""Behavior shared by the SQL queue drivers when opening and using a pool."""

from dataclasses import dataclass
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from asynctasq.drivers._receipts import DeliveryReceipts
from asynctasq.drivers._sql import database_row_id, postgres_connection_kwargs
from asynctasq.drivers.mysql_driver import MySQLDriver
from asynctasq.drivers.postgres_driver import PostgresDriver

pytestmark = pytest.mark.unit


@dataclass
class Database:
    driver: MySQLDriver | PostgresDriver
    pool: MagicMock
    connection: MagicMock
    cursor: AsyncMock
    open_pool: AsyncMock


def _mock_database(
    driver: MySQLDriver | PostgresDriver, monkeypatch: pytest.MonkeyPatch
) -> Database:
    cursor = AsyncMock()
    cursor.fetchone.return_value = None
    cursor.fetchall.return_value = []
    cursor.rowcount = 0
    connection = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor
    connection.fetch = AsyncMock(return_value=[])
    connection.fetchrow = AsyncMock(return_value=None)
    connection.fetchval = AsyncMock()
    connection.execute = AsyncMock()
    connection.begin = AsyncMock()
    connection.rollback = AsyncMock()
    connection.commit = AsyncMock()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = connection
    pool.fetchrow = AsyncMock(return_value=None)
    open_pool = AsyncMock(return_value=pool)
    monkeypatch.setattr(f"{type(driver).__module__}.create_pool", open_pool)
    return Database(driver, pool, connection, cursor, open_pool)


@pytest.fixture(params=[MySQLDriver, PostgresDriver], ids=["mysql", "postgres"])
def database(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Database:
    return _mock_database(request.param(), monkeypatch)


@pytest.fixture
def mysql(monkeypatch: pytest.MonkeyPatch) -> Database:
    return _mock_database(MySQLDriver(), monkeypatch)


@pytest.mark.asyncio
async def test_connect_warms_each_requested_connection(database: Database) -> None:
    database.driver.warmup_connections = 2
    await database.driver.connect()

    assert database.pool.acquire.call_count == 2
    ping = (
        database.cursor.execute
        if isinstance(database.driver, MySQLDriver)
        else database.connection.fetchval
    )
    ping.assert_has_awaits([call("SELECT 1"), call("SELECT 1")])


@pytest.mark.parametrize(
    ("method", "args", "mysql_row", "postgres_row", "expected"),
    [
        ("get_queue_size", ("q", False, False), (0,), {"count": 0}, 0),
        (
            "get_queue_stats",
            ("q",),
            (2, 3, 4),
            {"depth": 2, "processing": 3, "failed": 4},
            {
                "name": "q",
                "depth": 2,
                "processing": 3,
                "completed_total": 0,
                "failed_total": 4,
                "avg_duration_ms": None,
                "throughput_per_minute": None,
            },
        ),
        (
            "get_global_stats",
            (),
            (2, 3, 4, 5),
            {"pending": 2, "running": 3, "failed": 4, "total": 5},
            {"pending": 2, "running": 3, "failed": 4, "total": 5},
        ),
        ("get_all_queue_names", (), None, None, []),
        ("get_running_tasks", (), None, None, []),
        ("get_tasks", (), (0,), None, ([], 0)),
        ("get_task_by_id", ("17",), None, None, None),
        ("retry_task", ("17",), None, None, False),
        ("delete_task", ("17",), None, None, False),
    ],
)
@pytest.mark.asyncio
async def test_inspection_and_management_open_pool_on_first_call(
    database: Database,
    method: str,
    args: tuple[object, ...],
    mysql_row: tuple[int, ...] | None,
    postgres_row: dict[str, int] | None,
    expected: object,
) -> None:
    database.cursor.fetchone.return_value = mysql_row
    database.pool.fetchrow.return_value = postgres_row

    assert await getattr(database.driver, method)(*args) == expected
    database.open_pool.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_task_id_does_not_open_pool(database: Database) -> None:
    assert await database.driver.get_task_by_id("unknown") is None
    assert await database.driver.retry_task("unknown") is False
    assert await database.driver.delete_task("unknown") is False
    database.open_pool.assert_not_called()


@pytest.mark.asyncio
async def test_negative_poll_timeout_returns_when_queue_is_empty(database: Database) -> None:
    assert await database.driver.dequeue("q", poll_seconds=-1) is None
    database.open_pool.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_rejects_an_incomplete_dead_letter_row(database: Database) -> None:
    database.cursor.fetchone.return_value = ("q", b"payload")
    database.connection.fetchrow.return_value = {"queue_name": "q", "payload": b"payload"}

    assert await database.driver.retry_task("17") is False
    database.connection.execute.assert_not_awaited()
    if isinstance(database.driver, MySQLDriver):
        database.cursor.execute.assert_awaited_once()
        database.connection.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_mysql_schema_adds_visibility_timeout_to_existing_tables(mysql: Database) -> None:
    mysql.cursor.fetchone.return_value = (0,)

    await mysql.driver.init_schema()

    statements = [" ".join(sql.args[0].split()) for sql in mysql.cursor.execute.await_args_list]
    assert (
        "ALTER TABLE task_queue ADD COLUMN visibility_timeout_seconds INT NOT NULL DEFAULT 3600"
        in statements
    )


@pytest.mark.asyncio
async def test_mysql_failed_settlement_keeps_receipt_after_rollback(mysql: Database) -> None:
    receipt = b"payload"
    record = (17, datetime(2026, 1, 1))
    mysql.driver._receipt_handles.add("q", receipt, record)
    mysql.cursor.execute.side_effect = RuntimeError("query failed")

    with pytest.raises(RuntimeError, match="query failed"):
        await mysql.driver.mark_failed("q", receipt)

    mysql.connection.rollback.assert_awaited_once()
    mysql.connection.commit.assert_not_awaited()
    assert mysql.driver._receipt_handles.get("q", receipt) == record


@pytest.mark.asyncio
async def test_mysql_retry_rolls_back_a_failed_statement(mysql: Database) -> None:
    mysql.cursor.execute.side_effect = RuntimeError("query failed")

    with pytest.raises(RuntimeError, match="query failed"):
        await mysql.driver.retry_task("17")

    mysql.connection.rollback.assert_awaited_once()
    mysql.connection.commit.assert_not_awaited()


def test_postgres_defaults_to_tls_for_remote_query_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGSSLMODE", raising=False)
    dsn = "postgresql:///tasks?host=db.example.test"
    assert postgres_connection_kwargs(dsn) == {"dsn": dsn, "ssl": "verify-full"}


def test_postgres_rejects_a_malformed_ipv6_address() -> None:
    with pytest.raises(ValueError, match="Invalid PostgreSQL connection URL"):
        postgres_connection_kwargs("postgresql://[::1/tasks")


def test_database_row_id_rejects_booleans() -> None:
    assert database_row_id(True) is None


def test_discarding_a_receipt_from_another_queue_has_no_effect() -> None:
    receipts = DeliveryReceipts[int]()
    body = receipts.add("q", b"payload", 17)

    assert receipts.discard("other", body) is False
    assert receipts.get("q", body) == 17
