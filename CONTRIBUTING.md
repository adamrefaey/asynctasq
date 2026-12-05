# Contributing to AsyncTasQ

Use Python 3.12 or later, [uv](https://docs.astral.sh/uv/getting-started/installation/), and [just](https://github.com/casey/just). Integration tests also need Docker with the Compose plugin.

## Set up your checkout

Fork and clone the repository, then run the following from the root.

```sh
uv sync --locked --all-extras --group dev
uv run --locked --all-extras pre-commit install
```

On Windows ARM64, follow the [release workflow's](.github/workflows/release-checks.yml) sync and check commands. It skips `psycopg2-binary` on that runner and tests Django database integration on Linux.

## Run checks and tests

```sh
just check
uv run --locked --all-extras python -m pytest tests/unit -o addopts='' -q
uv run --locked --all-extras python -m pytest tests/unit/core/test_dispatcher.py -o addopts='' -q
```

`just check` formats and fixes lint issues, then runs Pyright. Review any changes it makes. Tests use pytest's strict asyncio mode. Unit tests can run without broker services.

See the [test infrastructure guide](tests/infrastructure/README.md) for the complete integration setup. With those services running, run the full local CI recipe and pre-commit checks before committing.

```sh
just ci
uv run --locked --all-extras pre-commit run --all-files
```

## Submit a change

- Work on a branch and keep each pull request focused.
- Add regression coverage for behavior changes. Use integration tests to verify real broker or ORM behavior where relevant.
- Update affected guides and run changed examples against the implementation.
- Describe the change, verification, and any upgrade actions in the pull request. Use an informative commit message.
- Follow the [Code of Conduct](CODE_OF_CONDUCT.md). Contributions use the project's [MIT License](LICENSE).

Queue backends implement [`BaseDriver`](src/asynctasq/drivers/base_driver.py) and are selected by [`DriverFactory`](src/asynctasq/core/driver_factory.py). ORM serializers live in the [ORM hook package](src/asynctasq/serializers/hooks/orm). Tests are organized by feature under [`tests/unit`](tests/unit) and [`tests/integration`](tests/integration).

## Release checks

Manually run [Release checks](https://github.com/adamrefaey/asynctasq/actions/workflows/release-checks.yml) to validate a branch or tag. It checks the base wheel, the `fast-loop` extra, and unit tests on Linux x64 and ARM64, macOS ARM64, and Windows x64 and ARM64, using the Python versions in the [matrix](.github/workflows/release-checks.yml). Linux jobs also run the integration suite.

Pushing a `vX.Y.Z` tag invokes the [publishing workflow](.github/workflows/publish-pypi.yml). Tag a commit in `main` history with the matching version in `pyproject.toml`. The workflow checks the built artifacts and runs the release matrix before publishing to TestPyPI and then PyPI.

Configure a Trusted Publisher for `publish-pypi.yml` on each index. Use project `asynctasq-test` and GitHub environment `testpypi` on TestPyPI, and project `asynctasq` and environment `pypi` on PyPI. The repository and workflow settings must match the repository running the workflow. [Trusted Publishing setup](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)
