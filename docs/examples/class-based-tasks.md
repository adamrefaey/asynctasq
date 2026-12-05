# Class-based task example

Class-based tasks support custom retry and failure hooks. This example reads a local file in the worker's thread pool and logs a terminal failure. In a distributed deployment, provide the same file path on the worker or pass an object-storage key and load it there.

Install the [Redis extra](../installation.md), start a local Redis server, and save the task as `digest_tasks.py`.

```python
from hashlib import file_digest
import logging
from pathlib import Path

from asynctasq import SyncTask, TaskConfig

logger = logging.getLogger(__name__)


class DigestFile(SyncTask):
    config: TaskConfig = {
        "queue": "files",
        "max_attempts": 3,
        "retry_delay": 5,
        "timeout": 30,
    }
    file_path: str

    def execute(self) -> None:
        with Path(self.file_path).open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
        print(f"SHA-256 {digest}", flush=True)

    def should_retry(self, exception: Exception) -> bool:
        return isinstance(exception, OSError) and not isinstance(
            exception, (FileNotFoundError, PermissionError)
        )

    async def failed(self, exception: Exception) -> None:
        logger.error(
            "Digest failed after %d attempt(s): %s",
            self.current_attempt,
            type(exception).__name__,
        )
```

Save the producer as `produce_digest.py`. The inherited constructor sets `file_path` from the keyword argument, which the worker also uses when reconstructing the task.

```python
from pathlib import Path

from asynctasq import init, run

from digest_tasks import DigestFile


async def main() -> None:
    init()
    path = str(Path("sample.txt").resolve())
    print(await DigestFile(file_path=path).dispatch())


if __name__ == "__main__":
    run(main())
```

Create a `sample.txt` file with any text in the project directory. Start the worker in one terminal.

```sh
uv run python -m asynctasq worker --task-module digest_tasks --queues files
```

Run the producer in another terminal from the same directory.

```sh
uv run python produce_digest.py
```

The worker prints the SHA-256 digest. If the file is missing on the worker, `FileNotFoundError` is terminal and `failed()` logs the first attempt. To route the same task to another queue, call `DigestFile(file_path=path).on_queue("other-files")` before dispatch and run a worker for that queue.

[Task definitions](../task-definitions.md) · [Retry and failure behavior](../error-handling-architecture.md)
