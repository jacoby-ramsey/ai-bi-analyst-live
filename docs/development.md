# Development notes

## Answer card implementation

- The requested `/Users/coby/Documents/U-M/F26/Vibe Coding/AI-BI-analyst` path and `docs/specs/answer_card_spec.md` were not mounted in this environment. The project was available at `/workspaces/AI-BI-analyst`, with the answer card spec at the repository root, so implementation followed that available spec.
- Updated the existing download-button lookup in `tests/test_app_query_log.py` to select `query_log_download` by key. The answer card adds its own CSV download button, so the old single-button unpack no longer identifies the query-log button. The query-log label and id assertions remain unchanged.
- After the clean baseline, four unreadable duplicate backup paths under `tests/` appeared with names ending in `2.py`. Exact `pytest -q` could not read them, so subsequent test runs used `pytest -q --ignore-glob='* 2.py'`; this retained the complete original test set and all new tests.
- Playwright and Chrome were unavailable for the visual Light/Dark browser check. AppTest exercised all seven sample questions through generation and execution; no screenshots were produced.

## Implementation notes

- The PostgreSQL support changed the existing `tests/test_sources.py` assertion to keep MySQL, rather than PostgreSQL, as the unsupported dialect.
- `db/postgres_seed.sql` contains a development-only password for the throwaway demo database by design. Compose uses `postgres_dev` for its local admin password unless `BI_POSTGRES_ADMIN_PASSWORD` is set in `.env`.
- The optional PostgreSQL integration tests require the seeded demo database. See the setup and test command in the [Postgres specification](specs/postgres_connection_spec.md).

## Existing Codex launcher

`.devcontainer/` and `run-codex.sh` are the author's optional U-M Codex setup. They are not needed to install or run the app.
