# Spec: Data-Source Refactor

**Project:** AI BI Analyst (Streamlit + SQLite prototype)
**Build-order step:** 1 of 12 in the feature roadmap. This spec is self-contained; it depends on no other spec.
**Baseline:** commit `4b24787` ("add chat-driven monthly change investigations"), with **69 tests passing**.
**Audience:** An implementation agent. Follow this document literally. Where it is silent, keep the current behavior.

---

## 1. Goal and scope

Route the app's main query path (validate, run, preview, staleness checks and captions) through one `DataSource` interface, with **no change a user or an existing test can see**. This separates "where the data lives" from the rest of the app. It makes the query path testable on its own, and a second data source can be added later without rewriting `app.py`'s analysis flow or `presentation.py`.

**In scope**

- A new package `bi_analyst/sources/` containing the interface, schema data classes, and a `CsvSqliteSource` adapter that wraps the existing `DatasetStore`.
- `app.py` uses the interface for validate, run, preview, staleness checks and captions.
- New tests proving the adapter matches `DatasetStore` exactly.

**Out of scope (do not build)**

- Any database-server code (Postgres, MySQL, etc.), new dependencies, or a source selector in the UI.
- Changes to `bi_analyst/generation.py`, `bi_analyst/investigation.py`, `bi_analyst/investigation_view.py` or `bi_analyst/presentation.py`. These stay CSV-specific for now (see §3).
- Changes to CSV import rules, the SQLite authorizer, the limits (500 rows, 3 seconds), or the KPI, chart, takeaway or investigation logic.
- Any visible UI change: layout, wording or styling.

**Rules for the implementing agent**

1. All 69 existing tests in `tests/` must pass. The only edits allowed to them are mechanical import changes; record any such edit in the README's Implementation notes.
2. `bi_analyst/storage.py` keeps its public API: `DatasetStore` (including `run_query(..., parameters=...)`), `Dataset`, `Column`, `QueryResult`, `QueryError`, `ImportError`, and the constants. Other modules keep importing from it.
3. Never print, log or commit `.env` or its API key.

---

## 2. Before and after

```
BEFORE                                    AFTER

app.py ─────────► DatasetStore            app.py ─────────► DataSource (interface)
                  (SQLite file)              │                    ▲
                                             │              CsvSqliteSource
                                             │                    │
                                             │              DatasetStore (unchanged)
                                             │                    ▲
                                             └── CSV-only features use source.dataset / source.store:
                                                 upload, Demo mode, Connected AI (generation.py),
                                                 Investigate this change (investigation*.py)
```

Everything on the main query path goes through the interface. The CSV-only features keep using `Dataset` and `DatasetStore` through the adapter's `dataset` and `store` attributes. A future data source would need its own version of those features. That is deliberately not part of this step.

---

## 3. Where the code is coupled today

Line numbers refer to `app.py` at the baseline commit.

| Location | Today | After the refactor |
| --- | --- | --- |
| `app.py` L27, L96 | `store = DatasetStore(path)` | `source = CsvSqliteSource(path)` |
| `app.py` L98–100 | `dataset = store.active()`; errors caught as `sqlite3.Error, OSError, ValueError` | `dataset = source.dataset`, `snapshot = source.snapshot()`; errors arrive as `SourceError`, with the same message shown |
| `app.py` L107–109, L252 | Staleness keyed on `dataset.dataset_id` (`active_dataset_id`, `signature`) | Keyed on `fingerprint` (equal to `dataset_id` for CSV) and `source.key`; session key `active_source_fingerprint` |
| `app.py` L168, L188 | `store.import_csv(...)` for upload and sample | `source.import_csv(...)` |
| `app.py` L214 | `store.preview(dataset)` | `source.preview("main.dataset")` |
| `app.py` L262 | `store.validate_query(sql, dataset.dataset_id)` | `source.validate(sql, fingerprint)` |
| `app.py` L297 | `store.run_query(sql, dataset.dataset_id)` | `source.run(sql, fingerprint)` |
| `app.py` L290, L323 | Hard-coded "3-second runtime limit" and "Executed locally in SQLite" | Built from `source.timeout_seconds` and `source.execution_label`; identical text for CSV |
| `app.py` L300 | `InvestigationContext.from_result(dataset, trend, result)` | Unchanged; `dataset` now comes from `source.dataset` |
| `app.py` L341 | `show_investigation(store, dataset, context)` | `show_investigation(source.store, dataset, context)`, i.e. still the `DatasetStore` |

