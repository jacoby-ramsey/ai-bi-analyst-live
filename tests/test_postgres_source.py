from datetime import date, datetime, timezone
from decimal import Decimal
import uuid
from unittest.mock import patch

import pandas as pd
import pytest

from bi_analyst.presentation import choose_chart
from bi_analyst.sources import Relationship, SchemaSnapshot, SourceError, TableInfo
from bi_analyst.sources.postgres_source import (
    PostgresSource,
    check_plan,
    check_statement_text,
    kind_for_postgres_type,
    map_query_error,
    normalize_frame,
)
from bi_analyst.storage import QueryError


def test_environment_configuration_and_password_safe_target(monkeypatch):
    for name in ("BI_POSTGRES_URL", "BI_POSTGRES_SCHEMA", "BI_POSTGRES_LABEL", "BI_POSTGRES_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    assert PostgresSource.from_environment() is None
    monkeypatch.setenv("BI_POSTGRES_URL", " ")
    assert PostgresSource.from_environment() is None

    monkeypatch.setenv("BI_POSTGRES_URL", "postgresql://bi_readonly:secret-value@localhost:5433/bi_demo")
    source = PostgresSource.from_environment()
    assert source is not None
    assert source.display_target == "bi_readonly@localhost:5433/bi_demo"
    assert "secret-value" not in source.display_target
    assert source.label == "Postgres (public)"
    assert source.snapshot() is None

    with patch("bi_analyst.sources.postgres_source.psycopg.connect", side_effect=AssertionError("connected")) as connect:
        PostgresSource("postgresql://user:password@localhost/db", "sales")
    connect.assert_not_called()


@pytest.mark.parametrize(("name", "value", "expected"), [
    ("BI_POSTGRES_URL", "mysql://user@localhost/db", "BI_POSTGRES_URL"),
    ("BI_POSTGRES_SCHEMA", "bad-schema", "BI_POSTGRES_SCHEMA"),
    ("BI_POSTGRES_TIMEOUT", "not-a-number", "BI_POSTGRES_TIMEOUT"),
])
def test_invalid_environment_configuration_names_variable(monkeypatch, name, value, expected):
    monkeypatch.setenv("BI_POSTGRES_URL", "postgresql://user@localhost/db")
    monkeypatch.setenv("BI_POSTGRES_SCHEMA", "sales")
    monkeypatch.setenv("BI_POSTGRES_TIMEOUT", "5")
    monkeypatch.setenv(name, value)
    with pytest.raises(SourceError, match=expected):
        PostgresSource.from_environment()


@pytest.mark.parametrize("statement", ["SELECT 1", "with x as (select 1) select * from x", "SELECT 1;"])
def test_statement_text_accepts_one_select(statement):
    assert check_statement_text(statement).upper().startswith(("SELECT", "WITH"))


@pytest.mark.parametrize(("statement", "message"), [
    ("", "empty or too long"),
    ("x" * 20_001, "empty or too long"),
    ("SELECT 1; SELECT 2", "one statement"),
    ("SELECT ';'", "one statement"),
    ("DELETE FROM sales.orders", "Only SELECT"),
    ("EXPLAIN SELECT 1", "Only SELECT"),
])
def test_statement_text_rejects_unsafe_text(statement, message):
    with pytest.raises(QueryError, match=message):
        check_statement_text(statement)


def test_plan_check_walks_nested_nodes_and_guards_relations_and_writes():
    check_plan([{"Plan": {
        "Node Type": "Hash Join",
        "Plans": [
            {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "orders"},
            {"Node Type": "Hash", "Plans": [{"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "products"}]},
        ],
    }}], "sales")
    check_plan([{"Plan": {"Node Type": "Result"}}], "sales")

    with pytest.raises(QueryError, match="internal.employee_salaries"):
        check_plan([{"Plan": {"Node Type": "Subquery Scan", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "internal", "Relation Name": "employee_salaries"},
        ]}}], "sales")
    with pytest.raises(QueryError, match="pg_catalog.pg_authid"):
        check_plan({"Plan": {"Node Type": "Seq Scan", "Schema": "pg_catalog", "Relation Name": "pg_authid"}}, "sales")
    with pytest.raises(QueryError, match="change or lock"):
        check_plan({"Plan": {"Node Type": "ModifyTable", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "orders"},
        ]}}, "sales")


def test_plan_check_returns_sorted_unique_qualified_table_names():
    plan = {"Plan": {"Node Type": "Hash Join", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "products"},
        {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "order_items"},
        {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "categories"},
        {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "order_items"},
    ]}}
    assert check_plan(plan, "sales") == (
        "sales.categories", "sales.order_items", "sales.products",
    )
    assert check_plan({"Plan": {"Node Type": "Result"}}, "sales") == ()
    with pytest.raises(QueryError, match="change or lock"):
        check_plan({"Plan": {"Node Type": "LockRows", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "sales", "Relation Name": "orders"},
        ]}}, "sales")


