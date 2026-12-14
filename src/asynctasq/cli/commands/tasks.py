"""Inspect and expire durable tasks."""

import argparse
from dataclasses import asdict
from datetime import datetime
import json

from asynctasq.config import Config
from asynctasq.core.driver_factory import DriverFactory
from asynctasq.core.postgres_results import PostgresResultClient
from asynctasq.drivers._postgres_jobs import PostgresJobSchemaError, postgres_job_store


async def run_tasks(args: argparse.Namespace, config: Config) -> None:
    if args.task_command == "inspect":
        async with PostgresResultClient(config) as client:
            task = await client.inspect(args.task_id)
        print(json.dumps(asdict(task), default=datetime.isoformat, indent=2))
        return

    if args.task_command != "prune":
        raise ValueError(f"Unknown task command: {args.task_command}")

    driver = DriverFactory.create("postgres", config)
    try:
        store = postgres_job_store(driver)
        if store is None:
            raise PostgresJobSchemaError(
                "Set ASYNCTASQ_POSTGRES_DURABLE_TABLE to prune durable tasks."
            )
        deleted = await store.prune(args.older_than, args.limit)
    finally:
        await driver.disconnect()
    print(json.dumps({"deleted": deleted}))
