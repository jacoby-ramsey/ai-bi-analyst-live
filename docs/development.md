# Development notes

## Implementation notes

- The PostgreSQL support changed the existing `tests/test_sources.py` assertion to keep MySQL, rather than PostgreSQL, as the unsupported dialect.
- `db/postgres_seed.sql` contains a development-only password for the throwaway demo database by design. Compose uses `postgres_dev` for its local admin password unless `BI_POSTGRES_ADMIN_PASSWORD` is set in `.env`.
- The optional PostgreSQL integration tests require the seeded demo database. See the setup and test command in the [Postgres specification](specs/postgres_connection_spec.md).

## Existing Codex launcher

`.devcontainer/` and `run-codex.sh` are the author's optional U-M Codex setup. They are not needed to install or run the app.
