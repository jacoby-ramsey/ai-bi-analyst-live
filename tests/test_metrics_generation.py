import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bi_analyst.generation import (
    FOLLOWUP_INSTRUCTIONS,
    METRICS_INSTRUCTIONS,
    POSTGRES_PROMPT,
    REPAIR_INSTRUCTIONS,
    SYSTEM_PROMPT,
    LLMSettings,
    PriorTurn,
    generate_demo,
    parse_generation,
)
from bi_analyst.metrics import load_catalog, missing_message, resolve
from bi_analyst.planning import plan_question
from bi_analyst.sources import SchemaSnapshot, TableInfo
from bi_analyst.sources.csv_source import CsvSqliteSource
from bi_analyst.storage import QueryError


ROOT = Path(__file__).resolve().parents[1]
SETTINGS = LLMSettings(api_key="test-only", model="gpt-4.1")


def _source(store, filename):
    path = ROOT / "sample_data" / filename
    dataset = store.import_csv(path.read_bytes(), filename)
    source = CsvSqliteSource(store.path)
    return source, source.snapshot(), dataset


def _mock_ai(monkeypatch, *replies):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    create.side_effect = [SimpleNamespace(output_text=json.dumps(reply)) for reply in replies]
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return create


def test_catalog_does_not_change_requests_without_a_matched_metric(monkeypatch, store, retail):
    source = CsvSqliteSource(store.path)
    snapshot = source.snapshot()
    create = _mock_ai(monkeypatch, {"sql": 'SELECT SUM("revenue") FROM dataset'})

    plan = plan_question(
        "What is total revenue?", source, snapshot, settings=SETTINGS, metric_catalog=load_catalog(),
    )

    request = create.call_args.kwargs
    assert request["instructions"] == SYSTEM_PROMPT
    assert json.loads(request["input"]) == {
        "schema": snapshot.for_llm(), "question": "What is total revenue?",
    }
    assert plan.metrics_sent == ()


def test_connected_metric_request_contains_only_definition_and_schema(monkeypatch, store):
    source, snapshot, dataset = _source(store, "retail_sales_extended.csv")
    create = _mock_ai(monkeypatch, {
        "sql": 'SELECT "region", ROUND(SUM("profit") * 100.0 / NULLIF(SUM("revenue"), 0), 2) '
               'AS profit_margin_pct FROM dataset GROUP BY "region"',
        "metrics": ["profit_margin"],
    })
    question = "What is the profit margin by region?"

    plan = plan_question(
        question, source, snapshot, settings=SETTINGS, dataset=dataset, metric_catalog=load_catalog(),
    )

    request = create.call_args.kwargs
    payload = json.loads(request["input"])
    assert list(payload) == ["schema", "question", "metrics"]
    assert payload["metrics"] == [{
        "id": "profit_margin", "name": "Profit margin",
        "description": "Profit as a percentage of revenue, from the totals of each group (not an average of row margins).",
        "sql": 'ROUND(SUM("profit") * 100.0 / NULLIF(SUM("revenue"), 0), 2)',
        "alias": "profit_margin_pct", "unit": "percent", "available": True,
    }]
    assert request["instructions"] == SYSTEM_PROMPT + "\n" + METRICS_INSTRUCTIONS
    assert "Desk planner" not in request["input"]
    assert "Boston" not in request["input"]
    assert plan.metrics_sent == ("profit_margin",)
    assert plan.final.generation.metrics == ("profit_margin",)


def test_connected_missing_metric_sends_requirements(monkeypatch, store, retail):
    source = CsvSqliteSource(store.path)
    snapshot = source.snapshot()
    create = _mock_ai(monkeypatch, {"clarification": "Profit needs profit, or revenue and cost."})

    plan_question(
        "What was our profit by category?", source, snapshot, settings=SETTINGS,
        metric_catalog=load_catalog(),
    )

    payload = json.loads(create.call_args.kwargs["input"])
    assert payload["metrics"] == [{
        "id": "profit", "name": "Profit", "available": False,
        "needs": [["profit"], ["revenue", "cost"]],
    }]


def test_context_metric_and_repair_request_order(monkeypatch, store):
    source, snapshot, dataset = _source(store, "retail_sales_extended.csv")
    context = [PriorTurn("What is the profit margin by region?", 'SELECT "region", 1 FROM dataset')]
    create = _mock_ai(
        monkeypatch,
        {"sql": "SELECT printf('%d', 1) FROM dataset"},
        {"sql": 'SELECT SUM("profit") FROM dataset', "metrics": ["profit_margin"]},
    )

    plan = plan_question(
        "Now only for the West region", source, snapshot, settings=SETTINGS, dataset=dataset,
        context=context, metric_catalog=load_catalog(),
    )

    first = create.call_args_list[0].kwargs
    repair = create.call_args_list[1].kwargs
    payload = json.loads(repair["input"])
    assert list(payload) == ["schema", "question", "metrics", "previous", "failed_sql", "error"]
    assert payload["metrics"][0]["id"] == "profit_margin"
    assert payload["previous"] == [{"question": context[0].question, "sql": context[0].sql}]
    assert repair["instructions"].endswith(
        METRICS_INSTRUCTIONS + "\n" + FOLLOWUP_INSTRUCTIONS + "\n" + REPAIR_INSTRUCTIONS,
    )
    assert list(json.loads(first["input"])) == ["schema", "question", "metrics", "previous"]
    assert plan.metrics_sent == ("profit_margin",)


@pytest.mark.parametrize("metrics", [None, "profit", {"id": "profit"}, 42])
def test_parse_generation_ignores_non_list_metric_reports(metrics):
    content = json.dumps({"sql": "SELECT 1", "metrics": metrics})
    assert parse_generation(content, metric_ids={"profit"}).metrics == ()


