"""Atomic CSV replacement and a deliberately small read-only SQLite surface."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMPORT_ROWS = 100_000
MAX_COLUMNS = 100
RESULT_ROW_LIMIT = 500
QUERY_TIMEOUT_SECONDS = 3.0
TABLE_NAME = "dataset"


class ImportError(ValueError):
    """A readable import failure that leaves the current dataset untouched."""


class QueryError(ValueError):
    """An invalid, stale, or interrupted query."""

    def __init__(self, message: str = "", *, repairable: bool = True, detail: str | None = None):
        super().__init__(message)
        self.repairable = repairable
        self.detail = detail


@dataclass(frozen=True)
class Column:
    name: str
    original_name: str
    kind: str
    null_count: int

    @property
    def numeric(self) -> bool:
        return self.kind in {"INTEGER", "REAL"}


@dataclass(frozen=True)
class Dataset:
    dataset_id: str
    filename: str
    row_count: int
    columns: tuple[Column, ...]
    uploaded_at: str
    size_bytes: int

    def schema_for_llm(self) -> dict:
        # Deliberately exclude rows, distinct values, and the filename.
        return {
            "table": TABLE_NAME,
            "columns": [
                {"name": c.name, "original_header": c.original_name, "type": c.kind}
                for c in self.columns
            ],
        }


@dataclass
class QueryResult:
    frame: pd.DataFrame
    elapsed_ms: float
    truncated: bool
    row_limit: int


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _column_names(headers: list[str]) -> list[str]:
    names, used = [], set()
    for index, header in enumerate(headers, 1):
        ascii_header = unicodedata.normalize("NFKD", header).encode("ascii", "ignore").decode()
        base = re.sub(r"[^a-z0-9]+", "_", ascii_header.lower()).strip("_")
        base = base[:80] or f"column_{index}"
        if base[0].isdigit() or base in {"rowid", "oid", "_rowid_"}:
            base = "field_" + base
        name, suffix = base, 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        names.append(name)
        used.add(name)
    return names


def _infer_column(values: list[str]) -> tuple[str, list]:
    cleaned = [value.strip() or None for value in values]
    populated = [value for value in cleaned if value is not None]
    if not populated:
        return "TEXT", cleaned

    integer_pattern = r"[+-]?(?:0|[1-9]\d*)"
    if all(re.fullmatch(integer_pattern, value) for value in populated):
        numbers = [int(value) if value is not None else None for value in cleaned]
        if all(-(2**63) <= value < 2**63 for value in numbers if value is not None):
            return "INTEGER", numbers
        return "TEXT", cleaned

    numeric_pattern = r"[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?"
    if all(re.fullmatch(numeric_pattern, value) for value in populated):
        numbers = [float(value) if value is not None else None for value in cleaned]
        if all(math.isfinite(value) for value in numbers if value is not None):
            return "REAL", numbers

    # Infer only unambiguous ISO dates, not locale-dependent 01/02/26 strings.
    if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ].+)?", value) for value in populated):
        try:
            parsed = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in populated]
            if parsed:
                return "DATE", cleaned
        except ValueError:
            pass
    return "TEXT", cleaned


def parse_csv(content: bytes) -> tuple[list[Column], list[tuple]]:
    if not content or not content.strip():
        raise ImportError("This file is empty. Choose a CSV with a header and at least one data row.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise ImportError("This file is too large. The prototype accepts CSV files up to 10 MB.")
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportError("Save the file as a UTF-8 CSV and upload it again.") from exc
    if "\x00" in decoded:
        raise ImportError("This file contains binary characters. Choose a plain-text CSV.")

    reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
    try:
        headers = next(reader, [])
        if not headers or any(not header.strip() for header in headers):
            raise ImportError("Every column needs a name in the first row of the CSV.")
        if len(headers) > MAX_COLUMNS:
            raise ImportError(f"Use a CSV with no more than {MAX_COLUMNS} columns.")
        rows = []
        for row in reader:
            if not row:  # Ignore genuinely blank lines, but retain rows of empty fields.
                continue
            if len(row) != len(headers):
                raise ImportError(
                    f"CSV line {reader.line_num} has {len(row)} fields; the header has {len(headers)}. "
                    "Check commas and quoted values."
                )
            rows.append(row)
            if len(rows) > MAX_IMPORT_ROWS:
                raise ImportError(f"Use a CSV with no more than {MAX_IMPORT_ROWS:,} rows.")
    except csv.Error as exc:
        raise ImportError(f"The CSV is malformed near line {reader.line_num}: {exc}.") from exc
    if not rows or not any(any(value.strip() for value in row) for row in rows):
        raise ImportError("The CSV has no data. Include at least one populated row below the header.")

    columns, converted = [], []
    for index, name in enumerate(_column_names(headers)):
        kind, values = _infer_column([row[index] for row in rows])
        columns.append(Column(name, headers[index], kind, values.count(None)))
        converted.append(values)
    return columns, list(zip(*converted))


class DatasetStore:
    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser().resolve()

    def active(self) -> Dataset | None:
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as connection:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_dataset_meta'"
            ).fetchone()
            if not exists:
                return None
            record = connection.execute("SELECT payload FROM _dataset_meta WHERE id=1").fetchone()
        if not record:
            return None
        payload = json.loads(record[0])
        payload["columns"] = tuple(Column(**column) for column in payload["columns"])
        return Dataset(**payload)

    def import_csv(self, content: bytes, filename: str) -> Dataset:
        columns, rows = parse_csv(content)
        dataset = Dataset(
            dataset_id=uuid.uuid4().hex,
            filename=filename.replace("\\", "/").split("/")[-1][:255] or "uploaded.csv",
            row_count=len(rows),
            columns=tuple(columns),
            uploaded_at=datetime.now(timezone.utc).isoformat(),
            size_bytes=len(content),
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=3)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DROP TABLE IF EXISTS _incoming_data")
            definition = ", ".join(
                f"{quote_identifier(c.name)} {'TEXT' if c.kind == 'DATE' else c.kind}" for c in columns
            )
            connection.execute(f"CREATE TABLE _incoming_data ({definition})")
            placeholders = ",".join("?" for _ in columns)
            connection.executemany(f"INSERT INTO _incoming_data VALUES ({placeholders})", rows)
            connection.execute(f"DROP TABLE IF EXISTS {TABLE_NAME}")
            connection.execute(f"ALTER TABLE _incoming_data RENAME TO {TABLE_NAME}")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS _dataset_meta (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT OR REPLACE INTO _dataset_meta (id, payload) VALUES (1, ?)",
                (json.dumps(asdict(dataset)),),
            )
            connection.commit()
        except (sqlite3.Error, OverflowError) as exc:
            connection.rollback()
            raise ImportError("The dataset could not be saved. Your previous dataset is still active.") from exc
        finally:
            connection.close()
        return dataset

    def preview(self, dataset: Dataset, rows: int = 8) -> pd.DataFrame:
        fields = ", ".join(quote_identifier(c.name) for c in dataset.columns)
        result = self.run_query(f"SELECT {fields} FROM dataset LIMIT {int(rows)}", dataset.dataset_id)
        originals = [c.original_name for c in dataset.columns]
        result.frame.columns = [
            c.original_name if originals.count(c.original_name) == 1 else f"{c.original_name} [{c.name}]"
            for c in dataset.columns
        ]
        return result.frame

    def validate_query(self, sql: str, dataset_id: str) -> None:
        self._query(sql, dataset_id, explain=True)

    def run_query(
        self,
        sql: str,
        dataset_id: str,
        *,
        parameters: tuple = (),
        row_limit: int = RESULT_ROW_LIMIT,
        timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    ) -> QueryResult:
        if not 1 <= row_limit <= RESULT_ROW_LIMIT:
            raise QueryError(f"The display limit must be between 1 and {RESULT_ROW_LIMIT} rows.")
        return self._query(sql, dataset_id, parameters=parameters, row_limit=row_limit, timeout_seconds=timeout_seconds)

    def _query(
        self,
        sql: str,
        dataset_id: str,
        *,
        explain: bool = False,
        parameters: tuple = (),
        row_limit: int = RESULT_ROW_LIMIT,
        timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    ) -> QueryResult:
        if not isinstance(sql, str) or not re.match(r"^\s*(SELECT|WITH)\b", sql, re.IGNORECASE):
            raise QueryError("Only a single read-only SELECT query is allowed.", repairable=False)
        if len(sql) > 20_000:
            raise QueryError("The SQL is too long. Try a simpler question.")
        if not self.path.exists():
            raise QueryError("Upload a dataset before running a query.", repairable=False)
        started = time.monotonic()
        deadline = started + min(max(timeout_seconds, 0.001), QUERY_TIMEOUT_SECONDS)
        connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            if hasattr(connection, "setconfig"):
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            current = connection.execute("SELECT payload FROM _dataset_meta WHERE id=1").fetchone()
            if not current or json.loads(current[0])["dataset_id"] != dataset_id:
                raise QueryError(
                    "The dataset changed. Generate a new SQL preview before running it.", repairable=False,
                )
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 20_100)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 200_000)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, MAX_COLUMNS)
            connection.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 50)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 20)
            denied_actions = []

            def authorize(action, arg1, arg2, database, source):
                decision = _authorize(action, arg1, arg2, database, source)
                if decision == sqlite3.SQLITE_DENY:
                    denied_actions.append(action)
                return decision

            connection.set_authorizer(authorize)
            connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            cursor = connection.execute(("EXPLAIN QUERY PLAN " if explain else "") + sql, parameters)
            records = cursor.fetchmany(row_limit + 1)
            fields = [item[0] for item in cursor.description]
            if len(fields) != len(set(fields)):
                raise QueryError("Each result column needs a unique name. Generate a query with distinct aliases.")
            return QueryResult(
                pd.DataFrame(records[:row_limit], columns=fields),
                elapsed_ms=(time.monotonic() - started) * 1000,
                truncated=len(records) > row_limit,
                row_limit=row_limit,
            )
        except sqlite3.Error as exc:
            message = str(exc)
            if "interrupted" in message or time.monotonic() > deadline:
                raise QueryError(
                    "The query exceeded the runtime limit. Try a narrower question.", repairable=False,
                ) from exc
            if any(word in message.lower() for word in ("authorized", "prohibited", "readonly")):
                not_repairable = (
                    "readonly" in message.lower()
                    or any(action not in {sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION} for action in denied_actions)
                )
                raise QueryError(
                    "This query is not allowed. Read only the active dataset using standard analysis functions.",
                    repairable=not not_repairable,
                ) from exc
            if "one statement" in message:
                raise QueryError("Only one SQL statement can run at a time.", repairable=False) from exc
            raise QueryError(f"SQLite could not run this query: {message}") from exc
        finally:
            connection.close()


SAFE_FUNCTIONS = {
    "sum", "avg", "min", "max", "count", "total", "round", "abs", "coalesce", "ifnull",
    "nullif", "lower", "upper", "trim", "ltrim", "rtrim", "length", "substr", "substring",
    "replace", "instr", "strftime", "date", "datetime", "time", "julianday", "unixepoch",
    "row_number", "rank", "dense_rank", "lag", "lead", "first_value", "last_value", "ntile",
    "percent_rank", "cume_dist", "like", "glob",
}


def _authorize(action: int, arg1: str | None, arg2: str | None, database: str | None, source) -> int:
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
        return sqlite3.SQLITE_OK
    # SQLite reports database=None for the implicit read used by COUNT(*).
    if action == sqlite3.SQLITE_READ and arg1 == TABLE_NAME and database in {"main", None}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in SAFE_FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY
