import json
from fractions import Fraction
from pathlib import Path

import pytest

from bi_analyst.evaluation import _Attempt, _grade_attempt, grade_frame, load_cases
from bi_analyst.generation import GenerationError, generate_demo, parse_generation
from bi_analyst.investigation import (
    InvestigationContext,
    PeriodTotal,
    TrendFilter,
    compare,
    evidence,
    period_totals,
    price_volume_effects,
)
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.storage import QueryError


ROOT = Path(__file__).resolve().parents[1]
CASES = load_cases(ROOT / "evals" / "cases.json", ROOT / "sample_data")


def trend_context(store, dataset, question="How did total revenue change by month?", *, row_limit=500):
    generation = generate_demo(question, dataset)
    assert generation.monthly_trend, generation.clarification
    result = store.run_query(generation.sql, dataset.dataset_id, row_limit=row_limit)
    context = InvestigationContext.from_result(dataset, generation.monthly_trend, result)
    assert context is not None
    return context


def test_retail_contributions_and_price_volume_reconcile(store, retail):
    context = trend_context(store, retail)
    assert context.periods == ("2026-05", "2026-06")
    comparison = compare(store, retail, context, "category")
    assert (comparison.earlier.amount, comparison.later.amount, comparison.change) == (52_300, 59_400, 7_100)
    assert comparison.growth == pytest.approx(0.136, abs=0.0005)
    assert {item.value: item.change for item in comparison.movements} == {
        "Electronics": 3200, "Furniture": 1600, "Office Supplies": 1400, "Accessories": 900,
    }
    assert sum(item.change for item in comparison.movements) == comparison.change

    category = (TrendFilter("category", "=", "Electronics"),)
    products = compare(store, retail, context, "product", category)
    assert [(item.value, item.change) for item in products.movements] == [("Studio monitor", 3200)]
    filters = (*category, TrendFilter("product", "=", "Studio monitor"))
    totals = period_totals(store, retail, context, ("revenue", "units"), filters)
    assert [total.amount for total in totals["units"]] == [68, 78]
    assert [total.amount for total in totals["revenue"]] == [21_400, 24_600]
    effects = price_volume_effects(totals["revenue"], totals["units"])
    assert effects.volume_effect == Fraction(53_500, 17)
    assert effects.price_effect == Fraction(900, 17)
    assert effects.volume_effect + effects.price_effect == 3200
    preview, count = evidence(store, retail, context, filters)
    assert count == 2
    assert preview.frame[["date", "region"]].values.tolist() == [
        ["2026-05-08", "West"], ["2026-06-08", "Central"],
    ]


def test_profit_monthly_plan_becomes_plain_query_and_matches_x05(store):
    path = ROOT / "sample_data" / "retail_sales_extended.csv"
    dataset = store.import_csv(path.read_bytes(), path.name)
    generation = parse_generation(json.dumps({"monthly_trend": {
        "date_column": "date", "metric": "profit", "filters": [],
    }}), dataset)

    assert generation.sql is not None
    assert generation.monthly_trend is None
    result = store.run_query(generation.sql, dataset.dataset_id)
    case = next(case for case in CASES if case.id == "X05")
    assert grade_frame(result.frame, case.expect) == (True, None)


def test_monthly_plan_still_rejects_non_numeric_metric_and_non_date_field(store):
    dataset = store.import_csv(
        (ROOT / "sample_data" / "retail_sales_extended.csv").read_bytes(), "retail_sales_extended.csv",
    )
    with pytest.raises(GenerationError, match="numeric revenue or units field"):
        parse_generation(json.dumps({"monthly_trend": {
            "date_column": "date", "metric": "category", "filters": [],
        }}), dataset)
    with pytest.raises(GenerationError, match="ISO date field"):
        parse_generation(json.dumps({"monthly_trend": {
            "date_column": "region", "metric": "profit", "filters": [],
        }}), dataset)


def test_revenue_monthly_plan_stays_an_investigation_and_r14_passes(store, retail):
    generation = parse_generation(json.dumps({"monthly_trend": {
        "date_column": "date", "metric": "revenue", "filters": [],
    }}), retail)
    unit_generation = parse_generation(json.dumps({"monthly_trend": {
        "date_column": "date", "metric": "units", "filters": [],
    }}), retail)
    source = CsvSqliteSource(store.path)
    result = source.run(generation.sql, retail.dataset_id)
    case = next(case for case in CASES if case.id == "R14")

    assert generation.monthly_trend is not None
    assert unit_generation.monthly_trend is not None
    assert _grade_attempt(case, source, _Attempt(generation=generation, result=result)) == ("correct", None)


def test_filtered_trend_carries_scope_down_to_the_source_rows(store, retail):
    context = trend_context(store, retail, "How did total revenue change by month where region = 'West' in 2026?")
    comparison = compare(store, retail, context, "category")
    assert (comparison.earlier.amount, comparison.later.amount, comparison.change) == (28_300, 16_400, -11_900)
    electronics = (TrendFilter("category", "=", "Electronics"),)
    products = compare(store, retail, context, "product", electronics, observed_parent=True)
    assert products.change is None
    assert products.later == PeriodTotal(0, 0, None)
    assert [item.change for item in products.movements] == [-21_400]
    preview, count = evidence(store, retail, context, electronics)
    assert count == 1
    assert preview.frame["region"].tolist() == ["West"]