def test_parse_generation_keeps_only_unique_sent_available_metrics(retail):
    result = parse_generation(
        '{"sql":"SELECT 1", "metrics":["profit_margin", "made_up", "profit_margin", 7]}',
        metric_ids={"profit_margin"},
    )
    assert result.metrics == ("profit_margin",)
    assert parse_generation('{"clarification":"Which field?","metrics":["profit_margin"]}',
                            metric_ids={"profit_margin"}).metrics == ()
    trend = parse_generation(json.dumps({
        "monthly_trend": {"date_column": "date", "metric": "revenue", "filters": []},
        "metrics": ["profit_margin"],
    }), retail, metric_ids={"profit_margin"})
    assert trend.metrics == ()


def test_postgres_catalog_is_ignored_and_request_stays_unchanged(monkeypatch):
    columns = ()
    table = TableInfo(schema="sales", name="orders", columns=columns)
    snapshot = SchemaSnapshot("postgresql", "PostgreSQL", "sales", (table,), fingerprint="fake")
    class FakeSource:
        def validate(self, sql, fingerprint):
            return ("sales.orders",)

    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    create.return_value = SimpleNamespace(output_text='{"sql":"SELECT 1"}')
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)

    plan = plan_question(
        "What was our profit by category?", FakeSource(), snapshot,
        settings=SETTINGS, metric_catalog=load_catalog(),
    )
    request = create.call_args.kwargs
    assert request["instructions"] == POSTGRES_PROMPT
    assert list(json.loads(request["input"])) == ["schema", "question"]
    assert plan.metrics_sent == ()


def test_demo_metric_builds_catalog_sql_and_explanation(store):
    source, snapshot, dataset = _source(store, "retail_sales_extended.csv")
    plan = plan_question(
        "What is the profit margin by region?", source, snapshot,
        settings=None, dataset=dataset, metric_catalog=load_catalog(),
    )
    assert plan.final.generation.sql == (
        'SELECT "region",\n'
        '       ROUND(SUM("profit") * 100.0 / NULLIF(SUM("revenue"), 0), 2) AS "profit_margin_pct"\n'
        'FROM dataset\nGROUP BY "region"\nORDER BY "profit_margin_pct" DESC;'
    )
    assert plan.final.generation.metrics == ("profit_margin",)
    assert plan.final.generation.explanation == (
        "Groups rows by region",
        "Calculates profit margin as total profit ÷ total revenue × 100 for each region",
        "Sorts from highest to lowest",
    )
    result = source.run(plan.final.generation.sql, snapshot.fingerprint)
    assert list(result.frame.itertuples(index=False, name=None)) == [
        ("East", 40.32), ("Central", 40.14), ("West", 39.23),
    ]
    assert plan.metrics_sent == ()


def test_demo_metric_supports_time_grain_and_scalar(store):
    source, snapshot, dataset = _source(store, "retail_sales_extended.csv")
    monthly = plan_question(
        "How did profit margin change by month?", source, snapshot,
        settings=None, dataset=dataset, metric_catalog=load_catalog(),
    ).final.generation
    assert monthly.monthly_trend is None
    assert "strftime('%Y-%m', \"date\")" in monthly.sql
    assert monthly.sql.index("GROUP BY strftime") < monthly.sql.index("ORDER BY month ASC")
    assert monthly.metrics == ("profit_margin",)

    source, snapshot, dataset = _source(store, "inventory.csv")
    scalar = plan_question(
        "What is the total inventory value?", source, snapshot,
        settings=None, dataset=dataset, metric_catalog=load_catalog(),
    ).final.generation
    assert scalar.sql == 'SELECT SUM("stock" * "unit_cost") AS "inventory_value"\nFROM dataset;'
    assert scalar.metrics == ("inventory_value",)
    assert source.run(scalar.sql, snapshot.fingerprint).frame.iloc[0, 0] == 22768


def test_demo_missing_multiple_and_unsupported_metric_questions(store):
    catalog = load_catalog()
    source, snapshot, dataset = _source(store, "retail_sales.csv")
    missing_definition = resolve(next(m for m in catalog.metrics if m.id == "profit_margin"),
                                 (column.name for column in dataset.columns))
    missing = plan_question(
        "What is the profit margin by category?", source, snapshot,
        settings=None, dataset=dataset, metric_catalog=catalog,
    ).final.generation
    assert missing.sql is None
    assert missing.clarification == missing_message(missing_definition)

    source, snapshot, dataset = _source(store, "retail_sales_extended.csv")
    multiple = plan_question(
        "Show profit and margin by region", source, snapshot,
        settings=None, dataset=dataset, metric_catalog=catalog,
    ).final.generation
    assert multiple.clarification == (
        "Demo mode uses one metric at a time. Which one: Profit or Profit margin? Or use Connected AI."
    )
    unsupported = plan_question(
        "What is the median profit margin by region?", source, snapshot,
        settings=None, dataset=dataset, metric_catalog=catalog,
    ).final.generation
    assert unsupported.sql is None
    assert unsupported.clarification.startswith("Demo mode supports totals, averages")


def test_demo_without_metric_keeps_legacy_results(store):
    source, snapshot, dataset = _source(store, "retail_sales_extended.csv")
    plain = generate_demo("What is the profit margin by region?", dataset)
    assert plain.metrics == ()
    assert 'SUM("profit")' in plain.sql
    assert '"total_profit"' in plain.sql

    source, snapshot, dataset = _source(store, "retail_sales.csv")
    missing = generate_demo("What is the profit margin by category?", dataset)
    assert missing.clarification == (
        "This dataset has no profit or margin field. Profit needs revenue and cost, "
        "or a supplied profit column. Upload those fields or ask about revenue instead."
    )
