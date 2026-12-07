import sqlite3
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest

from bi_analyst.generation import LLMSettings, POSTGRES_PROMPT, REPAIR_INSTRUCTIONS
from bi_analyst.planning import plan_question
from bi_analyst.sources import SchemaSnapshot, TableInfo
from bi_analyst.sources.csv_source import CsvSqliteSource
from bi_analyst.sources.postgres_source import PostgresSource, check_plan, check_statement_text
from bi_analyst.storage import DatasetStore, QueryError


def _mock_ai(monkeypatch, *replies):
    client = MagicMock()
    client.responses.create.side_effect = [SimpleNamespace(output_text=reply) for reply in replies]
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr("bi_analyst.generation.OpenAI", MagicMock(return_value=context))
    return client


def _csv_source(store):
    source = CsvSqliteSource(store.path)
    snapshot = source.snapshot()
    assert snapshot is not None
    return source, snapshot


def test_query_error_preserves_message_and_defaults_to_repairable():
    error = QueryError("Readable message")

    assert str(error) == "Readable message"
    assert error.repairable
    assert error.detail is None


@pytest.mark.parametrize("sql", [
    "DELETE FROM dataset",
    "WITH x AS (SELECT 1) INSERT INTO dataset (region) SELECT 'X'",
    "SELECT 1; SELECT 2",
])
def test_sqlite_write_and_multiple_statement_errors_are_not_repairable(store, retail, sql):
    with pytest.raises(QueryError) as raised:
        store.validate_query(sql, retail.dataset_id)
    assert not raised.value.repairable


def test_sqlite_non_sql_stale_missing_dataset_and_timeout_errors_are_not_repairable(store, retail, tmp_path):
    with pytest.raises(QueryError) as raised:
        store.validate_query("DROP TABLE dataset", retail.dataset_id)
    assert not raised.value.repairable

    with pytest.raises(QueryError) as raised:
        store.validate_query("SELECT 1", "stale-dataset-id")
    assert not raised.value.repairable

    with pytest.raises(QueryError) as raised:
        DatasetStore(tmp_path / "missing.sqlite3").validate_query("SELECT 1", "missing")
    assert not raised.value.repairable

    sql = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n"
    with pytest.raises(QueryError) as raised:
        store.run_query(sql, retail.dataset_id, timeout_seconds=0.01)
    assert not raised.value.repairable


@pytest.mark.parametrize("sql", [
    "SELECT missing_column FROM dataset",
    "SELECT printf('%d', 1) FROM dataset",
    "SELECT * FROM sqlite_master",
])
def test_sqlite_unknown_columns_functions_and_other_tables_are_repairable(store, retail, sql):
    with pytest.raises(QueryError) as raised:
        store.validate_query(sql, retail.dataset_id)
    assert raised.value.repairable


@pytest.mark.parametrize(("statement", "message"), [
    ("SELECT 1; SELECT 2", "one statement"),
    ("DELETE FROM sales.orders", "Only SELECT"),
])
def test_postgres_statement_policy_errors_are_not_repairable(statement, message):
    with pytest.raises(QueryError, match=message) as raised:
        check_statement_text(statement)
    assert not raised.value.repairable


@pytest.mark.parametrize("plan", [
    "not valid JSON",
    {"Plan": {"Node Type": "ModifyTable"}},
])
def test_postgres_unreadable_plans_and_writes_are_not_repairable(plan):
    with pytest.raises(QueryError) as raised:
        check_plan(plan, "sales")
    assert not raised.value.repairable


def test_postgres_outside_schema_plan_is_repairable():
    with pytest.raises(QueryError) as raised:
        check_plan({"Plan": {"Node Type": "Seq Scan", "Schema": "internal", "Relation Name": "private"}}, "sales")
    assert raised.value.repairable


