# Installation

## Table of Contents

- [Installation](#installation)
  - [Table of Contents](#table-of-contents)
  - [Requirements](#requirements)
  - [Using uv (Recommended)](#using-uv-recommended)
  - [Using pip](#using-pip)

## Requirements

- **Python 3.12+** (required)

## Using uv (Recommended)

[uv](https://github.com/astral-sh/uv) is a fast Python package installer and resolver.

```bash
# Basic installation
uv add asynctasq

# With specific drivers
uv add "asynctasq[redis]"      # Redis support
uv add "asynctasq[postgres]"   # PostgreSQL support
uv add "asynctasq[mysql]"      # MySQL support
uv add "asynctasq[rabbitmq]"   # RabbitMQ support
uv add "asynctasq[sqs]"        # AWS SQS support

# With ORM support
uv add "asynctasq[sqlalchemy]" # SQLAlchemy
uv add "asynctasq[django]"     # Django
uv add "asynctasq[tortoise]"   # Tortoise ORM

# With framework integrations
uv add "asynctasq[fastapi]"    # FastAPI integration

# With monitoring support (real-time events)
uv add "asynctasq[monitor]"    # Redis Pub/Sub for events

# With Redis and the platform's event loop accelerator
uv add "asynctasq[redis,fast-loop]"

# Complete installation with all features
uv add "asynctasq[all]"
```

## Using pip

```bash
# Basic installation
pip install asynctasq

# With specific drivers
pip install "asynctasq[redis]"
pip install "asynctasq[postgres]"
pip install "asynctasq[mysql]"
pip install "asynctasq[rabbitmq]"
pip install "asynctasq[sqs]"

# With ORM support
pip install "asynctasq[sqlalchemy]"
pip install "asynctasq[django]"
pip install "asynctasq[tortoise]"

# With framework integrations
pip install "asynctasq[fastapi]"

# With monitoring support
pip install "asynctasq[monitor]"

# With Redis and the platform's event loop accelerator
pip install "asynctasq[redis,fast-loop]"

# Complete installation
pip install "asynctasq[all]"
```

The `fast-loop` extra installs uvloop on Linux and macOS or Winloop on Windows on supported CPython builds. The `all` extra includes it. With a base or driver-only install, AsyncTasQ uses standard asyncio unless you have installed the accelerator separately. [Event loop integration](event-loop-integration.md#pattern-2-using-asynctasqs-runner)

**Next Steps:**

1. **Configuration:** Set up your queue driver via [Environment Variables Guide](environment-variables.md)
2. **Task Definitions:** Learn how to define tasks in [Task Definitions](task-definitions.md)
3. **Running Workers:** Start processing tasks with [Running Workers](running-workers.md)
