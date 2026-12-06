import json

import pytest

from bi_analyst.generation import (
    POSTGRES_PROMPT,
    SYSTEM_PROMPT,
    _filter_step,
    build_system_prompt,
    generate_demo,
    parse_generation,
    trend_explanation,
)
from bi_analyst.investigation import MonthlyTrend, TrendFilter


DEMO_EXPECTATIONS = [
    (
        "Which five product categories generated the most revenue?",
        (
            "Groups rows by category",
            "Calculates the total revenue for each category",
            "Sorts from highest to lowest",
            "Keeps the top 5",
        ),
        'SELECT "category",\n       SUM("revenue") AS "total_revenue"\nFROM dataset\n'
        'GROUP BY "category"\nORDER BY "total_revenue" DESC\nLIMIT 5;',
    ),
    (
        "How did total revenue change by month?",
        ("Adds up revenue for each month, using the date field", "Lists months in date order"),
        'SELECT strftime(\'%Y-%m\', "date") AS month,\n       SUM("revenue") AS "total_revenue"\n'
        'FROM dataset\nWHERE strftime(\'%Y-%m\', "date") IS NOT NULL\n'
        'GROUP BY strftime(\'%Y-%m\', "date")\nORDER BY month ASC;',
    ),
    (
        "What is total revenue where region = 'West'?",
        ("Keeps only rows where region is West", "Calculates the total revenue across the matching rows"),
        'SELECT SUM("revenue") AS "total_revenue"\nFROM dataset\nWHERE "region" = \'West\';',
    ),
    (
        "How many rows are there?",
        ("Counts all rows",),
        'SELECT COUNT(*) AS "row_count"\nFROM dataset;',
    ),
    (
        "Show the first 5 rows",
        ("Shows the first 5 rows of the dataset",),
        "SELECT *\nFROM dataset\nLIMIT 5;",
    ),
    (
        "What is the average units by region?",
        (
            "Groups rows by region",
            "Calculates the average units for each region",
            "Sorts from highest to lowest",
        ),
        'SELECT "region",\n       AVG("units") AS "average_units"\nFROM dataset\n'
        'GROUP BY "region"\nORDER BY "average_units" DESC;',
    ),
    (
        "What is total revenue by year?",
        (
            "Groups rows by year, using the date field",
            "Calculates the total revenue for each year",
            "Lists years in date order",
        ),
        'SELECT strftime(\'%Y\', "date") AS year,\n       SUM("revenue") AS "total_revenue"\n'
        'FROM dataset\nGROUP BY strftime(\'%Y\', "date")\nORDER BY year ASC;',
    ),
]


@pytest.mark.parametrize(("question", "steps", "sql"), DEMO_EXPECTATIONS)
def test_demo_steps_and_sql_are_unchanged(retail, question, steps, sql):
    generation = generate_demo(question, retail)
    assert generation.explanation == steps
    assert generation.sql == sql


@pytest.mark.parametrize(("operator", "wording"), [
    ("=", "is"),
    ("!=", "is not"),
    (">", "is greater than"),
    ("<", "is less than"),
    (">=", "is at least"),
    ("<=", "is at most"),
    ("year", "is in"),
])
@pytest.mark.parametrize(("value", "display"), [("West", "West"), (5, "5"), (5.0, "5"), (None, "empty")])
def test_filter_step_wording_and_values(operator, wording, value, display):
    item = TrendFilter("postal_code", operator, value)
    assert _filter_step(item) == f"Keeps only rows where postal code {wording} {display}"


def test_trend_explanation_places_filter_before_month_steps():
    unfiltered = MonthlyTrend("order_date", "total_revenue")
    filtered = MonthlyTrend("order_date", "total_revenue", (TrendFilter("region", "=", "West"),))

    assert trend_explanation(unfiltered) == (
        "Adds up total revenue for each month, using the order date field",
        "Lists months in date order",
    )
    assert trend_explanation(filtered) == (
        "Keeps only rows where region is West",
        "Adds up total revenue for each month, using the order date field",
        "Lists months in date order",
    )


def test_ai_explanation_is_trimmed_and_limited_to_five():
    result = parse_generation(json.dumps({"sql": "SELECT 1", "explanation": [" first ", "second", "third", "fourth", "fifth", "sixth", "seventh"]}))
    assert result.explanation == ("first", "second", "third", "fourth", "fifth")


def test_ai_explanation_cuts_long_items_to_160_characters():
    result = parse_generation(json.dumps({"sql": "SELECT 1", "explanation": ["x" * 200]}))
    assert result.explanation == ("x" * 159 + "…",)
    assert len(result.explanation[0]) == 160


@pytest.mark.parametrize("explanation", [
    "a string",
    {"step": "not a list"},
    [1, 2],
    [" ", ""],
])
def test_invalid_ai_explanation_is_ignored(explanation):
    result = parse_generation(json.dumps({"sql": "SELECT 1", "explanation": explanation}))
    assert result.explanation == ()


def test_ai_explanation_is_ignored_for_clarification_and_monthly_trend(retail):
    clarification = parse_generation(json.dumps({
        "clarification": "Which metric?",
        "explanation": ["This should be ignored"],
    }))
    trend = parse_generation(json.dumps({
        "monthly_trend": {"date_column": "date", "metric": "revenue", "filters": []},
        "explanation": ["This should also be ignored"],
    }), retail)

    assert clarification.clarification == "Which metric?"
    assert clarification.explanation == ()
    assert trend.explanation == (
        "Adds up revenue for each month, using the date field",
        "Lists months in date order",
    )


def test_missing_ai_explanation_defaults_to_empty():
    assert parse_generation('{"sql":"SELECT 1"}').explanation == ()


def test_prompts_request_plain_english_explanations():
    for prompt in (SYSTEM_PROMPT, POSTGRES_PROMPT):
        assert '"explanation"' in prompt
        assert "1 to 5 short plain-English steps" in prompt
    assert "monthly_trend" in build_system_prompt("sqlite")
    assert "Do not include an explanation with monthly_trend" in SYSTEM_PROMPT
