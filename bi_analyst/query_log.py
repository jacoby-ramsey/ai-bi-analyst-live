"""Local storage for SQL generation and execution events."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pandas as pd

Event = Literal["generate", "run"]
Outcome = Literal["sql", "clarification", "ok", "error"]
Stage = Literal["generation", "validation", "execution"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL,
    origin          TEXT    NOT NULL DEFAULT 'app' CHECK (origin IN ('app', 'eval')),
    event           TEXT    NOT NULL CHECK (event IN ('generate', 'run')),
    session_id      TEXT    NOT NULL,
    source_key      TEXT    NOT NULL,
    fingerprint     TEXT,
    dataset_name    TEXT,
    question        TEXT    NOT NULL,
    mode            TEXT    NOT NULL CHECK (mode IN ('demo', 'connected')),
    model           TEXT,
    outcome         TEXT    NOT NULL CHECK (outcome IN ('sql', 'clarification', 'ok', 'error')),
    stage           TEXT    CHECK (stage IN ('generation', 'validation', 'execution')),
    sql             TEXT,
    clarification   TEXT,
    monthly_trend   INTEGER NOT NULL DEFAULT 0 CHECK (monthly_trend IN (0, 1)),
    error           TEXT,
    row_count       INTEGER,
    truncated       INTEGER CHECK (truncated IN (0, 1)),
    duration_ms     REAL    NOT NULL,
    generation_id   INTEGER
);
CREATE INDEX IF NOT EXISTS query_log_created ON query_log (created_at);
PRAGMA user_version = 1;
"""
_FEEDBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT    NOT NULL,
    run_id      INTEGER NOT NULL,
    rating      TEXT    NOT NULL CHECK (rating IN ('up', 'down')),
    session_id  TEXT    NOT NULL
);
"""
_REPAIR_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_repairs (
    repair_id  INTEGER PRIMARY KEY,
    failed_id  INTEGER NOT NULL
);
"""
_COLUMNS = (
    "id", "created_at", "origin", "event", "session_id", "source_key", "fingerprint", "dataset_name",
    "question", "mode", "model", "outcome", "stage", "sql", "clarification", "monthly_trend", "error",
    "row_count", "truncated", "duration_ms", "generation_id",
)
_INSERT = """
INSERT INTO query_log (
    created_at, origin, event, session_id, source_key, fingerprint, dataset_name, question, mode,
    model, outcome, stage, sql, clarification, monthly_trend, error, row_count, truncated,
    duration_ms, generation_id
) VALUES (
    :created_at, :origin, :event, :session_id, :source_key, :fingerprint, :dataset_name, :question, :mode,
    :model, :outcome, :stage, :sql, :clarification, :monthly_trend, :error, :row_count, :truncated,
    :duration_ms, :generation_id
)
"""
_TEXT_LIMITS = {"question": 2000, "sql": 20000, "clarification": 2000, "error": 500}
_ERROR_MESSAGE = "The query log could not be written. Check BI_QUERY_LOG_PATH."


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


def _validate(entry: LogEntry) -> None:
    outcomes = {"generate": ("sql", "clarification", "error"), "run": ("ok", "error")}
    error_stages = {"generate": ("generation", "validation"), "run": ("execution",)}
    if entry.outcome not in outcomes.get(entry.event, ()):
        raise ValueError("Invalid outcome for query log event.")
    stages = error_stages[entry.event] if entry.outcome == "error" else (None,)
    if entry.stage not in stages:
        raise ValueError("Invalid stage for query log event and outcome.")
    if entry.mode not in ("demo", "connected") or entry.origin not in ("app", "eval"):
        raise ValueError("Invalid query log mode or origin.")
    if entry.mode == "demo" and entry.model is not None:
        raise ValueError("Demo log entries have no model.")
    if entry.outcome != "ok" and (entry.row_count is not None or entry.truncated is not None):
        raise ValueError("Only successful runs can have row counts and truncation status.")
    if entry.event != "run" and entry.generation_id is not None:
        raise ValueError("Only runs can link to a generation.")


def _logged_entry(row: sqlite3.Row) -> LoggedEntry:
    values = dict(row)
    values["monthly_trend"] = bool(values["monthly_trend"])
    if values["truncated"] is not None:
        values["truncated"] = bool(values["truncated"])
    return LoggedEntry(**values)


