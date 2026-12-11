# AI BI Analyst

**[Live demo](https://ai-bi-analyst-live.onrender.com/)** · Demo mode works without a key. For Connected AI, paste your own OpenAI or U-M key in the sidebar. The free host sleeps when idle, so the first load can take up to a minute

AI BI Analyst turns CSVs and optional PostgreSQL data into answers to business questions. Ask in plain English and review the plan and SQL before running it. Results appear in an answer-first card with a chart and table; expand **How this was answered** to inspect the steps, tables used, and SQL, or download the displayed rows as CSV.

The app follows your system's light or dark setting. Switch themes from Streamlit's **⋮** menu.

## Quick start

You need Python 3.11 or newer. Demo mode works locally and does not need an API key.

```bash
git clone https://github.com/jacoby-ramsey/AI-BI-analyst.git
cd AI-BI-analyst
python3 -m venv .venv
# Windows: py -m venv .venv
source .venv/bin/activate              # macOS/Linux
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m streamlit run app.py
```

Open the local URL printed by Streamlit, keep **Demo mode** selected, and click **Load sample sales**. Ask a question, click **Generate SQL**, review the plan and SQL, then click **Run Query**.

## Connected AI

To generate SQL with OpenAI, select **Connected AI**, choose **OpenAI** under **Provider**, and enter your API key in the sidebar. Use a key with a spending limit. The key stays in the current app session and is never stored. You can still configure `OPENAI_API_KEY` in `.env`; the app uses that key when the sidebar field is empty. Never commit `.env` or share its contents.

For the U-M GPT Toolkit, choose **U-M GPT Toolkit** under **Provider** before entering your key. You can also configure `UMICH_OPENAI_API_KEY` in `.env`; when both environment keys are set, the app uses the U-M key. `LLM_BASE_URL` overrides the provider's default endpoint. Connected AI receives the question and schema, not data rows or previews. For a CSV metric question, it also receives the matching fixed metric definitions.

## Optional: connect PostgreSQL

Postgres requires Connected AI and an API key. Docker Desktop must be running. Uncomment the Postgres lines in your `.env` (copied from `.env.example`), then run:

```bash
docker compose up -d
```

Restart the app and select **Demo Postgres (sales)** under **Data source**. The demo database uses synthetic data and local-only credentials. The service is configured to restart automatically; if it does not restart after Docker or your computer restarts, run `docker compose up -d` again.

Use `localhost` in `BI_POSTGRES_URL` when the app runs directly on your computer. Use `host.docker.internal` when the app runs inside the dev container so it can reach PostgreSQL on your Mac.

Try these questions:

- “What is total revenue by category?”
- “How did total revenue change by month?”
- “What was our profit by category?” — PostgreSQL can answer by joining order lines to product costs; the CSV asks for clarification because it has no cost field.

For a database you provide, configure a dedicated read-only user. The app refuses superusers or accounts that can change tables or create objects in the selected schema.

## Safety and privacy

Generated SQL is shown for review and runs only after you click **Run Query**. PostgreSQL queries use a read-only transaction and timeout; an `EXPLAIN` plan check rejects access outside the configured schema, writes, and row locks. Only one `SELECT` or `WITH … SELECT` statement is allowed.

Connected AI receives the question and schema metadata (table and column names, types, comments, and relationships), plus matching fixed metric definitions for CSV metric questions. It does not receive data rows, previews, or query results. Connection passwords are not displayed in the app.

## Automatic fix

In Connected AI mode, if generated SQL fails its check, the app can ask the AI once to correct it before showing the review panel. The correction request includes the question, schema, failed SQL, and check error; it never includes data rows. It does not retry requests to change data, multiple statements, stale data, connection problems, or timeouts, and it never changes or retries SQL after you click **Run Query**. Misspelled double-quoted column names now fail the SQLite check instead of being treated as text.

Successful fixes are marked **Fixed automatically** with a note in the review panel and answer details. Both attempts appear as linked entries in the query log. `scripts/run_eval.py` reports the score with fixes and the first-attempt score without them; use `--no-repair` to turn fixes off.

## Query log

The optional local query log records questions, generated SQL, outcomes, timings, and answer feedback in a separate SQLite file. It does not store API keys or result rows. Disable it with `BI_QUERY_LOG=off`; set `BI_QUERY_LOG_PATH` to choose its location.

## Multiple browser sessions

For a multi-user deployment, set `BI_PER_SESSION_DATA=on` in `.env`. Each browser session gets its own CSV database and confirmed-answer file under `data/sessions/` (or a `sessions/` folder beside a custom `BI_DATABASE_PATH`). Session databases and confirmed-answer files older than 24 hours are removed when the app starts. Leave the setting unset to keep the shared `BI_DATABASE_PATH` behavior.

## Verified answers and feedback

The green **Verified** badge means the displayed result matches a hand-checked answer. A mismatch warning gives the first difference so you can inspect the steps and SQL. Suggestions show verified questions for the sample CSVs and the Postgres demo; other CSVs keep the automatic suggestions.

Use **Helpful** or **Not right** under an answer to record feedback in the query log. After **Helpful**, you can save the result as a confirmed answer. The next matching question and data identity gets a **Confirmed by you** badge; a different result is flagged, and you can remove the saved answer. Feedback buttons remain available when logging is off, but ratings are not recorded.

Confirmed answers are stored in `data/confirmed_answers.json` by default. Set `BI_CONFIRMED_ANSWERS_PATH` to choose another file. To add a verified CSV question, add a table or scalar case with `reference_sql` to `evals/cases.json` as part of the evaluation process. For the Postgres demo, add a case with `reference_sql` to `evals/verified_postgres.json`.

## Follow-ups and drill-down

In **Connected AI**, the **Building on** chip shows which answer the next question will build on. Click its **×** button to start fresh. The AI receives up to the three most recent earlier questions and the SQL you reviewed and ran for them; it never receives the result rows. Follow-ups need Connected AI because Demo mode answers each question on its own.

For a bar chart in either mode, select a category (or click its bar) and choose a breakdown such as month, region, or product. **Use this question** fills in a complete question for you to review, generate, and run. Drill-down does not run a query by itself.

The hand-checked follow-up cases can be evaluated with Connected AI, or compared with the offline Demo baseline of **2 / 8**:

```bash
python scripts/run_eval.py --mode connected --cases evals/followups.json
python scripts/run_eval.py --mode demo --no-log --cases evals/followups.json
```

## Evaluation

Run the offline evaluation suite with:

```bash
python scripts/run_eval.py --mode demo --no-log
```

Demo evaluation makes no AI calls and writes a JSON report under `evals/results/`. With the metrics catalog, the main answer key scores **21 / 27**; use `--no-metrics` to reproduce the **18 / 27** baseline without catalog definitions.

With Connected AI (gpt-4.1), the app scored 27 / 27 on the main questions and 8 / 8 on the follow-up questions (December 2026).

## Metrics catalog

The catalog gives a named business metric one fixed definition every time it is asked for. Connected AI and Demo use matching definitions, and the answer card shows the formula the AI reported using. The six starter metrics are Profit, Profit margin, Average selling price, Average discount, Average order value, and Inventory value.

Edit the read-only catalog in the repository root at `metrics.json`. Set `BI_METRICS_PATH` to use another catalog file. In this version, catalog metrics apply to CSV data; PostgreSQL behavior is unchanged.

The hand-checked metric questions score **8 / 8** in Demo with the catalog and **2 / 8** without it:

```bash
python scripts/run_eval.py --mode demo --no-log --cases evals/metrics.json
python scripts/run_eval.py --mode demo --no-log --cases evals/metrics.json --no-metrics
```

## Running tests

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Tests mock AI requests. The optional real-Postgres integration tests are marked `postgres`; see [Development notes](docs/development.md#running-the-postgres-integration-tests) for setup and invocation.

## Specifications

- [Application specification](docs/specs/AI_BI_Analyst_Spec.md)
- [Development notes](docs/development.md)

## Troubleshooting

- **Could not connect to Postgres:** Start Docker Desktop and run `docker compose up -d`.
- **Connected AI is greyed out:** Enter an API key in the sidebar, or add `OPENAI_API_KEY` or `UMICH_OPENAI_API_KEY` to `.env` and restart the app.
- **A port is already in use:** Run `python -m streamlit run app.py --server.port 8502`.
