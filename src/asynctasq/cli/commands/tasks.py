"""Inspect and expire durable tasks."""

import argparse
from dataclasses import asdict
from datetime import datetime
import json

from asynctasq.config import Config
from asynctasq.core.driver_factory import DriverFactory
from asynctasq.core.postgres_results import PostgresResultClient, RedisResultClient
from asynctasq.drivers._jobs import durable_job_store
from asynctasq.drivers._postgres_jobs import PostgresJobSchemaError, postgres_job_store
from asynctasq.drivers._redis_jobs import RedisDurableConfigError
from asynctasq.monitoring.monitoring import MonitoringService


async def run_tasks(args: argparse.Namespace, config: Config) -> None:
    backend = getattr(args, "driver", "postgres")
    if args.task_command in ("inspect", "cancel"):
        client_type = RedisResultClient if backend == "redis" else PostgresResultClient
        async with client_type(config) as client:
            if args.task_command == "cancel":
                handle = client.handle(args.task_id)
                data = {"task_id": handle.id, "status": await handle.cancel()}
            else:
                data = asdict(await client.inspect(args.task_id))
                if not data["cancel_requested"]:
                    del data["cancel_requested"]
        print(json.dumps(data, default=datetime.isoformat, indent=2))
        return

    driver = DriverFactory.create(backend, config)
    try:
        if args.task_command == "workers":
            if postgres_job_store(driver) is None:
                raise PostgresJobSchemaError(
                    "Set ASYNCTASQ_POSTGRES_DURABLE_TABLE to list workers."
                )
            workers = await MonitoringService(driver).get_worker_stats(limit=args.limit)
            data = {"workers": [asdict(worker) for worker in workers]}
        elif args.task_command == "prune":
            store = durable_job_store(driver)
            if store is None:
                if backend == "redis":
                    raise RedisDurableConfigError(
                        "Set ASYNCTASQ_REDIS_DURABLE_NAMESPACE to prune jobs."
                    )
                raise PostgresJobSchemaError("Set ASYNCTASQ_POSTGRES_DURABLE_TABLE to prune jobs.")
            data = {"deleted": await store.prune(args.older_than, args.limit)}
        else:
            raise ValueError(f"Unknown task command: {args.task_command}")
    finally:
        await driver.disconnect()
    print(json.dumps(data, default=datetime.isoformat))
