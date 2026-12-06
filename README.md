# AI BI Analyst

AI BI Analyst turns CSVs and optional PostgreSQL data into answers to business questions. Ask in plain English and review the plan and SQL before running it. Results appear in an answer-first card with a chart and table; expand **How this was answered** to inspect the steps, tables used, and SQL, or download the displayed rows as CSV.

The app follows your system's light or dark setting. Switch themes from Streamlit's **⋮** menu.

<!-- TODO: add a screenshot or GIF here -->

## Quick start

You need Python 3.11 or newer. Demo mode works locally and does not need an API key.

```bash
python -m venv .venv
source .venv/bin/activate              # macOS/Linux
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m streamlit run app.py
```

Open the local URL printed by Streamlit, keep **Demo mode** selected, and click **Load sample sales**. Ask a question, click **Generate SQL**, review the plan and SQL, then click **Run Query**.

## Connected AI

To generate SQL with OpenAI, copy `.env.example` to `.env` and set `OPENAI_API_KEY` there. Restart the app, select **Connected AI**, and enter a question. Never commit `.env` or share its contents.

The U-M GPT Toolkit is an alternative: set `UMICH_OPENAI_API_KEY` instead. If both keys are configured, the app uses the U-M key. Connected AI receives the question and schema, not data rows or previews.

## Optional: connect PostgreSQL

The optional local PostgreSQL demo requires Docker Desktop. Copy the Postgres lines from `.env.example` into `.env`, then run:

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

Connected AI receives the question and schema metadata (table and column names, types, comments, and relationships). It does not receive data rows, previews, or query results. Connection passwords are not displayed in the app.

## Query log

The optional local query log records questions, generated SQL, outcomes, and timings in a separate SQLite file. It does not store API keys or result rows. Disable it with `BI_QUERY_LOG=off`; set `BI_QUERY_LOG_PATH` to choose its location.

## Evaluation

Run the offline evaluation suite with:

```bash
python scripts/run_eval.py --mode demo --no-log
```

Demo evaluation makes no AI calls and writes a JSON report under `evals/results/`. The current baseline scores **18 / 27**; this score measures the limited demo planner, not Connected AI.

## Running tests

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Tests mock AI requests. The optional real-Postgres integration tests are marked `postgres`; setup and invocation details are in the [Postgres specification](docs/specs/postgres_connection_spec.md).

## Specifications

- [Application specification](docs/specs/AI_BI_Analyst_Spec.md)
- [Postgres connection specification](docs/specs/postgres_connection_spec.md)
- [Development notes](docs/development.md)
