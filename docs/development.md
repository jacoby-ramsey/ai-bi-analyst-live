# Development notes

## Answer card implementation

- Updated the existing download-button lookup in `tests/test_app_query_log.py` to select `query_log_download` by key. The answer card adds its own CSV download button, so the old single-button unpack no longer identifies the query-log button. The query-log label and id assertions remain unchanged.
- After the clean baseline, four unreadable duplicate backup paths under `tests/` appeared with names ending in `2.py`. Exact `pytest -q` could not read them, so subsequent test runs used `pytest -q --ignore-glob='* 2.py'`; this retained the complete original test set and all new tests.
- Playwright and Chrome were unavailable for the visual Light/Dark browser check. AppTest exercised all seven sample questions through generation and execution; no screenshots were produced.

## Implementation notes

- The PostgreSQL support changed the existing `tests/test_sources.py` assertion to keep MySQL, rather than PostgreSQL, as the unsupported dialect.
- `db/postgres_seed.sql` contains a development-only password for the throwaway demo database by design. Compose uses `postgres_dev` for its local admin password unless `BI_POSTGRES_ADMIN_PASSWORD` is set in `.env`.
- The optional PostgreSQL integration tests require the seeded demo database; setup and invocation are below.

## Verified questions and feedback

- Postgres identity SQL and its expected row are carried as private, non-comparing fields on each `VerifiedCase`. This keeps cached case lists self-contained across Streamlit serialization while letting applicability use the identity query from the answer key.
- Postgres expectations reuse the existing `evaluation._validate_expect` validator; `evaluation.py` remains unchanged.
- No existing test assertions were changed. New assertions cover verification, confirmation storage, feedback, and the AppTest workflows.
- The full suite completed with 324 passed and 19 skipped. The Postgres integration tests were skipped because `BI_TEST_POSTGRES_URL` was not configured. The Demo evaluation remained 18 / 27.
- The requested manual answer-card flows were exercised with Streamlit AppTest. Tests mock AI responses; no real AI API calls were made.

## Existing Codex launcher

`.devcontainer/` and `run-codex.sh` are the author's optional U-M Codex setup. They are not needed to install or run the app.

## Running the Postgres integration tests

Start the demo database from the project folder:

```bash
docker compose up -d
```

Set both test connection URLs. These examples use the local demo database on port 5433, the read-only password from `db/postgres_seed.sql`, and the default admin password from `docker-compose.yml`:

```bash
export BI_TEST_POSTGRES_URL='postgresql://bi_readonly:bi_readonly_dev@localhost:5433/bi_demo'
export BI_TEST_POSTGRES_ADMIN_URL='postgresql://postgres:postgres_dev@localhost:5433/bi_demo'
```

Run the tests marked `postgres`:

```bash
.venv/bin/python -m pytest -q -m postgres
```
