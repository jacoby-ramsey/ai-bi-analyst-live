import os
import re
import sqlite3
from dataclasses import asdict, replace
from io import BytesIO
from pathlib import Path

import pandas as pd
import pytest

from bi_analyst.query_log import LogEntry, QueryLog
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.storage import QueryError


SCHEMA_COLUMNS = [
    "id", "created_at", "origin", "event", "session_id", "source_key",
    "fingerprint", "dataset_name", "question", "mode", "model", "outcome",
    "stage", "sql", "clarification", "monthly_trend", "error", "row_count",
    "truncated", "duration_ms", "generation_id",
]


def log_entry(**changes):
    entry = LogEntry(
        event="generate",
        session_id="session-1",
        source_key="csv",
        question="How did revenue change by month?",
        mode="demo",
        outcome="sql",
        duration_ms=3.125,
    )
    return replace(entry, **changes)


def test_round_trip_preserves_fields_and_links(tmp_path):
    path = tmp_path / "nested" / "log.sqlite3"
    log = QueryLog(path)
    assert not path.parent.exists()
    generation = log_entry(
        fingerprint="dataset-1",
        dataset_name="retail_sales.csv",
        mode="connected",
        model="example-model",
        sql="SELECT SUM(revenue) FROM dataset",
        monthly_trend=True,
        origin="eval",
    )
    generation_id = log.record(generation)
    run = replace(
        generation, event="run", outcome="ok", monthly_trend=False,
        generation_id=generation_id, row_count=1, truncated=False, duration_ms=1.25,
    )
    run_id = log.record(run)

    logged_run, logged_generation = log.recent()
    assert logged_run.id == run_id == generation_id + 1
    assert logged_generation.id == generation_id
    for logged, expected in ((logged_run, run), (logged_generation, generation)):
        values = asdict(logged)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", values.pop("created_at"))
        values.pop("id")
        assert values == asdict(expected)
        assert logged.monthly_trend is expected.monthly_trend
        assert logged.truncated is expected.truncated
        assert log.get(logged.id) == logged
    assert log.get(run_id + 1) is None


def test_schema_columns_and_version(tmp_path):
    path = tmp_path / "log.sqlite3"
    assert QueryLog(path).count() == 0
    with sqlite3.connect(path) as connection:
        assert [column[1] for column in connection.execute("PRAGMA table_info(query_log)")] == SCHEMA_COLUMNS
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)


@pytest.mark.parametrize("changes", [
    {"event": "run", "outcome": "sql"},
    {"event": "generate", "outcome": "ok"},
    {"outcome": "error"},
    {"stage": "generation"},
    {"mode": "other"},
    {"outcome": "error", "stage": "execution"},
    {"event": "run", "outcome": "error", "stage": "validation"},
    {"origin": "other"},
])
def test_invalid_entry_raises_value_error(tmp_path, changes):
    log = QueryLog(tmp_path / "log.sqlite3")
    with pytest.raises(ValueError):
        log.record(log_entry(**changes))
    assert log.available
    assert log.count() == 0


