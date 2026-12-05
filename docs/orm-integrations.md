# ORM integrations

The default MessagePack serializer encodes supported ORM instances as model references containing their primary key. The worker loads the referenced row using its own ORM configuration. Commit before dispatching and import the model modules on the worker. A task sees the data available at lookup time. Pass a plain ID and fetch it inside your task when missing rows, transaction boundaries, or relationship loading need application-specific handling.

Install the [ORM and queue extras](installation.md#extras) in both environments, plus the database adapter your ORM uses. An ORM database can be separate from the queue backend. Async decoding supports up to 1,024 references per task. For large batches, pass IDs and query them together.

## SQLAlchemy

For SQLAlchemy, configure a `sessionmaker` or `async_sessionmaker` on the model class or its declarative base. Install `asyncpg` for the `postgresql+asyncpg://` connection scheme, or the adapter for your database. Set `APP_DATABASE_URL` to the application database DSN.

```python
# myapp/models.py
from os import environ

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


engine = create_async_engine(environ["APP_DATABASE_URL"], pool_pre_ping=True)
Base._asynctasq_session_factory = async_sessionmaker(engine, expire_on_commit=False)
```

```python
# myapp/tasks.py
from asynctasq import task

from myapp.models import User


@task(queue="users")
async def greet_user(user: User | None) -> None:
    if user is not None:
        print(f"Hello, {user.name}!", flush=True)
```

With the task and model imported in your async producer, load a committed row in a session and call `await greet_user(user).dispatch()`. The worker imports `myapp.tasks` and listens on `users`. The hook supports composite primary keys and closes its lookup session before handing the model to the task. Open a task-owned session for changes, lazy relationships, or additional queries.

SQLAlchemy mapped dataclasses use primary-key references, including when passed inside a plain dataclass. The plain dataclass arrives as a field dictionary with the model reloaded in the corresponding field. Workers can restore older SQLAlchemy references that stored UUID primary keys as strings.

If an older job stored the model as a field dictionary, redispatch it from the original arguments with the updated producer to include the ORM reference.

Create engines per process. In an embedding app, dispose the engine after its worker has drained. The AsyncTasQ runner disposes an async engine set in global config with `init({"sqlalchemy_engine": engine})`. For an async factory whose connections should be opened on each use, `create_worker_session_factory(dsn)` creates one with `NullPool`. [SQLAlchemy asyncio](https://docs.sqlalchemy.org/en/21/orm/extensions/asyncio.html)

## Django ORM

Use the `django` extra and apply your application's migrations before starting workers. A standalone CLI worker needs `DJANGO_SETTINGS_MODULE` and a call to `django.setup()` before importing tasks that reference Django models. A bootstrap module can do both.

```python
# myapp/worker_setup.py
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")
django.setup()
```

Load the bootstrap module first, followed by the task module that imports the model definitions.

```sh
uv run python -m asynctasq worker --task-module myapp.worker_setup --task-module myapp.tasks --queues users
```

The hook loads the row via `Model.objects.aget(pk=...)`. Use Django's async query methods inside async tasks. Dispatch after the producer's transaction commits. [Django standalone setup](https://docs.djangoproject.com/en/stable/topics/settings/#calling-django-setup-is-required-for-standalone-django-usage) · [Async queries](https://docs.djangoproject.com/en/stable/topics/async/#queries-the-orm)

## Tortoise ORM

Use the `tortoise` extra. For a worker-managed context, set `ASYNCTASQ_TORTOISE_ORM` to a JSON object in `.env`. This example uses a local SQLite file and module names as strings.

```dotenv
ASYNCTASQ_TASK_MODULES=["myapp.tasks"]
ASYNCTASQ_TORTOISE_ORM={"db_url":"sqlite://app.sqlite3","modules":{"models":["myapp.models"]}}
```

```sh
uv run python -m asynctasq worker --queues users
```

The worker attempts safe schema creation at startup, shares the Tortoise context with its tasks, and closes the connections after tasks drain. In a programmatic worker, set the same configuration through `Config(tortoise_orm=...)` or `init(tortoise_config=...)`.

For a database managed by your application, run migrations separately and start the worker inside an initialized Tortoise context. The application owns the connections in that case.

```python
from os import environ

from tortoise.context import TortoiseContext

from asynctasq import Config, DriverFactory, Worker


async def run_worker() -> None:
    config = Config(task_modules=("myapp.tasks",))
    worker = Worker(DriverFactory.create(config.driver, config), queues=["users"], config=config)
    async with TortoiseContext() as orm:
        await orm.init(
            db_url=environ["APP_DATABASE_URL"],
            modules={"models": ["myapp.models"]},
        )
        await worker.start(handle_signals=False)
```

The producer needs an initialized ORM context when it queries models to dispatch. For process tasks, pass IDs and initialize database access within the child. [Tortoise ORM context migration guide](https://tortoise.github.io/migration_guide.html)

## Other supported values

The default serializer also handles `datetime`, `date`, `Decimal`, `UUID`, `set`, `frozenset`, and binary `bytes`.

For custom values, create a `MsgspecSerializer` in each process and use `serializer.register_hook()` to register the same `TypeHook` or `AsyncTypeHook`. Give each hook a unique `type_key` and include that key in its encoded mapping.

Pass the serializer to `Dispatcher(driver, serializer=serializer)` on the producer and to `Worker(queue_driver=driver, serializer=serializer)` on the worker. Submit tasks with `await dispatcher.dispatch(task)` to use the configured serializer. Manage the producer driver's connection in the application lifecycle. [Connection ownership](event-loop-integration.md#connection-ownership)