def test_defaults_use_displayed_months_and_units_are_additive(store, retail):
    context = trend_context(store, retail, "How did total units change by month?", row_limit=3)
    assert context.periods == ("2026-02", "2026-03")
    comparison = compare(store, retail, context, "region")
    assert (comparison.earlier.amount, comparison.later.amount, comparison.change) == (531, 590, 59)


def test_flat_headline_preserves_offsets_and_blank_groups(store):
    dataset = store.import_csv(
        b"date,category,revenue\n2026-05-01,,25\n2026-05-01,Unassigned,0\n"
        b"2026-06-01,New,25\n2026-06-01,Unassigned,0\n",
        "offsets.csv",
    )
    context = trend_context(store, dataset)
    comparison = compare(store, dataset, context, "category")
    assert comparison.change == 0
    assert {item.label: (item.earlier, item.later, item.change) for item in comparison.movements} == {
        "Unassigned": (25, 0, -25), "New": (0, 25, 25), "Value: Unassigned": (0, 0, 0),
    }
    preview, count = evidence(store, dataset, context, (TrendFilter("category", "=", None),))
    assert count == 1 and preview.frame["revenue"].tolist() == [25]


def test_other_reconciles_and_evidence_caps_only_the_preview(store):
    lines = ["date,category,revenue"]
    for i, change in enumerate((12, -11, 10, 9, -8, -7, 1)):
        lines.extend((f"2026-05-01,Group {i},100", f"2026-06-01,Group {i},{100 + change}"))
    lines.extend(["2026-05-02,Group 0,1", "2026-06-02,Group 0,1"] * 501)
    dataset = store.import_csv("\n".join(lines).encode(), "long.csv")
    context = trend_context(store, dataset)
    comparison = compare(store, dataset, context, "category")
    assert comparison.earlier.amount == 1201
    assert comparison.movements[0].earlier == 601
    assert [item.change for item in comparison.movements] == [12, -11, 10, 9, -8, -6]
    assert comparison.movements[-1].label == "Other"
    assert comparison.movements[-1].other_count == 2
    assert sum(item.change for item in comparison.movements) == comparison.change
    preview, count = evidence(store, dataset, context, (TrendFilter("category", "=", "Group 0"),))
    assert count == 1004
    assert preview.truncated and len(preview.frame) == 500


def test_missing_metric_suppresses_breakdown_and_identifies_affected_rows(store):
    dataset = store.import_csv(
        b"date,category,revenue\n2026-05-01,A,10\n2026-06-01,A,20\n2026-06-02,B,\n",
        "missing.csv",
    )
    context = trend_context(store, dataset)
    comparison = compare(store, dataset, context, "category")
    assert comparison.later == PeriodTotal(2, 1, 20)
    assert comparison.change is None and comparison.movements == ()
    preview, count = evidence(store, dataset, context, missing=("revenue",))
    assert count == 1
    assert preview.frame["date"].tolist() == ["2026-06-02"]


@pytest.mark.parametrize("earlier", ["2026-05-02,Target,0,10\n", ""])
def test_zero_baseline_units_or_new_product_retains_observed_contribution(store, earlier):
    dataset = store.import_csv(
        ("date,product,units,revenue\n2026-05-01,Other,4,20\n" + earlier + "2026-06-03,Target,5,30\n").encode(),
        "products.csv",
    )
    context = trend_context(store, dataset)
    comparison = compare(store, dataset, context, "product")
    contribution = next(item for item in comparison.movements if item.value == "Target")
    assert contribution.change == (20 if earlier else 30)
    totals = period_totals(store, dataset, context, ("revenue", "units"), (TrendFilter("product", "=", "Target"),))
    assert price_volume_effects(totals["revenue"], totals["units"]) is None


def test_connected_plan_is_validated_and_raw_sql_has_no_investigation_context(store, retail):
    plan = {
        "date_column": "date", "metric": "revenue",
        "filters": [{"column": "region", "operator": "=", "value": "West"}],
    }
    generation = parse_generation(json.dumps({"monthly_trend": plan}), retail)
    result = store.run_query(generation.sql, retail.dataset_id)
    context = InvestigationContext.from_result(retail, generation.monthly_trend, result)
    assert compare(store, retail, context, "category").change == -11_900
    assert parse_generation(json.dumps({"sql": generation.sql}), retail).monthly_trend is None
    with pytest.raises(GenerationError, match="Unknown investigation field"):
        parse_generation(json.dumps({"monthly_trend": dict(plan, date_column="unknown")}), retail)
    replaced = store.import_csv(b"date,revenue\n2026-05-01,10\n", "new.csv")
    with pytest.raises(QueryError, match="dataset changed"):
        compare(store, replaced, context, None)