**Deliberately left CSV-specific** (these use `source.dataset` / `source.store`, not the interface):

- **CSV upload and sample loading**, and the dataset panel's filename, row count, field table and "Numeric fields" metric.
- **Demo mode** (`generate_demo`) and `suggested_questions`.
- **Connected AI** (`generate_with_llm`). It now returns a `monthly_trend` plan, and `parse_generation(content, dataset)` needs the `Dataset` to turn that plan into SQL. Changing `generation.py` would put the investigation feature at risk, so it keeps taking a `Dataset`.
- **Investigate this change** (`investigation.py`, `investigation_view.py`). Its functions take a `DatasetStore` and a `Dataset`, run SQLite-specific SQL (`strftime`, `COLLATE NOCASE`) with bound parameters, and are called that way by `tests/test_investigation.py`.

**Constraints from the existing tests**

- `tests/test_investigation.py` passes a `DatasetStore` (the `store` fixture) directly into `compare`, `period_totals`, `evidence` and related functions. Those signatures must not change.
- `tests/test_analysis.py` calls `generate_with_llm(question, dataset, settings)` and `parse_generation(...)` with a `Dataset`.
- `tests/test_app.py` checks `app.metric[0].value == "24"`, the KPI labels and values, `session_state["query_result"]` as a `QueryResult`, and the investigation session keys (`investigation_context`, `investigation_chat`, `investigation_group`, `investigation_product`, …). The dataset panel's metric order and these session keys must not change. `investigation_context` must still be cleared when the dataset is replaced.

---

## 4. Interface and data classes

Create `bi_analyst/sources/base.py` with the definitions below. They are general enough for a future data source to implement, but only the CSV source is built here. Do not add fields or classes beyond these. Export them from `bi_analyst/sources/__init__.py`, along with `CsvSqliteSource`.

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import pandas as pd

from bi_analyst.storage import QueryResult

Dialect = Literal["sqlite", "postgresql", "mysql"]
Kind = Literal["INTEGER", "REAL", "TEXT", "DATE", "DATETIME", "BOOLEAN", "OTHER"]


class SourceError(ValueError):
    """Readable failure to open or describe a source. The message is safe to display."""


@dataclass(frozen=True)
class ColumnInfo:
    name: str                         # SQL name used in queries
    db_type: str                      # type as the database reports it
    kind: Kind                        # normalized kind
    nullable: bool = True
    primary_key: bool = False
    comment: str | None = None
    original_name: str | None = None  # CSV header as uploaded; None for databases

    @property
    def numeric(self) -> bool:
        return self.kind in {"INTEGER", "REAL"}


@dataclass(frozen=True)
class TableInfo:
    schema: str                       # "main" for the CSV table
    name: str
    columns: tuple[ColumnInfo, ...]
    is_view: bool = False
    comment: str | None = None
    approx_rows: int | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass(frozen=True)
class SchemaSnapshot:
    dialect: Dialect
    server_version: str | None
    default_schema: str
    tables: tuple[TableInfo, ...]
    fingerprint: str = ""             # changes whenever the data changes; dataset_id for CSV


