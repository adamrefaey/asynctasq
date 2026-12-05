Check current upstream documentation for dependencies or APIs you change, and verify examples against the repository implementation.

Run `just check` during development. For focused tests, use `uv run --locked --all-extras python -m pytest` with a test path. Start the services in the [test infrastructure guide](../tests/infrastructure/README.md) before integration tests.

Run `just ci` successfully before committing. Prefer focused tests during iteration.