def test_result_normalization_covers_postgres_values_and_charts():
    identifier = uuid.UUID("12345678-1234-5678-1234-567812345678")
    frame = normalize_frame(
        ["amount", "whole", "date", "midnight", "timestamp", "flag", "uuid", "json", "array", "bytes", "view", "missing"],
        [
            (Decimal("1.25"), Decimal("5.00"), date(2026, 1, 2), datetime(2026, 1, 2),
             datetime(2026, 1, 2, 12, 30), True, identifier, {"a": 1}, [1, 2], b"abc", memoryview(b"xy"), None),
            (Decimal("2.00"), Decimal("3"), date(2026, 1, 3), datetime(2026, 1, 3),
             datetime(2026, 1, 3, 9, 0, tzinfo=timezone.utc), False, identifier, {"b": 2}, [3], b"x", memoryview(b"z"), None),
        ],
    )
    assert pd.api.types.is_numeric_dtype(frame["amount"])
    assert frame["amount"].tolist() == [1.25, 2.0]
    assert pd.api.types.is_integer_dtype(frame["whole"])
    assert frame["whole"].tolist() == [5, 3]
    assert frame["date"].tolist() == ["2026-01-02", "2026-01-03"]
    assert frame["midnight"].tolist() == ["2026-01-02", "2026-01-03"]
    assert frame["timestamp"].tolist() == ["2026-01-02 12:30:00", "2026-01-03 09:00:00+00:00"]
    assert frame["flag"].tolist() == ["true", "false"]
    assert frame["uuid"].tolist() == [str(identifier), str(identifier)]
    assert frame["json"].tolist() == ["{'a': 1}", "{'b': 2}"]
    assert frame["array"].tolist() == ["[1, 2]", "[3]"]
    assert frame["bytes"].tolist() == ["<binary 3 bytes>", "<binary 1 bytes>"]
    assert frame["view"].tolist() == ["<binary 2 bytes>", "<binary 1 bytes>"]
    assert frame["missing"].isna().all()

    monthly = normalize_frame(["month", "sum_revenue"], [
        ("2026-01", Decimal("10.00")), ("2026-02", Decimal("11.50")),
    ])
    assert choose_chart(monthly).kind == "line"
    category = normalize_frame(["category", "total_revenue"], [
        ("Accessories", Decimal("10.00")), ("Electronics", Decimal("11.00")),
    ])
    assert choose_chart(category).kind == "bar"


@pytest.mark.parametrize(("sqlstate", "primary", "timeout", "schema", "expected"), [
    ("57014", "canceling statement", 5, "sales", "The query exceeded the 5-second runtime limit. Try a narrower question."),
    ("42501", "permission denied", 5, "sales", "This query is not allowed. Read only the tables in the sales schema."),
    ("25006", "read only", 5, "sales", "This query is not allowed. Read only the tables in the sales schema."),
    ("42P01", "missing", 5, "sales", "The database could not find a referenced table or column. Refresh the schema or generate the SQL again."),
    ("42703", "missing", 5, "sales", "The database could not find a referenced table or column. Refresh the schema or generate the SQL again."),
    ("42601", "bad syntax", 5, "sales", "PostgreSQL could not understand this query: bad syntax"),
    ("99999", "other error", 5, "sales", "PostgreSQL could not run this query: other error"),
    ("42601", "x" * 400, 0.5, "sales", "PostgreSQL could not understand this query: " + "x" * 300),
])
def test_query_error_mapping(sqlstate, primary, timeout, schema, expected):
    message = map_query_error(sqlstate, primary, timeout, schema)
    assert message == expected
    assert "SELECT" not in message


@pytest.mark.parametrize(("db_type", "expected"), [
    ("smallint", "INTEGER"), ("integer", "INTEGER"), ("bigint", "INTEGER"),
    ("numeric(12,2)", "REAL"), ("real", "REAL"), ("double precision", "REAL"),
    ("date", "DATE"), ("timestamp with time zone", "DATETIME"),
    ("boolean", "BOOLEAN"), ("text", "TEXT"), ("character varying(40)", "TEXT"),
    ("uuid", "TEXT"), ("jsonb", "OTHER"),
])
def test_postgres_types_map_to_source_kinds(db_type, expected):
    assert kind_for_postgres_type(db_type) == expected


def test_snapshot_relationships_default_preserves_existing_callers():
    snapshot = SchemaSnapshot("sqlite", "3", "main", (TableInfo("main", "dataset", ()),))
    assert snapshot.relationships == ()
    assert Relationship("orders", ("region_id",), "regions", ("region_id",)).from_table == "orders"
