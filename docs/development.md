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

## Automatic fix and retry

- The planner performs at most one repair after a repairable validation error. Evaluation reuses that planner, grades the first failed attempt as a failure or refusal, and reports the first-attempt score from the same responses. Per-attempt timings are logged separately; each evaluation result includes both attempts and execution time.
- PostgreSQL diagnostic detail is appended only to the repair request. It remains out of user-facing messages and query log entries.
- Existing assertion updates allowed by §10.5 of `docs/specs/fix_and_retry_spec.md`:
  - `tests/test_evaluation.py::test_outcome_mapping`: expects two AI calls only for `SELECT missing_column FROM dataset`, because it now triggers one repair. All other assertions remain unchanged; writes still receive no repair call.
  - `tests/test_evaluation.py::test_cli_demo_writes_filtered_result_and_full_key_hash`: includes the new `repair` field and per-result `repaired`, `first_error`, and `first_grade` fields, and verifies Demo has fixes off.
- No other existing test assertions were changed. The full suite passed after steps 1–5 with, respectively, 339, 352, 355, 362, and 366 passed; 19 Postgres integration tests were skipped at each stage. The final full suite after documentation changes also passed with 366 passed and 19 skipped. The Demo evaluation remains 18 / 27 with its existing scorecard layout. No spec deviations were needed. AI calls in tests are mocked; no real AI API calls were made.

## Monthly profit trend plans

- Numeric monthly trend plans without a revenue or units role, such as profit, now produce a plain monthly SQL query. The date and numeric metric checks remain required, while revenue and units trends retain their `MonthlyTrend` metadata and investigation behavior.
- Coverage includes X05 answer-key grading, invalid date and metric errors, R14 investigation grading, and a Connected AI AppTest that confirms the investigation button is absent. The AppTest uses a mocked AI reply; no real API call is made. The full suite passed with 370 passed and 19 skipped, and the Demo evaluation remained 18 / 27.

## Follow-ups and drill-down

- Added the unchanged hand-checked follow-up cases from `docs/specs/followups.json` as `evals/followups.json`. The evaluation loader accepts optional one-to-three-turn contexts and passes them to planning; empty contexts are omitted from in-memory manifest input so the prior hash stays the same.
- Successful query runs rerender after storing the result and follow-up chain. This makes the newly available **Building on** chip and the Demo-mode standalone-answer note appear in the same interaction. This also makes the latest answer trail visible immediately.
- Drill-down uses the chart's category values as selectable options, caches CSV text distinct counts per dataset fingerprint, and creates a complete question without generating or running it. In Streamlit 1.68, the chart selection event is read from the keyed `VegaLiteState.selection` mapping; the callback uses the spec's `selection_value` helper.
- No existing tests or assertions were changed; coverage was added for generation/planning context, helper behavior, AppTest follow-up and drill-down flows, and evaluation validation and scoring. Tests mock AI requests; no real AI calls were made.
- Step 3 completed with 402 passed and 19 skipped; Step 4 with 405 passed and 19 skipped; Step 5 with 413 passed and 19 skipped. The main Demo evaluation remains 18 / 27, and the follow-up Demo evaluation is 2 / 8.
- The final browser check could not run: Playwright is installed, but its Chromium binaries are absent from this container. The equivalent Demo interaction is covered by the passing `test_demo_drilldown_runs_without_a_followup_chip` AppTest.
- Updated `FOLLOWUP_INSTRUCTIONS` to clarify that a new grouping replaces the earlier grouping unless the question explicitly asks to keep both. No tests were changed.

## Metrics catalog

- Added the unchanged starter catalog as repository-root `metrics.json` and copied the unchanged metric answer key to `evals/metrics.json`. The catalog validates its SQL fragments and exact field requirements, matches longest non-overlapping synonyms, and resolves the first available SQL variant.
- Connected AI receives matched available or missing definitions only for SQLite/CSV questions. Empty-match requests retain their existing prompt and payload, and PostgreSQL requests ignore the catalog. Demo applies the same resolved formulas directly, including for month/day/year groupings, and returns exact missing-field clarifications.
- The app loads the catalog from `BI_METRICS_PATH` or the root default, keyed by path and modification time. CSV datasets show a Metrics tab; PostgreSQL keeps its current panel. Reported definitions appear on the review and answer cards. When Inventory value is unavailable, the Metrics table displays its complete `stock, unit_cost` ingredient pair as specified in §10.3, while a question's missing-field clarification still lists only fields absent from that dataset.
- Evaluation loads the catalog by default; `--no-metrics` disables it and prints `Metrics catalog: off`. Results JSON keys and scorecard structure are unchanged.
- The only edits to existing tests are the three §8.5 assertion changes in `tests/test_evaluation.py`: I02 changes to `correct`, the Demo grade counts and score become 16 correct and 21 / 27, and the near-threshold parameter changes from `0.66669` to `0.77779`. New coverage was added in `tests/test_metrics.py`, `tests/test_metrics_generation.py`, `tests/test_app_metrics.py`, and `tests/test_metrics_eval.py`. No other existing test was changed.
- Full `pytest -q` results after steps 1–5 were 436, 446, 450, 458, and 462 passed, with 19 Postgres integration tests skipped on each run. The §8.4 Demo runs returned 21 / 27 and 18 / 27 for the main cases, 8 / 8 and 2 / 8 for the metric cases, and 2 / 8 for follow-ups.
- The requested browser flow was attempted against a local Demo app using a temporary database with dotenv loading disabled. Playwright could not launch because its Chromium executable is not installed. The equivalent Metrics tab, answer-card badge/definition, and missing-fields flows passed in `tests/test_app_metrics.py`.
- All AI behavior in tests is mocked; no real AI API calls were made. The repository `.env` file was not inspected or printed.

## Connected AI session API keys

- Added OpenAI and U-M GPT Toolkit provider selection and a password API key field to both Connected AI sidebar paths. A typed key is stripped and used for the current Streamlit session; an empty field preserves the existing `.env` settings, and `LLM_BASE_URL` overrides the selected provider endpoint.
- Key and provider changes clear the current analysis. Typed keys are redacted from generated text, errors, captions, and query log fields; Demo mode and `LLMSettings.from_environment()` are unchanged.
- Added seven AppTest cases covering both provider URLs for generation and repair, key privacy across page text and local files, clearing analysis on key/provider changes, environment key fallback, custom base URL override, and Demo mode without a key. All mocked AI calls; no real API calls were made.
- Full `.venv/bin/python -m pytest -q` passed with 469 passed and 19 skipped. The skipped tests are the existing PostgreSQL integration tests that require a configured test database.