class QueryLog:
    def __init__(self, path: Path | str, *, enabled: bool = True, max_events: int = 5000):
        self.path = Path(path)
        self.enabled = enabled
        self.available = True
        self.last_error: str | None = None
        self.max_events = max_events

    @classmethod
    def from_environment(cls, database_path: Path | str) -> QueryLog:
        database_path = Path(database_path)
        path = os.getenv("BI_QUERY_LOG_PATH", str(database_path.parent / "query_log.sqlite3"))
        enabled = os.getenv("BI_QUERY_LOG", "").strip().lower() not in {"off", "0", "false", "no"}
        log = cls(path, enabled=enabled)
        if enabled:
            try:
                database_path = database_path.expanduser()
                log.path = log.path.expanduser()
                if log.path.resolve() == database_path.resolve() or log.path.samefile(database_path):
                    log._mark_unavailable()
            except FileNotFoundError:
                pass
            except (OSError, RuntimeError):
                log._mark_unavailable()
        return log

    def _mark_unavailable(self) -> None:
        self.available = False
        self.last_error = _ERROR_MESSAGE

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=1)) as connection, connection:
            connection.row_factory = sqlite3.Row
            if connection.execute("PRAGMA user_version").fetchone()[0] == 0:
                connection.executescript(_SCHEMA)
            connection.executescript(_FEEDBACK_SCHEMA)
            connection.executescript(_REPAIR_SCHEMA)
            yield connection

    def record(self, entry: LogEntry, *, repair_of: int | None = None) -> int | None:
        if not self.enabled or not self.available:
            return None
        _validate(entry)
        if repair_of is not None and (entry.event != "generate" or type(repair_of) is not int or repair_of <= 0):
            raise ValueError("A repair link requires a generate entry and a positive failed entry id.")
        values = asdict(entry)
        values["created_at"] = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        for column, limit in _TEXT_LIMITS.items():
            value = values[column]
            if value is not None and len(value) > limit:
                values[column] = value[:limit - 1] + "…"
        try:
            with self._connection() as connection:
                entry_id = connection.execute(_INSERT, values).lastrowid
                if repair_of is not None:
                    connection.execute(
                        "INSERT INTO query_repairs (repair_id, failed_id) VALUES (?, ?)",
                        (entry_id, repair_of),
                    )
                cutoff = entry_id - self.max_events
                connection.execute("DELETE FROM query_log WHERE id <= ?", (cutoff,))
                connection.execute("DELETE FROM query_feedback WHERE run_id <= ?", (cutoff,))
                connection.execute("DELETE FROM query_repairs WHERE failed_id <= ?", (cutoff,))
            return entry_id
        except (sqlite3.Error, OSError):
            self._mark_unavailable()
            return None

    def _read(self, sql: str, parameters: tuple = ()) -> list[sqlite3.Row]:
        if not self.enabled or not self.available:
            return []
        try:
            with self._connection() as connection:
                return connection.execute(sql, parameters).fetchall()
        except (sqlite3.Error, OSError):
            self._mark_unavailable()
            return []

    def recent(self, limit: int = 50) -> list[LoggedEntry]:
        rows = self._read("SELECT * FROM query_log ORDER BY id DESC LIMIT ?", (limit,))
        return [_logged_entry(row) for row in rows]

    def get(self, entry_id: int) -> LoggedEntry | None:
        rows = self._read("SELECT * FROM query_log WHERE id = ?", (entry_id,))
        return _logged_entry(rows[0]) if rows else None

    def count(self) -> int:
        rows = self._read("SELECT COUNT(*) FROM query_log")
        return rows[0][0] if rows else 0

    def to_frame(self) -> pd.DataFrame:
        rows = self._read("SELECT * FROM query_log ORDER BY id")
        # Preserve nullable integers as integers when exporting to CSV.
        return pd.DataFrame(rows, columns=_COLUMNS, dtype=object)

    def to_csv_bytes(self) -> bytes:
        return self.to_frame().to_csv(index=False).encode("utf-8")

    def clear(self) -> int:
        if not self.enabled or not self.available:
            return 0
        try:
            with self._connection() as connection:
                connection.execute("DELETE FROM query_feedback")
                connection.execute("DELETE FROM query_repairs")
                deleted = connection.execute("DELETE FROM query_log").rowcount
            return deleted
        except (sqlite3.Error, OSError):
            self._mark_unavailable()
            return 0

    def record_feedback(self, run_id: int, rating: str, session_id: str) -> int | None:
        if rating not in ("up", "down"):
            raise ValueError("Feedback rating must be 'up' or 'down'.")
        if not self.enabled or not self.available:
            return None
        created_at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        try:
            with self._connection() as connection:
                cursor = connection.execute(
                    "INSERT INTO query_feedback (created_at, run_id, rating, session_id) VALUES (?, ?, ?, ?)",
                    (created_at, run_id, rating, session_id),
                )
                return cursor.lastrowid
        except (sqlite3.Error, OSError):
            self._mark_unavailable()
            return None

    def feedback_for(self, run_ids: list[int]) -> dict[int, str]:
        if not self.enabled or not self.available or not run_ids:
            return {}
        feedback = {}
        try:
            with self._connection() as connection:
                # Keep batches below SQLite's parameter limit for larger panels.
                unique_ids = list(dict.fromkeys(run_ids))
                for start in range(0, len(unique_ids), 900):
                    batch = unique_ids[start:start + 900]
                    placeholders = ",".join("?" for _ in batch)
                    rows = connection.execute(
                        f"SELECT run_id, rating FROM query_feedback "
                        f"WHERE run_id IN ({placeholders}) ORDER BY id DESC",
                        batch,
                    ).fetchall()
                    for row in rows:
                        feedback.setdefault(row["run_id"], row["rating"])
            return feedback
        except (sqlite3.Error, OSError):
            self._mark_unavailable()
            return {}

    def repair_links(self, entry_ids: list[int]) -> list[tuple[int, int]]:
        if not self.enabled or not self.available or not entry_ids:
            return []
        links = []
        seen = set()
        try:
            with self._connection() as connection:
                unique_ids = list(dict.fromkeys(entry_ids))
                for start in range(0, len(unique_ids), 450):
                    batch = unique_ids[start:start + 450]
                    placeholders = ",".join("?" for _ in batch)
                    rows = connection.execute(
                        f"SELECT failed_id, repair_id FROM query_repairs "
                        f"WHERE failed_id IN ({placeholders}) OR repair_id IN ({placeholders}) "
                        "ORDER BY repair_id",
                        (*batch, *batch),
                    ).fetchall()
                    for row in rows:
                        link = (row["failed_id"], row["repair_id"])
                        if link not in seen:
                            seen.add(link)
                            links.append(link)
            return links
        except (sqlite3.Error, OSError):
            self._mark_unavailable()
            return []