@runtime_checkable
class DataSource(Protocol):
    key: str          # "csv" for the uploaded CSV
    label: str
    dialect: Dialect

    def snapshot(self) -> SchemaSnapshot | None: ...   # None = nothing loaded; cached, no I/O
    def refresh(self) -> SchemaSnapshot | None: ...    # re-reads the source
    def validate(self, sql: str, fingerprint: str) -> None: ...   # raises QueryError
    def run(self, sql: str, fingerprint: str, *, parameters: tuple = (), row_limit: int = 500,
            timeout_seconds: float | None = None) -> QueryResult: ...  # raises QueryError
    def preview(self, table: str, rows: int = 8) -> pd.DataFrame: ...  # raises QueryError

    @property
    def timeout_seconds(self) -> float: ...

    @property
    def execution_label(self) -> str: ...
```

Notes:

- `run()` mirrors `DatasetStore.run_query`, including the `parameters` keyword for bound values. Same order, same names.
- `QueryError` and `QueryResult` stay in `storage.py` and are reused, not redefined, so every caller keeps catching the same exception.
- `bi_analyst/sources/` must not import `generation`, `investigation` or `investigation_view`.

---

## 5. CsvSqliteSource adapter

Create `bi_analyst/sources/csv_source.py`. The adapter is a thin wrapper: every method delegates to the existing `DatasetStore`. Don't copy or rewrite any query, validation or import logic.

```python
import sqlite3
from pathlib import Path

import pandas as pd

from bi_analyst.storage import (
    QUERY_TIMEOUT_SECONDS, TABLE_NAME, Dataset, DatasetStore, QueryError, QueryResult,
)
from .base import ColumnInfo, SchemaSnapshot, SourceError, TableInfo

OPEN_ERROR = "The saved dataset could not be opened. Check BI_DATABASE_PATH and the database file permissions."


def snapshot_from_dataset(dataset: Dataset) -> SchemaSnapshot:
    ...


class CsvSqliteSource:
    key = "csv"
    label = "Uploaded CSV"
    dialect = "sqlite"

    def __init__(self, path: Path | str):
        self.store = DatasetStore(path)
        self._dataset: Dataset | None = None
        self._snapshot: SchemaSnapshot | None = None
        self.refresh()

    @property
    def dataset(self) -> Dataset | None:   # for the CSV-only features in §3
        return self._dataset
```

| Member | Behavior |
| --- | --- |
| `snapshot_from_dataset(dataset)` | `SchemaSnapshot(dialect="sqlite", server_version=sqlite3.sqlite_version, default_schema="main", tables=(TableInfo(schema="main", name=TABLE_NAME, columns=…, approx_rows=dataset.row_count),), fingerprint=dataset.dataset_id)` |
| Column mapping | For each `Column`, in order: `ColumnInfo(name=c.name, db_type="TEXT" if c.kind == "DATE" else c.kind, kind=c.kind, nullable=True, original_name=c.original_name)` |
| `refresh()` | Calls `self.store.active()`. On `sqlite3.Error`, `OSError` or `ValueError`, raises `SourceError(OPEN_ERROR)` (the exact text `app.py` shows today). Saves the `Dataset`, builds the snapshot with `snapshot_from_dataset`, and returns it, or `None` when no dataset exists. |
| `snapshot()` | Returns the cached snapshot. No file access. |
| `validate(sql, fingerprint)` | `self.store.validate_query(sql, fingerprint)`. The store already rejects a stale `dataset_id` with its existing message. |
| `run(sql, fingerprint, *, parameters=(), row_limit=500, timeout_seconds=None)` | `self.store.run_query(sql, fingerprint, parameters=parameters, row_limit=row_limit, timeout_seconds=QUERY_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds)` |
| `preview(table, rows=8)` | Accepts only `"main.dataset"` or `"dataset"`; anything else raises `QueryError("Unknown table.")`. With no dataset, raises `QueryError("Upload a dataset before running a query.")`. Otherwise returns `self.store.preview(self._dataset, rows)`, which keeps the original-header renaming. |
| `timeout_seconds` | `QUERY_TIMEOUT_SECONDS` (3.0) |
| `execution_label` | `"Executed locally in SQLite"` |
| `import_csv(content, filename)` | A CSV-only helper, not part of the interface. Calls `self.store.import_csv(content, filename)`, then `self.refresh()`, and returns the new `Dataset`. Import errors (`storage.ImportError`, `OSError`) propagate unchanged. |

The fingerprint is the existing `dataset_id`, so two current guarantees hold with no new code: a query previewed against one upload is rejected after a new upload, and `InvestigationContext.dataset_id` still matches the active data.

---

## 6. Changes to `app.py`

`bi_analyst/generation.py`, `investigation.py`, `investigation_view.py` and `presentation.py` are **not changed** in this step.

Make exactly these changes to `app.py`. Everything else, including every user-visible string and every investigation call, stays as it is.

1. **Imports:** add `from bi_analyst.sources import CsvSqliteSource, SourceError`. Change the storage import to `from bi_analyst.storage import ImportError as CSVImportError, QueryError, RESULT_ROW_LIMIT`, which removes `DatasetStore`. Remove `import sqlite3` if it's no longer used.
2. **Construction** (replaces L96–100):
   ```python
   try:
       source = CsvSqliteSource(os.getenv("BI_DATABASE_PATH", str(ROOT / "data" / "analyst.sqlite3")))
   except SourceError as exc:
       st.error(str(exc))
       st.stop()
   dataset = source.dataset
   snapshot = source.snapshot()
   fingerprint = snapshot.fingerprint if snapshot else None
   ```
3. **Staleness** (L107–109): key on `(source.key, fingerprint)`, stored in `st.session_state["active_source_fingerprint"]`. It still calls `clear_analysis()` on change, which still calls `clear_investigation()`.
4. **CSV imports** (L168, L188): `store.import_csv(...)` becomes `source.import_csv(...)`. The surrounding error handling, notices and `st.rerun()` stay the same.
5. **Preview tab** (L214): `st.dataframe(source.preview("main.dataset"), …)`.
6. **Signature** (L252): `signature = (source.key, fingerprint, question, mode, model)`.
7. **Generate** (L262): generation calls are unchanged (`generate_demo(question, dataset)` and `generate_with_llm(question, dataset, replace(settings, model=model))`). Validation becomes `source.validate(generated.sql, fingerprint)`. `generated_trend` handling is unchanged.
8. **Run** (L297): `result = source.run(sql, fingerprint)`. The `InvestigationContext.from_result(dataset, trend, result)` lines that follow are unchanged.
9. **Hint under Run Query** (L290): `f"Read-only access · Up to {RESULT_ROW_LIMIT} rows · {source.timeout_seconds:g}-second runtime limit"`, which renders as "3-second", as it does today.
10. **Results caption** (L323): replace the literal "Executed locally in SQLite" with `source.execution_label`.
11. **Investigation** (L341): `show_investigation(source.store, dataset, context)`.
12. Leave the sidebar text "Saved locally in SQLite" alone; it describes the CSV upload, not query execution.

After the change, `app.py` must contain no `DatasetStore`, `store.validate_query`, `store.run_query`, `store.preview` or `store.import_csv`. The only reference to the store is `source.store`, passed to `show_investigation`.

---

## 7. Tests

**All 69 existing tests must pass unchanged** (`test_storage.py`, `test_analysis.py`, `test_app.py`, `test_investigation.py`), apart from mechanical import edits recorded in the README.

Add `tests/test_sources.py`, reusing the fixture pattern from `tests/conftest.py`. Add a `source` fixture: `CsvSqliteSource(tmp_path / "analyst.sqlite3")`. Each item is one test unless it says it's parametrized.

1. **Protocol:** `isinstance(source, DataSource)` is true.
2. **Empty start:** with no dataset, `snapshot()` is `None`, `dataset` is `None`, and `run("SELECT 1", "x")` raises `QueryError`.
3. **Snapshot mirrors the dataset:** after `source.import_csv(retail_sales.csv)`, there is one table `main.dataset`; column names, kinds and original names match `dataset.columns` in order; `fingerprint == dataset.dataset_id`; `approx_rows == 24`.
4. **Known answers through the interface:** run SQL for the README demo questions through `source.run`. Category ranking: Electronics 109,200, Furniture 76,500, Office Supplies 49,300, Accessories 35,200. Monthly: 32,600; 38,100; 43,300; 44,500; 52,300; 59,400. Total: 270,200. Assert each frame equals `store.run_query` on the same SQL (`pandas.testing.assert_frame_equal`).
5. **Bound parameters pass through:** `source.run('SELECT SUM("revenue") AS total FROM dataset WHERE "region" = ?', fp, parameters=("West",))` returns 91,800.
6. **Stale fingerprint:** validate a query, call `import_csv` again, then `source.run(sql, old_fingerprint)` raises `QueryError` with the existing "dataset changed" message, and `snapshot().fingerprint` differs from the old one.
7. **Rejections unchanged (parametrized):** the same SQL cases as `test_rejects_writes_other_tables_multiple_statements_and_unsafe_functions` raise `QueryError` through both `source.validate` and `source.run`.
8. **Limits unchanged:** a query returning more than 500 rows gives `truncated=True` with 500 rows; `timeout_seconds == 3.0`; `execution_label == "Executed locally in SQLite"`.
9. **Preview:** `source.preview("main.dataset")` equals `store.preview(dataset)`; `source.preview("other")` raises `QueryError`.
10. **Open error:** with garbage bytes written to the database path, `CsvSqliteSource(path)` raises `SourceError` with the exact `OPEN_ERROR` text.
11. **App decoupled:** reading `app.py` as text, it contains none of `DatasetStore`, `store.validate_query`, `store.run_query`, `store.preview`, `store.import_csv`.

---

## 8. Implementation steps and definition of done

Do these in order. Run `pytest -q` after each step; every step must end green.

0. **Clean up first:** delete the leftover `bi_analyst/sources/` folder. It holds only compiled `__pycache__` files (`sql_source`, `sql_guard`, `config`, …) from an earlier, abandoned attempt, with no source files. Start from an empty folder so no stale module names are confused with this work.
1. Create `bi_analyst/sources/__init__.py` and `base.py` (§4).
2. Create `csv_source.py` with `snapshot_from_dataset` and `CsvSqliteSource` (§5).
3. Add `tests/test_sources.py` items 1–10. These pass before `app.py` changes.
4. Update `app.py` (§6); add test item 11.
5. Manual smoke test: `streamlit run app.py` against a disposable database (`BI_DATABASE_PATH=/tmp/refactor-check.sqlite3`). Load the sample and confirm the three README demo questions show the same numbers, cards, charts and captions as before. Then run the investigation demo: May→June +7,100 (+13.6%), Electronics +3,200, Studio monitor price/volume 3,147.06 / 52.94, and the West filter. If Chrome is available, also run `scripts/browser_check.py`.
6. README: add `bi_analyst/sources/` to the Project files table, and add an Implementation notes entry describing the refactor and any test-import edits.

**Definition of done**

- [ ] All 69 pre-existing tests pass, with at most mechanical import changes, recorded in the README.
- [ ] All 11 new tests pass.
- [ ] `app.py` validates, runs, previews and checks staleness only through the `DataSource` interface.
- [ ] `generation.py`, `investigation.py`, `investigation_view.py` and `presentation.py` are unchanged.
- [ ] No user-visible change: same text, layout, numbers, KPI cards, charts, investigation behavior and error messages.
- [ ] No database-server code, new dependencies, or UI additions were introduced.

## Implementation notes

- The branch already included monthly investigations. `DataSource.run` accepts an optional `parameters` tuple so investigation queries use the same interface and retain SQL parameter binding. The investigation helpers still accept a `DatasetStore` from existing callers.
- Monthly trend validation accepts the snapshot's `TableInfo` and continues to support the existing `Dataset` call form.
- All pre-existing tests passed as written. The three sample query results and the profit clarification matched the previous app, and `scripts/browser_check.py` passed in Chrome against a disposable database.
