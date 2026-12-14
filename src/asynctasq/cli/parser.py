"""Argument parser for CLI commands."""

import argparse

from asynctasq.drivers import DRIVERS

from .utils import DEFAULT_CONCURRENCY, DEFAULT_QUEUE


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _add_postgres_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("PostgreSQL options")
    group.add_argument(
        "--postgres-dsn",
        help="PostgreSQL connection DSN (default: 'postgresql://test:test@localhost:5432/test_db')",
    )
    group.add_argument(
        "--postgres-queue-table",
        help="PostgreSQL queue table name (default: 'task_queue')",
    )
    group.add_argument(
        "--postgres-dead-letter-table",
        help="PostgreSQL dead letter table name (default: 'dead_letter_queue')",
    )
    group.add_argument(
        "--postgres-durable-table",
        help="Enable durable PostgreSQL jobs in a dedicated table",
    )
    group.add_argument(
        "--postgres-min-pool-size",
        type=int,
        help="PostgreSQL minimum connection pool size (default: 10)",
    )
    group.add_argument(
        "--postgres-max-pool-size",
        type=int,
        help="PostgreSQL maximum connection pool size (default: 10)",
    )


def _add_redis_args(parser: argparse.ArgumentParser) -> None:
    redis_group = parser.add_argument_group("Redis options")
    redis_group.add_argument(
        "--redis-url",
        type=str,
        help="Redis connection URL (default: 'redis://localhost:6379')",
    )
    redis_group.add_argument(
        "--redis-password",
        type=str,
        help="Redis password (default: None)",
    )
    redis_group.add_argument(
        "--redis-db",
        type=int,
        help="Redis database number (default: 0)",
    )
    redis_group.add_argument(
        "--redis-max-connections",
        type=int,
        help="Redis max connections (default: 100)",
    )
    redis_group.add_argument(
        "--redis-durable-namespace",
        help="Enable the Redis durable jobs preview in an isolated namespace",
    )


def _add_durable_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--driver", choices=("postgres", "redis"), default="postgres")
    _add_postgres_args(parser)
    _add_redis_args(parser)


def add_driver_args(parser: argparse.ArgumentParser, default_driver: str | None = None) -> None:
    """Add common driver configuration arguments to a parser.

    Args:
        parser: Argument parser to add driver arguments to
        default_driver: Optional default driver value to use if not specified
    """
    # Driver selection
    parser.add_argument(
        "--driver",
        type=str,
        choices=list(DRIVERS),
        default=default_driver,
        help="Queue backend",
    )

    _add_redis_args(parser)

    # SQS options
    sqs_group = parser.add_argument_group("SQS options")
    sqs_group.add_argument(
        "--sqs-region",
        type=str,
        help="AWS SQS region (default: 'us-east-1')",
    )
    sqs_group.add_argument(
        "--sqs-queue-url-prefix",
        type=str,
        help="SQS queue URL prefix (default: None)",
    )
    sqs_group.add_argument(
        "--sqs-endpoint-url",
        type=str,
        help="SQS endpoint URL (default: None)",
    )
    sqs_group.add_argument(
        "--aws-access-key-id",
        type=str,
        help="AWS access key ID (default: from AWS_ACCESS_KEY_ID env var)",
    )
    sqs_group.add_argument(
        "--aws-secret-access-key",
        type=str,
        help="AWS secret access key (default: from AWS_SECRET_ACCESS_KEY env var)",
    )

    _add_postgres_args(parser)

    # MySQL options
    mysql_group = parser.add_argument_group("MySQL options")
    mysql_group.add_argument(
        "--mysql-dsn",
        type=str,
        help="MySQL connection DSN (default: 'mysql://test:test@localhost:3306/test_db')",
    )
    mysql_group.add_argument(
        "--mysql-queue-table",
        type=str,
        help="MySQL queue table name (default: 'task_queue')",
    )
    mysql_group.add_argument(
        "--mysql-dead-letter-table",
        type=str,
        help="MySQL dead letter table name (default: 'dead_letter_queue')",
    )
    mysql_group.add_argument(
        "--mysql-min-pool-size",
        type=int,
        help="MySQL minimum connection pool size (default: 10)",
    )
    mysql_group.add_argument(
        "--mysql-max-pool-size",
        type=int,
        help="MySQL maximum connection pool size (default: 10)",
    )

    # RabbitMQ options
    rabbitmq_group = parser.add_argument_group("RabbitMQ options")
    rabbitmq_group.add_argument(
        "--rabbitmq-url",
        type=str,
        help="RabbitMQ connection URL (default: 'amqp://guest:guest@localhost:5672/')",
    )
    rabbitmq_group.add_argument(
        "--rabbitmq-exchange-name",
        type=str,
        help="RabbitMQ exchange name (default: 'asynctasq')",
    )
    rabbitmq_group.add_argument(
        "--rabbitmq-prefetch-count",
        type=int,
        help="RabbitMQ consumer prefetch count (default: 1)",
    )

    # Events options
    events_group = parser.add_argument_group(
        "Event compatibility options",
        "Configure CLI worker events with ASYNCTASQ_EVENTS_* environment variables.",
    )
    events_group.add_argument(
        "--events-redis-url",
        type=str,
        help="Redis URL for event pub/sub (default: None, uses main redis.url)",
    )
    events_group.add_argument(
        "--events-channel",
        type=str,
        help="Redis Pub/Sub channel name for events (default: 'asynctasq:events')",
    )
    events_group.add_argument(
        "--events-enable-event-emitter-redis",
        action="store_true",
        help="Enable Redis Pub/Sub event emitter (default: False)",
    )

    # Task defaults options (worker context only)
    task_defaults_group = parser.add_argument_group("Task defaults options")
    task_defaults_group.add_argument(
        "--task-defaults-queue",
        type=str,
        help="Class task queue setting. Use --queues to select queues for the CLI worker.",
    )
    task_defaults_group.add_argument(
        "--task-defaults-max-attempts",
        type=int,
        help="Fallback total attempts for tasks without an encoded limit (default: 3)",
    )
    task_defaults_group.add_argument(
        "--task-defaults-retry-strategy",
        type=str,
        choices=["fixed", "exponential"],
        help="Retry delay strategy (default: 'exponential')",
    )
    task_defaults_group.add_argument(
        "--task-defaults-retry-delay",
        type=int,
        help="Fallback retry and SQL requeue delay in seconds (default: 60)",
    )
    task_defaults_group.add_argument(
        "--task-defaults-timeout",
        type=int,
        help="Compatibility option. Set execution timeout on the task.",
    )
    task_defaults_group.add_argument(
        "--task-defaults-visibility-timeout",
        type=int,
        help="Compatibility option. Set visibility timeout on the task.",
    )

    # Process pool options (worker context only)
    process_pool_group = parser.add_argument_group(
        "Process pool compatibility options",
        "The CLI worker uses default pools. Customize them through the Worker constructor.",
    )
    process_pool_group.add_argument(
        "--process-pool-size",
        type=int,
        help="Use Worker(process_pool_size=...) to set the pool size.",
    )
    process_pool_group.add_argument(
        "--process-pool-max-tasks-per-child",
        type=int,
        help="Use Worker(process_pool_max_tasks_per_child=...) to set the recycling limit.",
    )

    # Repository options (worker context only)
    repository_group = parser.add_argument_group("Repository options (worker context only)")
    repository_group.add_argument(
        "--repository-keep-completed-tasks",
        action="store_true",
        help="Keep completed tasks for history/audit (default: False)",
    )


