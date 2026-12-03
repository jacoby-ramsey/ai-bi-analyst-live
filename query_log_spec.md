# Spec: Query Log

**Project:** AI BI Analyst (Streamlit + SQLite prototype)
**Build-order step:** 2 of 12 in the feature roadmap (roadmap item #30). This spec is self-contained.
**Baseline:** the code with the completed data-source refactor (step 1), with **94 tests passing**.
**Audience:** An implementation agent. Follow this document literally. Where it is silent, keep the current behavior.

---

## 1. Goal and scope

Record every **Generate SQL** and **Run Query** action to a local log, and let the user browse, download and clear it in the app. The log answers "what was asked, what SQL came back, did it work, and how long did it take?" Step 3 (the evaluation script) will read and write this same log, and step 7 (fix-and-retry) will use it to show how often validation fails.

**In scope**

- A new module `bi_analyst/query_log.py` with a `QueryLog` class that stores entries in a **separate** local SQLite file.
- `app.py` records one entry per Generate click and one per Run click, linking each run to the generation that produced its SQL.
- A **Query log** panel at the bottom of the page showing recent entries, with inspect, download (CSV) and clear.
- One new sidebar caption telling users that questions and SQL are logged on this computer.
- New tests.

**Out of scope (do not build)**

- Logging the investigation feature (its chat questions, drill-downs or the internal queries it runs). Its queries go through `source.run` from `investigation.py`; do not wrap `DataSource` or `DatasetStore` to log them.
- Logging result rows, previews, API keys, base URLs, raw provider requests/responses, or anything from `.env`.
- Analytics, charts, or statistics about the log (step 3 handles scoring).
- Sending the log anywhere. It stays on the user's computer.
- Changes to `generation.py`, `investigation.py`, `investigation_view.py`, `presentation.py`, `storage.py` or `bi_analyst/sources/`.
- Changes to any existing user-visible text, layout or behavior.

**Rules for the implementing agent**

1. All 94 existing tests must pass unchanged.
2. **Logging must never break the app.** A logging failure must not stop, delay or alter a Generate or Run action (§4.4).
3. Never print, log, or copy the API key from `.env` into any file.

---

## 2. What gets logged

Two kinds of entries, written from `app.py`:

| Event | Written when | Outcome values |
| --- | --- | --- |
| `generate` | After a **Generate SQL** click finishes, whether it succeeds or fails | `sql`: SQL was generated and passed validation · `clarification`: the app asked a question instead · `error`: generation or validation failed |
| `run` | After a **Run Query** click finishes, whether it succeeds or fails | `ok`: the query ran · `error`: it failed |

A typical sequence is one `generate` (outcome `sql`) followed by one or more `run` entries pointing back to it.

---

## 3. Storage

### 3.1 Location

- Path from the environment variable `BI_QUERY_LOG_PATH`. If that's unset, use `query_log.sqlite3` in the **same folder** as the dataset database (`BI_DATABASE_PATH`, default `data/analyst.sqlite3`), i.e. `data/query_log.sqlite3`.
- Because the existing tests set `BI_DATABASE_PATH` to a temporary folder, the default also keeps test logs out of the repo.
- `BI_QUERY_LOG=off` (case-insensitive; also `0`, `false`, `no`) disables logging completely: no file is created, nothing is written, and the panel and sidebar caption are hidden.

**Why a separate file:** the dataset database is reopened read-only with an authorizer for user queries, and CSV imports rewrite its tables. Keeping the log in its own file means user SQL can never read it, imports can never touch it, and log writes never share a connection with query execution.

### 3.2 Schema

```sql
CREATE TABLE IF NOT EXISTS query_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL,          -- UTC, ISO 8601 with milliseconds, e.g. 2026-12-01T20:55:03.120Z
    origin          TEXT    NOT NULL DEFAULT 'app' CHECK (origin IN ('app', 'eval')),
    event           TEXT    NOT NULL CHECK (event IN ('generate', 'run')),
    session_id      TEXT    NOT NULL,          -- random per browser session; groups one person's activity
    source_key      TEXT    NOT NULL,          -- source.key, "csv" today
    fingerprint     TEXT,                      -- snapshot.fingerprint at the time (dataset_id for CSV)
    dataset_name    TEXT,                      -- dataset.filename, e.g. retail_sales.csv
    question        TEXT    NOT NULL,          -- as typed, max 2,000 chars
    mode            TEXT    NOT NULL CHECK (mode IN ('demo', 'connected')),
    model           TEXT,                      -- model name for connected mode; NULL in demo mode
    outcome         TEXT    NOT NULL CHECK (outcome IN ('sql', 'clarification', 'ok', 'error')),
    stage           TEXT    CHECK (stage IN ('generation', 'validation', 'execution')),  -- only when outcome = 'error'
    sql             TEXT,                      -- generated or executed SQL, max 20,000 chars
    clarification   TEXT,                      -- max 2,000 chars
    monthly_trend   INTEGER NOT NULL DEFAULT 0 CHECK (monthly_trend IN (0, 1)),  -- 1 if the AI/demo returned a monthly trend plan
    error           TEXT,                      -- the user-facing error message only, max 500 chars
    row_count       INTEGER,                   -- run/ok only
    truncated       INTEGER CHECK (truncated IN (0, 1)),  -- run/ok only
    duration_ms     REAL    NOT NULL,
    generation_id   INTEGER                    -- run only: id of the generate entry whose SQL ran
);
CREATE INDEX IF NOT EXISTS query_log_created ON query_log (created_at);
PRAGMA user_version = 1;
```

Rules:

- Valid combinations: `generate` takes outcome `sql`, `clarification` or `error`; `run` takes `ok` or `error`. `stage` is set if and only if outcome is `error`: `generation` or `validation` for `generate`, `execution` for `run`.
- Text longer than its limit is truncated (not rejected) and ends with `…`.
- `error` holds only the message the user saw (`str(exc)` of `GenerationError` or `QueryError`). These messages are already free of raw provider output.
- **Retention:** keep the newest 5,000 entries (`max_events`). After each insert, delete entries with `id <= newest_id - max_events`.
- The `origin` column exists for step 3: evaluation runs will write `origin='eval'`. The app always writes `'app'`.

---

## 4. The `QueryLog` module

Create `bi_analyst/query_log.py`. It imports only the standard library and pandas. It must not import Streamlit or any other `bi_analyst` module, so step 3 can use it from a plain script.

### 4.1 Types

```python
from dataclasses import dataclass
from typing import Literal

Event = Literal["generate", "run"]
Outcome = Literal["sql", "clarification", "ok", "error"]
Stage = Literal["generation", "validation", "execution"]

@dataclass(frozen=True)
class LogEntry:
    event: Event
    session_id: str
    source_key: str
    question: str
    mode: Literal["demo", "connected"]
    outcome: Outcome
    duration_ms: float
    fingerprint: str | None = None
    dataset_name: str | None = None
    model: str | None = None
    stage: Stage | None = None
    sql: str | None = None
    clarification: str | None = None
    monthly_trend: bool = False
    error: str | None = None
    row_count: int | None = None
    truncated: bool | None = None
    generation_id: int | None = None
    origin: Literal["app", "eval"] = "app"

@dataclass(frozen=True)
class LoggedEntry(LogEntry):
    id: int = 0
    created_at: str = ""
```

### 4.2 Class

```python
class QueryLog:
    def __init__(self, path: Path | str, *, enabled: bool = True, max_events: int = 5000): ...

    @classmethod
    def from_environment(cls, database_path: Path | str) -> "QueryLog": ...
    # Reads BI_QUERY_LOG_PATH and BI_QUERY_LOG as in §3.1.

    enabled: bool              # False when turned off by configuration
    available: bool            # False after any storage failure (§4.4)

    def record(self, entry: LogEntry) -> int | None: ...    # returns the new id, or None if not written
    def recent(self, limit: int = 50) -> list[LoggedEntry]: ...   # newest first
    def get(self, entry_id: int) -> LoggedEntry | None: ...
    def count(self) -> int: ...
    def to_frame(self) -> pd.DataFrame: ...    # all entries, oldest first, columns in schema order
    def to_csv_bytes(self) -> bytes: ...       # to_frame() as UTF-8 CSV with a header row
    def clear(self) -> int: ...                # deletes all entries; returns how many were deleted
```

### 4.3 Behavior

- The file and table are created lazily on the first `record` or read, never when logging is disabled. Create the parent folder if it's missing.
- Each call opens its own short-lived connection: `sqlite3.connect(path, timeout=1)`, used inside `with` and closed afterwards. No connection is kept on the object, since Streamlit reruns the script.
- `record` validates the combinations in §3.2. An invalid `LogEntry` raises `ValueError`; that's a programming error, and the tests cover it. Then it applies truncation, sets `created_at`, inserts, prunes, and returns the id.
- All SQL uses bound parameters; never format values into SQL strings.
- When `enabled` is False: `record` returns `None`, reads return empty results (`[]`, `0`, an empty frame with the schema columns), `clear` returns 0, and no file is created.

### 4.4 Failure handling

- Any `sqlite3.Error` or `OSError` inside a method is caught. The method sets `available = False`, keeps a short safe message in `last_error` ("The query log could not be written. Check BI_QUERY_LOG_PATH."), and returns the disabled-style result. It never raises these errors to the caller.
- Once `available` is False on an instance, later calls return immediately without retrying. A new instance (the next Streamlit rerun) tries again.

---

## 5. Changes to `app.py`

Line numbers refer to `app.py` at the baseline. Only the changes below are allowed.

1. **Imports:** `import time`, `import uuid`, and `from bi_analyst.query_log import LogEntry, QueryLog`.
2. **Create the log** after the source is created (after L101):
   ```python
   query_log = QueryLog.from_environment(os.getenv("BI_DATABASE_PATH", str(ROOT / "data" / "analyst.sqlite3")))
   st.session_state.setdefault("log_session_id", uuid.uuid4().hex)
   ```
3. **Helper**, defined near the top:
   ```python
   def log_entry(**fields) -> int | None:
       return query_log.record(LogEntry(
           session_id=st.session_state["log_session_id"],
           source_key=source.key,
           fingerprint=fingerprint,
           dataset_name=dataset.filename if dataset else None,
           mode="demo" if mode == "Demo mode" else "connected",
           model=None if mode == "Demo mode" else model,
           question=question,
           **fields,
       ))
   ```
   Define it so that it reads `mode`, `model`, `question`, `dataset`, `fingerprint` and `query_log` at call time (a nested function or explicit parameters both work).
4. **`clear_analysis()`** (L34): add `"generation_log_id"` to the list of keys it pops.
5. **Generate** (L259–275): start a timer (`time.perf_counter()`) just before the `try`. Track which step failed: set `stage = "generation"` before calling the generator and `stage = "validation"` just before `source.validate(...)`. After the `try` block, record exactly one entry:
   - SQL generated and validated: `log_entry(event="generate", outcome="sql", sql=generated.sql, monthly_trend=generated.monthly_trend is not None, duration_ms=…)`. Store the returned id in `st.session_state["generation_log_id"]`.
   - Clarification: `outcome="clarification"`, `clarification=generated.clarification`.
   - `GenerationError` or `QueryError`: `outcome="error"`, `stage=stage`, `error=str(exc)`, plus `sql=generated.sql` if generation had returned SQL that then failed validation.
   - `duration_ms` covers generation plus validation.
6. **Run** (L300–314): start a timer before the `try`, then record exactly one entry:
   - Success: `log_entry(event="run", outcome="ok", sql=sql, row_count=len(result.frame), truncated=result.truncated, duration_ms=result.elapsed_ms, generation_id=st.session_state.get("generation_log_id"))`.
   - `QueryError`: `outcome="error"`, `stage="execution"`, `error=str(exc)`, `sql=sql`, `duration_ms` from the timer, plus `generation_id`.
   - Recording happens after `st.session_state["query_result"]` and the investigation context are set, so logging can't affect them.
7. **Sidebar caption:** when `query_log.enabled`, add one caption at the end of the sidebar's data section: "Questions and generated SQL are logged on this computer. See Query log at the bottom of the page." Don't change any existing caption.
8. **Query log panel**, placed just above the footer (before L352), only when `query_log.enabled` (§6).

---

## 6. Query log panel

A collapsed `st.expander` titled **Query log** followed by the entry count, e.g. "Query log · 12 entries". Contents, in order:

1. **If `query_log.available` is False:** `st.warning(query_log.last_error)` and nothing else.
2. **If there are no entries:** `st.caption("No queries logged yet. Generate SQL to start the log.")`.
3. **Recent entries table:** `st.dataframe` of `recent(50)`, newest first, `hide_index=True`, with these columns:

   | Column | Value |
   | --- | --- |
   | Time | `created_at` converted to local time, `YYYY-MM-DD HH:MM:SS` |
   | Event | `Generate` / `Run` |
   | Question | first 80 characters, `…` if longer |
   | Mode | `Demo` / `Connected · <model>` |
   | Outcome | `SQL ready`, `Clarification`, `OK`, or `Error (<stage>)` |
   | Rows | `row_count` for runs, blank otherwise; append ` (truncated)` when truncated |
   | ms | `duration_ms` rounded to 1 decimal place |

4. **Inspect an entry:** `st.selectbox(key="query_log_inspect")` listing the same 50 entries as `#<id> · <Event> · <first 50 chars of question>`. Below it, show the selected entry's full question, its SQL in `st.code(..., language="sql")` if present, the clarification or error if present, and for runs "From generation #<generation_id>".
5. **Download:** `st.download_button("Download log (CSV)", data=query_log.to_csv_bytes(), file_name="query_log.csv", mime="text/csv", key="query_log_download")`. It includes all entries, not just the latest 50.
6. **Clear:** `st.checkbox("I understand this permanently deletes all N entries", key="query_log_clear_confirm")` and `st.button("Clear log", key="query_log_clear", disabled=not confirmed)`. On click, call `clear()`, reset the checkbox, and show `st.success("Cleared N entries.")`. Clearing does not touch the dataset or the current analysis.

The panel reads the log once per rerun (`recent(50)` and `count()`). Don't read the full log except for the download.

---

## 7. Tests

**All 94 existing tests must pass unchanged.**

### 7.1 `tests/test_query_log.py` (no Streamlit)

Use `QueryLog(tmp_path / "log.sqlite3")` and a small helper that builds a valid `LogEntry`.

1. **Round trip:** record a `generate` then a `run`; `recent()` returns them newest first with every field intact, `created_at` in UTC ISO format with milliseconds, and ids increasing.
2. **Schema is exact:** the table's columns, from `PRAGMA table_info`, match §3.2 in name and order. This stops fields like result rows creeping in. `PRAGMA user_version` is 1.
3. **Validation (parametrized):** invalid combinations raise `ValueError`, e.g. `run` with outcome `sql`, `generate` with outcome `ok`, `error` without a stage, a stage without an error, or `mode="other"`.
4. **Truncation:** a 30,000-character SQL is stored as 20,000 characters ending in `…`; same for the error (500) and clarification (2,000) limits.
5. **Retention:** with `max_events=5`, recording 8 entries leaves the newest 5 (ids 4–8).
6. **Clear:** returns the number deleted; `count()` is then 0.
7. **Export:** `to_csv_bytes()` parses back (`pandas.read_csv`) to the same rows, oldest first, with the schema columns as the header.
8. **Disabled:** with `enabled=False`, `record` returns `None`, reads are empty, and the file does not exist afterwards.
9. **Environment:** `from_environment` uses `BI_QUERY_LOG_PATH` when set; otherwise `<dir of database_path>/query_log.sqlite3`; `BI_QUERY_LOG=off`/`0`/`false`/`no` disables it.
10. **Failure is silent:** with the path pointing at an existing **directory**, `record` returns `None`, `available` becomes False, `last_error` is the safe message, and nothing raises. A second call returns `None` immediately.
11. **Isolation from user SQL:** after logging into the default path next to a dataset database, `CsvSqliteSource(...).validate('SELECT * FROM query_log', fp)` raises `QueryError`, and the dataset database has no `query_log` table.

### 7.2 `tests/test_app_query_log.py` (Streamlit `AppTest`)

Reuse `start_app` from `tests/test_app.py`, or copy it: it sets `BI_DATABASE_PATH` to `tmp_path`, so the log lands at `tmp_path / "query_log.sqlite3"`. Read the log in tests with `QueryLog(tmp_path / "query_log.sqlite3")`.

12. **Generate and run are linked:** load the sample, ask "How did total revenue change by month?", Generate, then Run. The log has 2 entries: `generate`/`sql` with `mode="demo"`, `model=None`, `monthly_trend=True`, `dataset_name="retail_sales.csv"`; then `run`/`ok` with `row_count=6`, `truncated=False`, and `generation_id` equal to the generate entry's id. Both have the same `session_id` and `fingerprint`.
13. **Clarification:** "What was our profit by category?" logs `generate`/`clarification` with `sql` NULL and the clarification text the app displayed.
14. **Error:** Generate with an empty question logs `generate`/`error`, `stage="generation"`, with `error` equal to the displayed message ("Enter a question about your dataset first.").
15. **Investigation is not logged:** after test 12's flow, opening the investigation and asking "Was it price or volume?" adds no entries.
16. **Dataset change keeps the log:** after test 12, load the sample again and Generate. The log has 3 entries; the newest has a different `fingerprint` from the first two.
17. **Panel:** the expander label includes the entry count; the table shows the entries; the `query_log_inspect` selectbox shows the selected entry's SQL; the `query_log_download` button exists; checking `query_log_clear_confirm` and clicking `query_log_clear` empties the log and shows "Cleared N entries." Existing results stay on screen.
18. **Logging failure doesn't break the app:** with `BI_QUERY_LOG_PATH` set to a directory, the generate-and-run flow from test 12 still produces the same results and KPI cards with no exception, and the panel shows the warning.
19. **Disabled:** with `BI_QUERY_LOG=off`, the flow from test 12 works, no log file is created, and neither the panel nor the sidebar caption appears.

---

## 8. README updates

- Add a **Query log** section: what is recorded (the fields in plain words), what is never recorded (result rows, API keys, provider responses), where the file lives, how to change its location (`BI_QUERY_LOG_PATH`) or turn it off (`BI_QUERY_LOG=off`), the 5,000-entry retention, and how to download or clear it.
- Add `bi_analyst/query_log.py` to the Project files table.
- Add the two environment variables to `.env.example` as commented-out lines.
- Add an Implementation notes entry for any decision this spec left open.

---

## 9. Implementation steps and definition of done

Run `pytest -q` after each step; every step must end green.

1. Create `bi_analyst/query_log.py` (§3, §4) and `tests/test_query_log.py` items 1–11.
2. Wire logging into `app.py` (§5 items 1–6); add test items 12–16.
3. Add the sidebar caption and the panel (§5 items 7–8, §6); add test items 17–19.
4. Manual check: `streamlit run app.py` with a disposable `BI_DATABASE_PATH`. Run the three README demo questions and one Connected AI question if a key is configured. Inspect each entry in the panel, download the CSV and open it, then clear the log.
5. README and `.env.example` updates (§8).

**Definition of done**

- [ ] All 94 pre-existing tests pass unchanged; all 19 new tests pass.
- [ ] Every Generate and Run click writes exactly one entry. Runs link to their generation; investigation activity writes none.
- [ ] The log is a separate file, unreadable from user SQL and unaffected by CSV imports.
- [ ] No result rows, keys or provider responses are stored, and the schema test enforces the column list.
- [ ] A broken or disabled log never changes what the user sees in the analysis flow.
- [ ] The panel lists, inspects, downloads and clears entries.
- [ ] No existing text, layout or behavior changed apart from the new caption and panel.

## Implementation notes

*(The implementing agent appends decisions and deviations here.)*

- The counted expander loads the recent table and CSV on expansion and stays open when the count changes. The app requires Streamlit 1.55 or newer for this behavior.
- Log paths from the environment expand `~` like the dataset path does. A path pointing to the dataset database makes the log unavailable.
- Runs preserve their generation ID if the original entry is removed by retention or clearing. Clearing preserves the current analysis and its generation ID.
