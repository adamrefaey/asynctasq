"""Exercise validation and failure recovery at the queue transport boundaries."""

import asyncio
from struct import pack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from redis.exceptions import AuthenticationError
from redis.exceptions import TimeoutError as RedisTimeoutError

from asynctasq.drivers._redis_leases import RedisReceipt
from asynctasq.drivers.rabbitmq_driver import RabbitMQDriver
from asynctasq.drivers.redis_driver import _DELAYED_BATCH_SIZE, RedisDriver, redis_tls_options
from asynctasq.drivers.sqs_driver import SQSDriver

pytestmark = pytest.mark.unit


def test_redis_tls_requires_peer_verification() -> None:
    assert redis_tls_options("rediss://redis.example.test") == {
        "ssl_cert_reqs": "required",
        "ssl_check_hostname": True,
    }
    with pytest.raises(ValueError, match="require certificate and hostname"):
        redis_tls_options("rediss://redis.example.test?ssl_check_hostname=0")


@pytest.mark.asyncio
async def test_redis_rejects_invalid_queue_and_lease_values() -> None:
    driver = RedisDriver()
    with pytest.raises(ValueError, match="reserved queue suffix"):
        await driver.enqueue("q:delayed", b"data")
    with pytest.raises(ValueError, match="visibility_timeout"):
        await driver.enqueue("q", b"data", visibility_timeout=-1)
    assert driver.client is None


@pytest.mark.asyncio
async def test_redis_warms_up_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    monkeypatch.setattr("asynctasq.drivers.redis_driver.Redis.from_pool", lambda _: client)
    await RedisDriver(warmup_connections=2).connect()
    assert client.ping.await_count == 2


@pytest.mark.asyncio
async def test_redis_delayed_loop_recovers_and_drains_full_batches(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    driver = RedisDriver(delayed_task_interval=3)
    driver._delayed_queues.add("q")
    advance = AsyncMock(side_effect=[_DELAYED_BATCH_SIZE, RuntimeError("queue unavailable")])
    monkeypatch.setattr(driver, "_process_delayed_tasks", advance)
    sleep = AsyncMock(
        side_effect=[RuntimeError("wait interrupted"), None, None, asyncio.CancelledError]
    )
    monkeypatch.setattr(
        "asynctasq.drivers.redis_driver.asyncio",
        SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError),
    )

    await driver._delayed_task_loop()

    assert advance.await_args_list == [call("q"), call("q")]
    assert sleep.await_args_list == [call(3), call(3), call(0), call(3)]
    assert "wait interrupted" in caplog.text
    assert "queue unavailable" in caplog.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthenticationError("invalid auth"), AuthenticationError),
        (RedisTimeoutError("timeout"), ConnectionError),
    ],
)
@pytest.mark.asyncio
async def test_redis_dequeue_reports_transport_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: type[Exception]
) -> None:
    driver = RedisDriver()
    monkeypatch.setattr(driver, "_run_script", AsyncMock(side_effect=error))

    with pytest.raises(expected) as raised:
        await driver.dequeue("q")
    assert raised.value is error or raised.value.__cause__ is error


@pytest.mark.asyncio
async def test_redis_ignore_receipts_from_another_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = RedisDriver()
    driver.client = AsyncMock()
    run = AsyncMock()
    monkeypatch.setattr(driver, "_run_script", run)
    receipt = RedisReceipt(b"body", "source", b"token")

    await driver.nack("other", receipt)
    await driver.ack("other", receipt)

    run.assert_not_called()


@pytest.mark.asyncio
async def test_redis_skips_non_utf8_keys_and_invalid_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = AsyncMock()
    client.scan.side_effect = [(0, [b"queue:\xff", b"queue:valid"]), (0, [b"worker:one"])]
    client.hgetall.return_value = {b"last_heartbeat": b"not-a-timestamp"}
    monkeypatch.setattr("asynctasq.drivers.redis_driver.Redis.from_pool", lambda _: client)
    driver = RedisDriver()

    assert await driver.get_all_queue_names() == ["valid"]
    with pytest.raises(ValueError, match="non-negative"):
        await driver.get_tasks(limit=-1)
    (worker,) = await driver.get_worker_stats()
    assert worker["worker_id"] == "one"
    assert worker["last_heartbeat"] is None


@pytest.mark.asyncio
async def test_rabbitmq_rejects_disabled_tls_verification_and_reserved_queues() -> None:
    driver = RabbitMQDriver(url="amqps://rabbit.example.test?no_verify_ssl=1")
    with pytest.raises(ValueError, match="require certificate and hostname"):
        await driver.connect()
    with pytest.raises(ValueError, match="reserved queue suffix"):
        await driver._ensure_queue("q_completed")
    assert driver.connection is None


@pytest.mark.asyncio
async def test_rabbitmq_closes_connection_when_channel_setup_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    driver = RabbitMQDriver()
    connection = AsyncMock()
    connection.channel.side_effect = OSError("channel failed")
    connection.close.side_effect = OSError("close failed")
    monkeypatch.setattr(
        "asynctasq.drivers.rabbitmq_driver.aio_pika.connect_robust",
        AsyncMock(return_value=connection),
    )

    with pytest.raises(OSError, match="channel failed"):
        await driver.connect()

    connection.close.assert_awaited_once()
    assert driver.connection is None
    assert driver.channel is None
    assert "Failed to close an incomplete RabbitMQ connection" in caplog.text


