# AI BI Analyst

A working, single-user Streamlit prototype based on [AI_BI_Analyst_Spec.md](AI_BI_Analyst_Spec.md). Upload a CSV, ask a business question, inspect the proposed SQLite query, and click **Run Query** to see a table, a supported chart, and a takeaway derived from the returned values.

## Run

Use Python 3.11 or newer; this project was verified with Python 3.13.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Open **http://localhost:8501**. If the virtual environment is already installed, start directly from this folder:

```bash
.venv/bin/python -m streamlit run app.py
```

The app starts in **Demo mode**, which uses local rules and makes no API calls. Click **Load sample sales** to try it immediately. Only a successful upload or sample load replaces the active dataset.

## Connect the AI

Switch the sidebar to **Connected AI** for LLM-generated SQL. The existing `UMICH_OPENAI_API_KEY` in this project's `.env` is picked up automatically. No changes to your Codex configuration are required. For a new setup, use `.env.example` as a reference and create a local `.env` without committing credentials.

U-M GPT Toolkit:

```dotenv
UMICH_OPENAI_API_KEY=your-key-here
LLM_MODEL=gpt-4.1
```

OpenAI:

```dotenv
OPENAI_API_KEY=your-key-here
LLM_MODEL=gpt-4.1
```

If both keys are set, the U-M key takes precedence. Optional settings:

| Variable | Default / behavior |
| --- | --- |
| `LLM_BASE_URL` | U-M: `https://api.toolkit.umgpt.umich.edu/v1`; OpenAI: `https://api.openai.com/v1` |
| `LLM_MODEL` | `gpt-4.1`; also editable in the sidebar. Use a model enabled for your key. |
| `LLM_API_STYLE` | `responses`; use `chat_completions` for a chat-only compatible gateway. |
| `BI_DATABASE_PATH` | `data/analyst.sqlite3` next to `app.py` |

Restart the app after editing `.env`. Only the question and column names/types are sent to the provider. Uploaded rows, distinct values, previews, results, and the filename are excluded. Values you include in your own question are part of that question. The live U-M integration was verified against a known sample answer.

The API prompt requests either SQL or a clarification when a required metric or field is missing. Generated SQL is validated before it becomes runnable. The app does not silently switch to demo rules if an API request fails.

## Five-minute demo

Load `sample_data/retail_sales.csv` with the sample button. It contains 24 rows with `date`, `product`, `category`, `region`, `units`, and `revenue`, across January–June 2026. For each question, click **Generate SQL**, inspect the preview, then click **Run Query**.

1. **Comparison:** “Which five product categories generated the most revenue?” Electronics leads with **109,200**, followed by Furniture (**76,500**), Office Supplies (**49,300**), and Accessories (**35,200**). The result has a bar chart.
2. **Trend:** “How did total revenue change by month?” Monthly totals are **32,600; 38,100; 43,300; 44,500; 52,300; 59,400**. The line chart is chronological; January to June increased **82.2%**.
3. **Clarification:** “What was our profit by category?” The sample has no profit or cost field, so the app asks for the missing information and keeps execution disabled.

After running the monthly revenue trend, select **Investigate this change** or type “Investigate this change” in **Ask about this change** below the chart. The comparison defaults to May and June, when revenue increased **7,100 (13.6%)**. Select **Electronics**, then ask “Was it price or volume?” to see how 10 additional Studio monitors contributed **3,147.06** and the higher average selling price contributed **52.94**. Open **Show the evidence** to inspect the two sales records and the calculation. Ask “What about just the West?” to review and apply a region filter to the investigation.

Additional checks:

- “What is the total revenue?” returns **270,200**.
- “What is average revenue by category where region = 'West'?” returns Electronics at **18,600**.
- Upload `sample_data/inventory.csv`, then ask “What is total stock by warehouse?” West has **310**; East has **291**.
- Upload an empty file or an inconsistent row: a readable error appears and the active dataset remains available.
- Restart the app: the active dataset is still available. Questions, SQL previews, and results are session-only.

Demo mode supports explicit column names, totals, averages, minimums, maximums, row counts, one grouping field, top-N rankings, day/month/year trends, one explicit `where field = 'value'` or numeric comparison, and an `in YYYY` date filter. It asks for clarification on unsupported calculations, relative dates, or ambiguous metrics. Connected AI supports more flexible phrasing and calculations, subject to the same SQL guardrails. Review the SQL to verify that it answers your business question.

## Query log

The **Query log** at the bottom of the app records each **Generate SQL** and **Run Query** click. It keeps the timestamp, browser session, data source, dataset version and filename, question, generation mode and model, outcome, SQL or clarification, and elapsed time. Entries indicate when generation produced a monthly trend plan. Failures include the stage and the message shown in the app. Successful runs include the row count and whether the results were truncated. Runs link to their generation entry when available.

