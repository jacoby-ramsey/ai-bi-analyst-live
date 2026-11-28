import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from bi_analyst.generation import GenerationError, LLMSettings, generate_demo, generate_with_llm, parse_generation
from bi_analyst.presentation import build_kpis, choose_chart, takeaway
from bi_analyst.storage import QueryResult


def execute_demo(store, dataset, question):
    generated = generate_demo(question, dataset)
    assert generated.sql, generated.clarification
    store.validate_query(generated.sql, dataset.dataset_id)
    return store.run_query(generated.sql, dataset.dataset_id)


def test_spec_category_ranking_matches_known_totals(store, retail):
    result = execute_demo(store, retail, "Which five product categories generated the most revenue?")
    assert result.frame.to_dict("records") == [
        {"category": "Electronics", "total_revenue": 109_200},
        {"category": "Furniture", "total_revenue": 76_500},
        {"category": "Office Supplies", "total_revenue": 49_300},
        {"category": "Accessories", "total_revenue": 35_200},
    ]
    assert choose_chart(result.frame).kind == "bar"
    assert "Electronics" in takeaway(result) and "109,200" in takeaway(result)
    kpis = {kpi.label: kpi.value for kpi in build_kpis(result)}
    assert kpis["Top category"] == "Electronics"
    assert kpis["Top revenue"] == "109,200"
    assert kpis["Displayed total revenue"] == "270,200"


def test_spec_monthly_trend_matches_known_totals(store, retail):
    result = execute_demo(store, retail, "How did total revenue change by month?")
    assert result.frame["month"].tolist() == [f"2026-{month:02d}" for month in range(1, 7)]
    assert result.frame["total_revenue"].tolist() == [32600, 38100, 43300, 44500, 52300, 59400]
    assert choose_chart(result.frame).kind == "line"
    assert "82.2%" in takeaway(result) and "59,400" in takeaway(result)
    kpis = {kpi.label: kpi for kpi in build_kpis(result)}
    assert kpis["Latest month"].value == "59,400"
    assert kpis["Change vs first period"].value == "+82.2%"
    assert kpis["Change vs first period"].delta == "+26,800"
    assert kpis["Peak month"].value == "59,400"
    assert kpis["Periods"].value == "6"


def test_spec_missing_profit_asks_instead_of_running(store, retail):
    generation = generate_demo("What was our profit by category?", retail)
    assert generation.sql is None
    assert "profit" in generation.clarification
    assert "cost" in generation.clarification


def test_filters_averages_count_and_limits(store, retail):
    result = execute_demo(store, retail, "What is average revenue by category where region = 'West'?")
    assert result.frame.iloc[0].to_dict() == {"category": "Electronics", "average_revenue": 18600.0}
    result = execute_demo(store, retail, "How many rows are there?")
    assert result.frame.iloc[0, 0] == 24
    result = execute_demo(store, retail, "What is total revenue in 2026?")
    assert result.frame.iloc[0, 0] == 270200
    result = execute_demo(store, retail, "What are the top 2 categories by revenue?")
    assert len(result.frame) == 2


@pytest.mark.parametrize("question", [
    "What is total revenue by category before March?",
    "What is total revenue for West?",
    "What is total by category?",
    "What is profit by category?",
    "How many products are there?",
    "What is revenue growth by month?",
    "What is total revenue last month?",
])
def test_demo_does_not_silently_ignore_unsupported_or_ambiguous_requests(retail, question):
    generation = generate_demo(question, retail)
    assert generation.sql is None
    assert generation.clarification


def test_second_csv_uses_its_own_schema(store):
    dataset = store.import_csv((Path(__file__).parents[1] / "sample_data/inventory.csv").read_bytes(), "inventory.csv")
    result = execute_demo(store, dataset, "What is total stock by warehouse?")
    assert result.frame.to_dict("records") == [{"warehouse": "West", "total_stock": 310}, {"warehouse": "East", "total_stock": 291}]
    assert generate_demo("What is total revenue?", dataset).clarification