def test_postgres_stale_fingerprint_connection_and_timeout_flags():
    source = object.__new__(PostgresSource)
    source._snapshot = SimpleNamespace(fingerprint="current")
    with pytest.raises(QueryError) as raised:
        source._check_fingerprint("old")
    assert not raised.value.repairable

    source.label = "Postgres (sales)"
    source.schema = "sales"
    error = source._query_error(psycopg.OperationalError("connection failed"), 5)
    assert not error.repairable

    for error_type in (psycopg.errors.QueryCanceled, psycopg.errors.ReadOnlySqlTransaction):
        error = source._query_error(error_type(), 5)
        assert not error.repairable


@pytest.mark.skipif(sys.version_info < (3, 12), reason="SQLite DQS controls require Python 3.12+")
def test_sqlite_double_quoted_identifiers_must_be_columns(store, retail):
    with pytest.raises(QueryError, match="no such column"):
        store.validate_query('SELECT SUM("sales") FROM dataset', retail.dataset_id)
    store.validate_query(
        'SELECT SUM("revenue") FROM dataset WHERE "region" = \'West\'',
        retail.dataset_id,
    )


def test_planner_returns_one_attempt_when_first_sql_passes(monkeypatch, store, retail):
    source, snapshot = _csv_source(store)
    client = _mock_ai(monkeypatch, json.dumps({"sql": 'SELECT SUM("revenue") FROM dataset'}))

    plan = plan_question("What is total revenue?", source, snapshot, settings=LLMSettings(api_key="test"))

    assert len(plan.attempts) == 1
    assert not plan.repaired
    assert plan.final.tables == ("dataset",)
    assert client.responses.create.call_count == 1


def test_planner_fixes_sql_with_only_schema_question_sql_and_error(monkeypatch, store, retail):
    source, snapshot = _csv_source(store)
    failed_sql = "SELECT printf('%d', SUM(\"revenue\")) FROM dataset"
    fixed_sql = 'SELECT SUM("revenue") FROM dataset'
    client = _mock_ai(
        monkeypatch,
        json.dumps({"sql": failed_sql}),
        json.dumps({"sql": fixed_sql}),
    )

    plan = plan_question("What is total revenue?", source, snapshot, settings=LLMSettings(api_key="test"))

    assert len(plan.attempts) == 2
    assert plan.repaired and plan.first.failed and not plan.final.failed
    assert plan.final.tables == ("dataset",)
    assert client.responses.create.call_count == 2
    first_request = client.responses.create.call_args_list[0].kwargs
    repair_request = client.responses.create.call_args_list[1].kwargs
    payload = json.loads(repair_request["input"])
    assert repair_request["instructions"].endswith(REPAIR_INSTRUCTIONS)
    assert set(payload) == {"schema", "question", "failed_sql", "error"}
    assert payload["failed_sql"] == failed_sql
    assert payload["error"] == plan.first.error
    assert "Notebook set" not in first_request["input"]
    assert "Notebook set" not in repair_request["input"]


def test_planner_stops_after_one_failed_fix(monkeypatch, store, retail):
    source, snapshot = _csv_source(store)
    client = _mock_ai(
        monkeypatch,
        json.dumps({"sql": "SELECT printf('%d', 1) FROM dataset"}),
        json.dumps({"sql": "SELECT printf('%d', 2) FROM dataset"}),
    )

    plan = plan_question("What is total revenue?", source, snapshot, settings=LLMSettings(api_key="test"))

    assert len(plan.attempts) == 2
    assert plan.repaired and plan.final.failed
    assert plan.final.generation.sql == "SELECT printf('%d', 2) FROM dataset"
    assert client.responses.create.call_count == 2


def test_planner_accepts_clarification_from_fix(monkeypatch, store, retail):
    source, snapshot = _csv_source(store)
    _mock_ai(
        monkeypatch,
        json.dumps({"sql": "SELECT printf('%d', 1) FROM dataset"}),
        json.dumps({"clarification": "Would revenue by region help instead?"}),
    )

    plan = plan_question("What is total revenue?", source, snapshot, settings=LLMSettings(api_key="test"))

    assert len(plan.attempts) == 2
    assert plan.final.generation.clarification == "Would revenue by region help instead?"
    assert not plan.final.failed


