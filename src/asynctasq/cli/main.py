"""Main CLI entry point."""

import argparse
import logging
import sys

from asynctasq.core.postgres_results import TaskNotFoundError
from asynctasq.drivers._postgres_jobs import PostgresJobSchemaError
from asynctasq.drivers._redis_jobs import RedisDurableConfigError

from .commands.migrate import MigrationError, run_migrate
from .commands.publish import run_publish
from .commands.tasks import run_tasks
from .commands.worker import run_worker
from .config import build_config
from .parser import create_parser
from .utils import setup_logging

logger = logging.getLogger(__name__)


def run_command(args: argparse.Namespace) -> None:
    """Execute the requested command.

    Args:
        args: Parsed command-line arguments
    """
    config = build_config(args)

    command_handlers = {
        "worker": run_worker,
        "migrate": run_migrate,
        "publish": run_publish,
        "tasks": run_tasks,
    }

    handler = command_handlers.get(args.command)
    if handler is None:
        raise ValueError(f"Unknown command: {args.command}")
    from asynctasq.utils.loop import run

    run(handler(args, config))


def main() -> None:
    """Main entry point for the CLI."""
    setup_logging()

    try:
        parser = create_parser()
        args = parser.parse_args()
        run_command(args)
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        sys.exit(0)
    except MigrationError as e:
        logger.error(str(e))
        sys.exit(1)
    except (PostgresJobSchemaError, RedisDurableConfigError, TaskNotFoundError) as e:
        print(e, file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        logger.exception(f"Command failed: {e}")
        sys.exit(1)