def test_llm_receives_only_question_and_schema(retail):
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output_text='{"sql": "SELECT SUM(revenue) AS total FROM dataset;"}')
    context = MagicMock()
    context.__enter__.return_value = client
    with patch("bi_analyst.generation.OpenAI", return_value=context):
        answer = generate_with_llm("Total revenue?", retail, LLMSettings(api_key="test-key"))
    sent = json.loads(client.responses.create.call_args.kwargs["input"])
    assert set(sent) == {"question", "schema"}
    assert set(sent["schema"]) == {"table", "columns"}
    assert all(set(c) == {"name", "original_header", "type"} for c in sent["schema"]["columns"])
    assert "Studio monitor" not in json.dumps(sent)
    assert retail.filename not in json.dumps(sent)
    assert answer.sql.startswith("SELECT")


def test_minimum_and_maximum_are_not_treated_as_totals(store, retail):
    assert execute_demo(store, retail, "What is the minimum revenue?").frame.iloc[0, 0] == 4200
    assert execute_demo(store, retail, "What is the maximum revenue?").frame.iloc[0, 0] == 24600


def test_llm_chat_compatibility_and_clarification(retail):
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"clarification":"Which cost field should I use?"}'))])
    context = MagicMock()
    context.__enter__.return_value = client
    with patch("bi_analyst.generation.OpenAI", return_value=context):
        answer = generate_with_llm("Profit?", retail, LLMSettings(api_key="test-key", api_style="chat_completions"))
    assert answer.sql is None and "cost" in answer.clarification


@pytest.mark.parametrize("content", [None, "not JSON", "[]", '{"sql":1}', '{"sql":"SELECT 1", "clarification":"both"}'])
def test_invalid_model_responses_do_not_become_queries(content):
    with pytest.raises(GenerationError):
        parse_generation(content)


def test_table_only_shapes_empty_and_null_aggregates():
    for frame in [pd.DataFrame(), pd.DataFrame({"x": [1, 2], "y": [3, 4], "z": [5, 6]}), pd.DataFrame({"total": [None]})]:
        assert choose_chart(frame) is None
    assert "No rows matched" in takeaway(QueryResult(pd.DataFrame(), 1, False, 500))
    assert "missing values" in takeaway(QueryResult(pd.DataFrame({"total": [None]}), 1, False, 500))
    assert build_kpis(QueryResult(pd.DataFrame(), 1, False, 500)) == ()
    assert build_kpis(QueryResult(pd.DataFrame({"total": [None]}), 1, False, 500)) == ()
    assert build_kpis(QueryResult(pd.DataFrame({"x": [1, 2], "y": [3, 4], "z": [5, 6]}), 1, False, 500)) == ()


def test_tied_rankings_and_zero_baseline_do_not_make_false_claims():
    tied = QueryResult(pd.DataFrame({"category": ["A", "B"], "total": [4, 4]}), 1, False, 500)
    assert "tied" in takeaway(tied)
    zero = QueryResult(pd.DataFrame({"month": ["2026-01", "2026-02"], "total": [0, 40]}), 1, False, 500)
    assert "%" not in takeaway(zero)
    assert "increased" in takeaway(zero)
    zero_kpis = {kpi.label: kpi for kpi in build_kpis(zero)}
    assert zero_kpis["Change vs first period"].value == "+40"
    assert zero_kpis["Change vs first period"].delta is None

    tied_kpis = build_kpis(tied)
    assert tied_kpis[0].value == "A, B (tie)"


def test_kpis_avoid_unsafe_or_misleading_group_summaries():
    average = QueryResult(
        pd.DataFrame({"category": ["A", "B"], "average_revenue": [10.0, 20.0]}),
        1,
        False,
        500,
    )
    assert [kpi.label for kpi in build_kpis(average)] == [
        "Top category", "Top average revenue", "Groups",
    ]

    truncated = QueryResult(
        pd.DataFrame({"category": ["A", "B"], "total_revenue": [10, 20]}),
        1,
        True,
        2,
    )
    labels = [kpi.label for kpi in build_kpis(truncated)]
    assert labels == [
        "Displayed Top category", "Displayed Top revenue", "Displayed Groups", "Displayed total revenue",
    ]