@pytest.mark.asyncio
async def test_rabbitmq_reuses_completed_queue() -> None:
    driver = RabbitMQDriver()
    channel = AsyncMock()
    driver.channel = channel
    driver._delayed_exchange = AsyncMock()

    first = await driver._ensure_completed_queue("q_completed")
    assert await driver._ensure_completed_queue("q_completed") is first
    channel.declare_queue.assert_awaited_once()


@pytest.mark.asyncio
async def test_rabbitmq_delayed_delivery_logs_release_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    driver = RabbitMQDriver()
    message = AsyncMock()
    message.body = pack("d", 100.0) + b"payload"
    message.processed = False
    message.nack.side_effect = OSError("connection lost")
    queue = AsyncMock()
    queue.get.return_value = message
    queue.declare.return_value = SimpleNamespace(message_count=1)
    monkeypatch.setattr(driver, "_ensure_delayed_queue", AsyncMock(return_value=queue))
    monkeypatch.setattr("asynctasq.drivers.rabbitmq_driver.current_time", lambda: 0.0)

    await driver._process_delayed_tasks("q")

    message.ack.assert_not_awaited()
    message.nack.assert_awaited_once_with(requeue=True)
    assert "Failed to release a delayed RabbitMQ message" in caplog.text


@pytest.mark.asyncio
async def test_rabbitmq_delayed_loop_logs_queue_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    driver = RabbitMQDriver()
    driver._delayed_queues_to_process.add("q")
    promote = AsyncMock(side_effect=OSError("connection lost"))
    monkeypatch.setattr(driver, "_process_delayed_tasks", promote)
    monkeypatch.setattr(
        "asynctasq.drivers.rabbitmq_driver.asyncio",
        SimpleNamespace(
            sleep=AsyncMock(side_effect=[None, asyncio.CancelledError]),
            CancelledError=asyncio.CancelledError,
        ),
    )

    await driver._delayed_task_loop()

    promote.assert_awaited_once_with("q")
    assert "Error processing delayed tasks for q" in caplog.text


@pytest.mark.parametrize("error", [None, OSError("unreachable")])
@pytest.mark.asyncio
async def test_rabbitmq_global_stats_open_a_connection_and_handle_unavailability(
    monkeypatch: pytest.MonkeyPatch, error: OSError | None
) -> None:
    driver = RabbitMQDriver()
    driver._queues["q"] = AsyncMock()
    connection = AsyncMock()
    open_connection = AsyncMock(return_value=connection, side_effect=error)
    monkeypatch.setattr(
        "asynctasq.drivers.rabbitmq_driver.aio_pika.connect_robust", open_connection
    )
    monkeypatch.setattr(driver, "get_all_queue_names", AsyncMock(return_value=[]))

    assert await driver.get_global_stats() == {
        "pending": 0,
        "running": 0,
        "completed": 0,
        "failed": 0,
        "total": 0,
    }
    open_connection.assert_awaited_once()


def test_sqs_delayed_processor_is_a_noop() -> None:
    driver = SQSDriver()
    driver.start_delayed_processor("q")
    assert driver.client is None


@pytest.mark.parametrize("url", ["http://sqs.example.test", "https://user@sqs.example.test"])
@pytest.mark.asyncio
async def test_sqs_rejects_invalid_endpoints(url: str) -> None:
    driver = SQSDriver(endpoint_url=url)
    with pytest.raises(ValueError, match="SQS endpoints require HTTPS"):
        await driver.connect()
    assert driver.client is None


@pytest.mark.parametrize("receipt", [{}, {"ReceiptHandle": "receipt"}])
@pytest.mark.asyncio
async def test_sqs_handles_invalid_delivery(
    receipt: dict[str, str],
) -> None:
    driver = SQSDriver(queue_url_prefix="https://sqs.example.test/account/")
    client = AsyncMock()
    driver.client = client
    client.receive_message.return_value = {"Messages": [{"Body": "!", **receipt}]}

    assert await driver.dequeue("q") is None
    client.change_message_visibility.assert_not_awaited()
    if receipt:
        client.delete_message.assert_awaited_once_with(
            QueueUrl="https://sqs.example.test/account/q", ReceiptHandle="receipt"
        )
    else:
        client.delete_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_sqs_rejects_invalid_queue_names() -> None:
    driver = SQSDriver()
    client = AsyncMock()
    driver.client = client
    with pytest.raises(ValueError, match="Invalid SQS queue name"):
        await driver.dequeue("unexpected/queue")
    client.receive_message.assert_not_called()


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("mark_failed", ("q", b"receipt")),
        ("get_queue_stats", ("q",)),
        ("get_all_queue_names", ()),
        ("get_global_stats", ()),
    ],
)
@pytest.mark.asyncio
async def test_sqs_monitoring_and_settlement_open_client_on_first_call(
    monkeypatch: pytest.MonkeyPatch, method: str, args: tuple[object, ...]
) -> None:
    session = MagicMock()
    client = AsyncMock()
    session.create_client.return_value.__aenter__.return_value = client
    client.list_queues.return_value = {"QueueUrls": []}
    client.get_queue_attributes.return_value = {"Attributes": {}}
    monkeypatch.setattr("asynctasq.drivers.sqs_driver.get_session", lambda: session)
    driver = SQSDriver(queue_url_prefix="https://sqs.example.test/account/")

    await getattr(driver, method)(*args)

    session.create_client.assert_called_once()
    assert driver.client is client
    await driver.disconnect()
    session.create_client.return_value.__aexit__.assert_awaited_once()