def test_long_text_is_truncated_with_an_ellipsis(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    failure_id = log.record(log_entry(
        outcome="error", stage="validation", question="q" * 2_001,
        sql="s" * 30_000, error="e" * 501,
    ))
    clarification_id = log.record(log_entry(outcome="clarification", clarification="c" * 2_001))

    failure = log.get(failure_id)
    assert failure.question == "q" * 1_999 + "…"
    assert failure.sql == "s" * 19_999 + "…"
    assert failure.error == "e" * 499 + "…"
    assert log.get(clarification_id).clarification == "c" * 1_999 + "…"


def test_retention_prunes_oldest_entries(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3", max_events=5)
    assert [log.record(log_entry()) for _ in range(8)] == list(range(1, 9))
    assert [entry.id for entry in log.recent()] == [8, 7, 6, 5, 4]
    assert [entry.id for entry in log.recent(2)] == [8, 7]
    assert log.count() == 5
    assert log.get(3) is None


def test_clear_returns_deleted_count(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    log.record(log_entry())
    log.record(log_entry())
    assert log.clear() == 2
    assert log.count() == 0
    assert log.recent() == []
    assert log.clear() == 0


def test_csv_export_has_schema_order_and_oldest_entries_first(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    first_id = log.record(log_entry(question='First, “quoted” question', sql='SELECT "a,b"'))
    second_id = log.record(log_entry(question="Second\nquestion", outcome="clarification", clarification="Which metric?"))

    frame = log.to_frame()
    exported = pd.read_csv(BytesIO(log.to_csv_bytes()))
    assert frame.columns.tolist() == exported.columns.tolist() == SCHEMA_COLUMNS
    assert frame["id"].tolist() == [first_id, second_id]
    assert exported["id"].tolist() == [first_id, second_id]
    assert exported["question"].tolist() == ['First, “quoted” question', "Second\nquestion"]
    assert exported.loc[0, "sql"] == 'SELECT "a,b"'
    assert exported.loc[1, "clarification"] == "Which metric?"
    for column in SCHEMA_COLUMNS:
        pd.testing.assert_series_equal(
            frame[column].dropna(), exported[column].dropna(), check_dtype=False,
        )


def test_disabled_operations_do_not_create_the_file(tmp_path):
    path = tmp_path / "missing" / "log.sqlite3"
    log = QueryLog(path, enabled=False)
    assert not log.enabled
    assert log.record(log_entry()) is None
    assert log.recent() == []
    assert log.get(1) is None
    assert log.count() == 0
    frame = log.to_frame()
    assert frame.empty
    assert frame.columns.tolist() == SCHEMA_COLUMNS
    assert log.to_csv_bytes().decode("utf-8").splitlines() == [",".join(SCHEMA_COLUMNS)]
    assert log.clear() == 0
    assert not path.parent.exists()


def test_environment_overrides_path_and_can_disable_logging(monkeypatch, tmp_path):
    monkeypatch.delenv("BI_QUERY_LOG", raising=False)
    monkeypatch.delenv("BI_QUERY_LOG_PATH", raising=False)
    database_path = tmp_path / "dataset" / "analyst.sqlite3"
    default_path = database_path.with_name("query_log.sqlite3")
    default = QueryLog.from_environment(database_path)
    assert default.enabled
    default.record(log_entry())
    assert default_path.is_file()

    home_relative_database_path = Path("~") / os.path.relpath(database_path, Path.home())
    assert QueryLog.from_environment(home_relative_database_path).count() == 1

    override_path = tmp_path / "override.sqlite3"
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(override_path))
    for value in ("off", "0", "false", "no", "FaLsE"):
        monkeypatch.setenv("BI_QUERY_LOG", value)
        log = QueryLog.from_environment(database_path)
        assert not log.enabled
        assert log.record(log_entry()) is None
        assert not override_path.exists()

    monkeypatch.delenv("BI_QUERY_LOG")
    QueryLog.from_environment(database_path).record(log_entry())
    assert override_path.is_file()
    assert default.count() == 1


def test_storage_failure_is_safe_and_instance_does_not_retry(tmp_path):
    path = tmp_path / "log.sqlite3"
    path.mkdir()
    log = QueryLog(path)
    assert log.record(log_entry()) is None
    assert not log.available
    assert log.last_error == "The query log could not be written. Check BI_QUERY_LOG_PATH."

    path.rmdir()
    assert log.record(log_entry()) is None
    assert log.count() == log.clear() == 0
    assert log.recent() == []
    assert log.get(1) is None
    assert log.to_frame().empty
    assert not path.exists()
    assert QueryLog(path).record(log_entry()) == 1


def test_default_log_is_isolated_from_the_dataset_database(monkeypatch, tmp_path):
    monkeypatch.delenv("BI_QUERY_LOG", raising=False)
    monkeypatch.delenv("BI_QUERY_LOG_PATH", raising=False)
    path = tmp_path / "analyst.sqlite3"
    source = CsvSqliteSource(path)
    dataset = source.import_csv(b"category,revenue\nBooks,10\n", "sales.csv")
    log = QueryLog.from_environment(path)
    entry_id = log.record(log_entry(fingerprint=dataset.dataset_id))

    with pytest.raises(QueryError):
        source.validate("SELECT * FROM query_log", dataset.dataset_id)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'query_log'").fetchone() is None

    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(path))
    same_file = QueryLog.from_environment(path)
    assert not same_file.available
    assert same_file.record(log_entry()) is None

    source.import_csv(b"category,revenue\nGames,20\n", "replacement.csv")
    assert log.get(entry_id).fingerprint == dataset.dataset_id


def test_feedback_round_trip_latest_rating_and_validation(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    run_id = log.record(log_entry(event="run", outcome="ok"))

    first_id = log.record_feedback(run_id, "up", "session-1")
    assert first_id == 1
    assert log.feedback_for([run_id]) == {run_id: "up"}
    assert log.record_feedback(run_id, "down", "session-2") == 2
    assert log.feedback_for([run_id, run_id + 10]) == {run_id: "down"}
    with pytest.raises(ValueError, match="rating"):
        log.record_feedback(run_id, "maybe", "session-3")
    assert log.available


def test_feedback_clear_pruning_and_legacy_log_migration(tmp_path):
    path = tmp_path / "log.sqlite3"
    log = QueryLog(path, max_events=2)
    first = log.record(log_entry(event="run", outcome="ok"))
    second = log.record(log_entry(event="run", outcome="ok"))
    log.record_feedback(first, "up", "session")
    log.record_feedback(second, "down", "session")
    third = log.record(log_entry(event="run", outcome="ok"))
    assert log.feedback_for([first, second, third]) == {second: "down"}

    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE query_feedback")
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
    migrated = QueryLog(path)
    assert migrated.feedback_for([second]) == {}
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='query_feedback'",
        ).fetchone() == ("query_feedback",)
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)

    migrated.record_feedback(second, "up", "session")
    assert migrated.clear() == 2
    assert migrated.feedback_for([second]) == {}


def test_feedback_disabled_and_storage_failure_are_silent(tmp_path):
    disabled_path = tmp_path / "disabled" / "log.sqlite3"
    disabled = QueryLog(disabled_path, enabled=False)
    assert disabled.record_feedback(1, "up", "session") is None
    assert disabled.feedback_for([1]) == {}
    assert not disabled_path.parent.exists()

    broken_path = tmp_path / "directory.sqlite3"
    broken_path.mkdir()
    broken = QueryLog(broken_path)
    assert broken.record_feedback(1, "up", "session") is None
    assert broken.feedback_for([1]) == {}
    assert not broken.available


def test_repair_links_round_trip_validation_and_clear(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    failed_id = log.record(log_entry(outcome="error", stage="validation", sql="SELECT missing FROM dataset"))
    repair_id = log.record(log_entry(sql="SELECT 1"), repair_of=failed_id)

    assert log.repair_links([failed_id]) == [(failed_id, repair_id)]
    assert log.repair_links([repair_id]) == [(failed_id, repair_id)]
    assert log.repair_links([failed_id, repair_id, failed_id]) == [(failed_id, repair_id)]
    with pytest.raises(ValueError, match="repair"):
        log.record(log_entry(event="run", outcome="ok"), repair_of=failed_id)
    for invalid in (0, -1):
        with pytest.raises(ValueError, match="repair"):
            log.record(log_entry(), repair_of=invalid)
    assert log.count() == 2
    assert log.clear() == 2
    assert log.repair_links([failed_id, repair_id]) == []


def test_repair_links_prune_with_failed_entry_and_migrate_existing_log(tmp_path):
    path = tmp_path / "log.sqlite3"
    log = QueryLog(path, max_events=2)
    failed_id = log.record(log_entry(outcome="error", stage="validation"))
    repair_id = log.record(log_entry(), repair_of=failed_id)
    log.record(log_entry())
    assert log.repair_links([failed_id, repair_id]) == []

    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE query_repairs")
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
    assert log.count() == 2
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='query_repairs'",
        ).fetchone() == ("query_repairs",)
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert [column[1] for column in connection.execute("PRAGMA table_info(query_log)")] == SCHEMA_COLUMNS
    assert log.to_frame().columns.tolist() == SCHEMA_COLUMNS
    assert pd.read_csv(BytesIO(log.to_csv_bytes())).columns.tolist() == SCHEMA_COLUMNS


def test_repair_links_are_disabled_or_fail_silently(tmp_path):
    disabled_path = tmp_path / "disabled" / "log.sqlite3"
    disabled = QueryLog(disabled_path, enabled=False)
    assert disabled.record(log_entry(), repair_of=1) is None
    assert disabled.repair_links([1]) == []
    assert not disabled_path.parent.exists()

    broken_path = tmp_path / "directory.sqlite3"
    broken_path.mkdir()
    broken = QueryLog(broken_path)
    assert broken.repair_links([1]) == []
    assert not broken.available