@pytest.mark.parametrize(("reply", "allow_repair", "stale"), [
    (json.dumps({"sql": "DELETE FROM dataset"}), True, False),
    (json.dumps({"sql": "WITH x AS (SELECT 1) INSERT INTO dataset (region) SELECT 'X'"}), True, False),
    (json.dumps({"sql": "SELECT 1; SELECT 2"}), True, False),
    (json.dumps({"sql": "SELECT 1 FROM dataset"}), True, True),
    ("not JSON", True, False),
    (json.dumps({"sql": "SELECT printf('%d', 1) FROM dataset"}), False, False),
])
def test_planner_does_not_fix_nonrepairable_or_generation_failures(monkeypatch, store, retail, reply, allow_repair, stale):
    source, snapshot = _csv_source(store)
    client = _mock_ai(monkeypatch, reply, json.dumps({"sql": "SELECT 1"}))
    if stale:
        source.validate = lambda *_: (_ for _ in ()).throw(
            QueryError("The data source changed. Generate a new SQL preview before running it.", repairable=False),
        )

    plan = plan_question(
        "What is total revenue?", source, snapshot, settings=LLMSettings(api_key="test"),
        allow_repair=allow_repair,
    )

    assert len(plan.attempts) == 1
    assert not plan.repaired
    assert client.responses.create.call_count == 1
    if reply == "not JSON":
        assert plan.final.stage == "generation"
    else:
        assert plan.final.stage == "validation"


def test_demo_planner_never_constructs_ai_client(monkeypatch, store, retail):
    source, snapshot = _csv_source(store)
    source.validate = lambda *_: (_ for _ in ()).throw(QueryError("Fixable check failure"))
    constructor = MagicMock(side_effect=AssertionError("Demo must not create an AI client"))
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)

    plan = plan_question("What is total revenue?", source, snapshot, settings=None, dataset=retail)

    assert len(plan.attempts) == 1
    assert plan.final.failed
    constructor.assert_not_called()


def test_planner_reports_timeout_when_fix_call_fails(monkeypatch, store, retail):
    source, snapshot = _csv_source(store)
    client = MagicMock()
    client.responses.create.side_effect = [
        SimpleNamespace(output_text=json.dumps({"sql": "SELECT printf('%d', 1) FROM dataset"})),
        __import__("openai").APITimeoutError(request=SimpleNamespace()),
    ]
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr("bi_analyst.generation.OpenAI", MagicMock(return_value=context))

    plan = plan_question("What is total revenue?", source, snapshot, settings=LLMSettings(api_key="test"))

    assert plan.final.stage == "generation"
    assert plan.final.error == "The AI service took too long. Try again or switch to Demo mode."
    assert client.responses.create.call_count == 2


def test_planner_sends_postgres_detail_only_in_repair_request(monkeypatch):
    snapshot = SchemaSnapshot(
        dialect="postgresql", server_version="16", default_schema="sales",
        tables=(TableInfo(schema="sales", name="orders", columns=()),), fingerprint="fingerprint",
    )
    error = QueryError(
        "The database could not find a referenced table or column. Refresh the schema or generate the SQL again.",
        detail='column oi.revenu does not exist Hint: Perhaps you meant to reference the column "oi.revenue".',
    )

    class FakeSource:
        def __init__(self):
            self.calls = 0

        def validate(self, *_):
            self.calls += 1
            if self.calls == 1:
                raise error
            return ("sales.orders",)

    source = FakeSource()
    client = _mock_ai(monkeypatch, json.dumps({"sql": "SELECT revenu FROM sales.orders"}),
                      json.dumps({"sql": "SELECT revenue FROM sales.orders"}))

    plan = plan_question("What is revenue?", source, snapshot, settings=LLMSettings(api_key="test"))

    request = client.responses.create.call_args_list[1].kwargs
    assert request["instructions"].startswith(POSTGRES_PROMPT)
    assert json.loads(request["input"])["error"] == str(error) + " Details: " + error.detail
