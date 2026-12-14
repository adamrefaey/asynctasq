"""Submit a report or read its result from a fresh PostgreSQL client."""

import argparse
import asyncio
import json
import sys

from report_tasks import build_report

from asynctasq import (
    PostgresResultClient,
    TaskFailedError,
    TaskNotFoundError,
    TaskResultTimeoutError,
)


async def run(args: argparse.Namespace) -> None:
    async with PostgresResultClient() as client:
        if args.command == "submit":
            handle = await client.submit(build_report(args.values), idempotency_key=args.key)
            print(handle.id)
        else:
            handle = client.handle(args.task_id)
            print(json.dumps(await handle.result(timeout=args.timeout)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit")
    submit.add_argument("values", nargs="*", type=int)
    submit.add_argument("--key", help="Stable submission key for retries")
    result = commands.add_parser("result")
    result.add_argument("task_id")
    result.add_argument("--timeout", type=float, default=15)
    args = parser.parse_args()

    try:
        asyncio.run(run(args))
    except (TaskFailedError, TaskNotFoundError, TaskResultTimeoutError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