def create_parser() -> argparse.ArgumentParser:
    """Create and configure the argument parser.

    Returns:
        Configured argument parser with all subcommands
    """
    parser = argparse.ArgumentParser(
        description="AsyncTasQ - Task queue system for Python",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(
        dest="command",
        help="Available commands",
        required=True,
    )

    # Worker subcommand
    worker_parser = subparsers.add_parser(
        "worker",
        description="Process tasks using the configured driver (Redis by default)",
        help="Start a worker to process tasks",
    )
    add_driver_args(worker_parser)
    worker_parser.add_argument(
        "--task-module",
        action="append",
        dest="task_modules",
        metavar="MODULE",
        help="Import an application task module before starting (repeat for multiple modules)",
    )
    worker_parser.add_argument(
        "--queues",
        type=str,
        help=f"Comma-separated list of queue names to process (default: '{DEFAULT_QUEUE}')",
    )
    worker_parser.add_argument(
        "--concurrency",
        type=int,
        help=f"Maximum number of concurrent tasks (default: {DEFAULT_CONCURRENCY})",
        default=DEFAULT_CONCURRENCY,
    )
    worker_parser.add_argument(
        "--heartbeat-interval",
        type=float,
        metavar="SECONDS",
        help="Worker heartbeat interval (default: 60)",
    )

    # Migrate subcommand
    migrate_parser = subparsers.add_parser(
        "migrate",
        description="Initialize the queue schema for PostgreSQL (default) or MySQL",
        help="Initialize database schema",
    )
    add_driver_args(migrate_parser, default_driver="postgres")
    migrate_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created without making changes (default: False)",
    )
    migrate_parser.add_argument(
        "--force",
        action="store_true",
        help="Force migration even if tables already exist (default: False)",
    )

    tasks_parser = subparsers.add_parser("tasks", help="Manage durable jobs and workers")
    task_commands = tasks_parser.add_subparsers(dest="task_command", required=True)
    inspect_parser = task_commands.add_parser("inspect", help="Read task metadata by ID")
    inspect_parser.add_argument("task_id", metavar="TASK_ID", help="Public task UUID")
    _add_durable_args(inspect_parser)

    cancel_parser = task_commands.add_parser("cancel", help="Cancel or request cancellation by ID")
    cancel_parser.add_argument("task_id", metavar="TASK_ID", help="Public task UUID")
    _add_durable_args(cancel_parser)

    workers_parser = task_commands.add_parser(
        "workers", help="List live durable PostgreSQL workers"
    )
    workers_parser.set_defaults(driver="postgres")
    workers_parser.add_argument(
        "--limit", type=_positive_int, default=100, help="Maximum workers to list"
    )
    _add_postgres_args(workers_parser)

    prune_parser = task_commands.add_parser("prune", help="Delete a batch of finished tasks")
    prune_parser.add_argument(
        "--older-than",
        type=_positive_int,
        required=True,
        metavar="SECONDS",
        help="Age measured from completion",
    )
    prune_parser.add_argument(
        "--limit", type=_positive_int, default=1000, help="Maximum rows to delete (default: 1000)"
    )
    _add_durable_args(prune_parser)

    # Publish subcommand
    publish_parser = subparsers.add_parser(
        "publish",
        description="Publish .env.example file to the consumer project root",
        help="Publish .env.example configuration file",
    )
    publish_parser.add_argument(
        "--output-dir",
        type=str,
        help="Output directory for .env.example file (default: current directory)",
    )
    publish_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing .env.example file (default: False)",
    )

    return parser