The log stays on this computer and excludes investigation activity, result rows, previews, API keys, provider URLs, and raw provider requests and responses. It keeps the newest **5,000 entries** in a separate SQLite file. The default is `data/query_log.sqlite3`. If you set `BI_DATABASE_PATH`, the log goes next to that database. Set `BI_QUERY_LOG_PATH` to choose a different file or `BI_QUERY_LOG=off` to disable logging.

Open **Query log** to browse and inspect the 50 most recent entries. **Download log (CSV)** exports all retained entries, oldest first. To delete them, check the confirmation box and click **Clear log**. The active dataset and current analysis stay available.

## Data and query behavior

- CSVs must be UTF-8 and contain a header and populated data. Limits: **10 MB**, **100,000 rows**, **100 columns**. Quoted commas, UTF-8 BOMs, and blank lines are supported. Leading-zero identifiers remain text. ISO dates are recognized; ambiguous locale dates remain text.
- Original headers remain visible. SQL field names are normalized and made unique, including duplicate or unusual headers.
- Import uses a SQLite transaction that stages new data and replaces the active table and metadata together. Parsing or database errors roll the replacement back.
- The SQL runner permits one `SELECT` or `WITH … SELECT`, opens a separate read-only connection, denies access to other tables and metadata, and allows a bounded list of analysis functions. A progress handler interrupts queries after **3 seconds**. Results are capped at **500 rows**; truncation is shown explicitly.
- SQL validation uses `EXPLAIN QUERY PLAN` and does not execute the proposed analysis. Queries run only after **Run Query**. Changing the question, generation settings, or dataset clears the old preview and results. A dataset identity check also rejects stale queries.
- Two-column category comparisons get bar charts; chronological date/month/year results get line charts. Other shapes stay as tables. Takeaways use the displayed values and do not assume a currency. Empty results and missing aggregates have specific messages.

This is a **local, single-user prototype**. It has no authentication or user isolation. All sessions share one active dataset. SQLite persistence requires a writable, persistent filesystem; an ephemeral hosting disk will not retain uploads. Hosting is not configured.

## Verify

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Tests check known totals, CSV errors and transaction rollback, persistence, a second dataset, read-only enforcement, metadata access, query timeout and caps, schema-only AI requests, chart selection, and the Streamlit review/run/clarification/state-reset flow. Automated tests mock external AI calls and do not spend API credits.

For an optional browser check, start the app against a **disposable database** in one terminal:

```bash
BI_DATABASE_PATH=/tmp/ai-bi-browser-test.sqlite3 .venv/bin/python -m streamlit run app.py
```

Then, with Google Chrome installed:

```bash
.venv/bin/python scripts/browser_check.py
```

This loads the sample, runs both chart scenarios, attempts a malformed upload, checks question invalidation, and captures desktop/mobile screenshots in ignored `artifacts/browser/`. It replaces the dataset in the running test app.

## Project files

| Path | Purpose |
| --- | --- |
| `app.py`, `assets/style.css` | Single-screen Streamlit workspace and styling |
| `bi_analyst/sources/` | `DataSource` interface, schema snapshots, and CSV-to-SQLite adapter |
| `bi_analyst/storage.py` | CSV validation, SQLite persistence, guarded execution |
| `bi_analyst/query_log.py` | Local query log storage, retention, and CSV export |
| `bi_analyst/generation.py` | Schema-only API integration and offline demo rules |
| `bi_analyst/presentation.py` | Chart selection and result-grounded takeaways |
| `sample_data/` | Retail and inventory demo CSVs |
| `tests/` | Backend and Streamlit integration tests |

## Implementation notes

The app uses `DataSource` for schema snapshots, previews, query validation, and execution. It uses the source key and snapshot fingerprint to clear stale analysis. `CsvSqliteSource` delegates to `DatasetStore` and preserves the original SQLite prompt and schema payload.

The monthly investigation uses bound SQL values, so `DataSource.run` accepts an optional `parameters` tuple. Connected AI can validate monthly trend plans against the snapshot's table metadata. All pre-existing tests passed as written.

The query log uses a stateful expander to load the table and CSV when the panel is open. This requires Streamlit 1.55 or newer. The log treats any path pointing to the dataset database as unavailable. Run entries keep their original generation ID even if clearing or retention has removed that generation entry.

## Existing Codex launcher

`./run-codex.sh` still loads the U-M key from `.env` and starts Codex with `.codex-home/config.toml`. The launcher and its configuration are separate from the Streamlit app and have been preserved.

Reference APIs: [Streamlit](https://docs.streamlit.io/develop/api-reference), [Python SQLite](https://docs.python.org/3/library/sqlite3.html), [U-M GPT Toolkit](https://www.its.umich.edu/computing/ai/gpt-toolkit-in-depth).
