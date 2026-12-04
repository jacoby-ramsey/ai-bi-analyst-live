import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bi_analyst.generation import (
    GenerationError,
    LLMSettings,
    POSTGRES_PROMPT,
    SYSTEM_PROMPT,
    build_system_prompt,
    generate_with_llm,
)
from bi_analyst.sources import ColumnInfo, Relationship, SchemaSnapshot, TableInfo


@pytest.fixture
def postgres_snapshot():
    return SchemaSnapshot(
        dialect="postgresql",
        server_version="16.15",
        default_schema="sales",
        tables=(
            TableInfo(
                schema="sales",
                name="order_items",
                columns=(
                    ColumnInfo("order_item_id", "integer", "INTEGER", nullable=False, primary_key=True),
                    ColumnInfo("product_id", "integer", "INTEGER", nullable=False),
                    ColumnInfo("revenue", "numeric(12,2)", "REAL", nullable=False, comment="Line revenue before tax"),
                ),
                comment="Line items: what each order contained",
                approx_rows=24,
            ),
            TableInfo(
                schema="sales",
                name="products",
                columns=(
                    ColumnInfo("product_id", "integer", "INTEGER", nullable=False, primary_key=True),
                    ColumnInfo("unit_cost", "numeric(10,2)", "REAL", nullable=False, comment="Cost per unit"),
                ),
                approx_rows=4,
            ),
        ),
        relationships=(Relationship("order_items", ("product_id",), "products", ("product_id",)),),
        fingerprint="fingerprint",
    )


def test_postgres_schema_payload_contains_only_schema(postgres_snapshot):
    payload = postgres_snapshot.for_llm()
    assert payload == {
        "dialect": "postgresql",
        "server_version": "16.15",
        "schema": "sales",
        "tables": [
            {
                "name": "order_items",
                "kind": "table",
                "comment": "Line items: what each order contained",
                "columns": [
                    {"name": "order_item_id", "type": "integer", "primary_key": True,
                     "nullable": False, "comment": None},
                    {"name": "product_id", "type": "integer", "primary_key": False,
                     "nullable": False, "comment": None},
                    {"name": "revenue", "type": "numeric(12,2)", "primary_key": False,
                     "nullable": False, "comment": "Line revenue before tax"},
                ],
            },
            {
                "name": "products",
                "kind": "table",
                "comment": None,
                "columns": [
                    {"name": "product_id", "type": "integer", "primary_key": True,
                     "nullable": False, "comment": None},
                    {"name": "unit_cost", "type": "numeric(10,2)", "primary_key": False,
                     "nullable": False, "comment": "Cost per unit"},
                ],
            },
        ],
        "relationships": [{"from": "order_items(product_id)", "to": "products(product_id)"}],
    }
    encoded = json.dumps(payload)
    for private_value in ("localhost", "bi_readonly", "bi_demo", "postgresql://", "password", "approx_rows"):
        assert private_value not in encoded


def test_postgres_prompt_and_mysql_rejection():
    assert build_system_prompt("postgresql") == POSTGRES_PROMPT
    assert "to_char(date_trunc('month'" in POSTGRES_PROMPT
    assert "monthly_trend" not in POSTGRES_PROMPT
    assert build_system_prompt("sqlite") == SYSTEM_PROMPT
    with pytest.raises(NotImplementedError):
        build_system_prompt("mysql")


def test_postgres_generation_sends_prompt_and_schema_only(postgres_snapshot):
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output_text='{"sql":"SELECT 1"}')
    context = MagicMock()
    context.__enter__.return_value = client
    with patch("bi_analyst.generation.OpenAI", return_value=context):
        result = generate_with_llm("What was our profit by category?", postgres_snapshot, LLMSettings(api_key="test-only"))

    assert result.sql == "SELECT 1"
    request = client.responses.create.call_args.kwargs
    assert request["instructions"] == POSTGRES_PROMPT
    assert json.loads(request["input"]) == {
        "schema": postgres_snapshot.for_llm(),
        "question": "What was our profit by category?",
    }
    assert "24" not in request["input"]
    assert "bi_readonly" not in request["input"]


def test_postgres_generation_rejects_csv_monthly_trend_plan(postgres_snapshot):
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output_text=json.dumps({
        "monthly_trend": {"date_column": "order_date", "metric": "revenue", "filters": []},
    }))
    context = MagicMock()
    context.__enter__.return_value = client
    with patch("bi_analyst.generation.OpenAI", return_value=context):
        with pytest.raises(GenerationError) as error:
            generate_with_llm("How did revenue change by month?", postgres_snapshot, LLMSettings(api_key="test-only"))
    assert str(error.value) == "Monthly trend plans are only available for uploaded CSV data. Generate the SQL again."
