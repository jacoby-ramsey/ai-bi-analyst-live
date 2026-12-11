import json
from pathlib import Path

import pytest

from bi_analyst.metrics import (
    DEFAULT_CATALOG_PATH,
    MetricCatalogError,
    MissingMetric,
    ResolvedMetric,
    catalog_path_from_environment,
    join_and,
    load_catalog,
    match_metrics,
    missing_message,
    resolve,
    resolve_all,
    resolve_ids,
)


ROOT = Path(__file__).resolve().parents[1]


def _document():
    return json.loads((ROOT / "metrics.json").read_text(encoding="utf-8"))


def _write_catalog(tmp_path, document, name="metrics.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_repository_catalog_loads_six_metrics_in_file_order():
    catalog = load_catalog()
    assert len(catalog.metrics) == 6
    assert [metric.id for metric in catalog.metrics] == [
        "profit", "profit_margin", "average_price", "average_discount",
        "average_order_value", "inventory_value",
    ]
    assert catalog.path == "metrics.json"


@pytest.mark.parametrize(("mutation", "expected"), [
    ("version", "version"),
    ("empty_metrics", "metrics"),
    ("bad_id", "id"),
    ("duplicate_id", "id"),
    ("shared_synonym", "synonyms"),
    ("bad_unit", "unit"),
    ("bad_placeholders", "sql"),
    ("forbidden_word", "sql"),
    ("semicolon", "sql"),
])
def test_invalid_catalogs_name_the_invalid_field(tmp_path, mutation, expected):
    document = _document()
    first = document["metrics"][0]
    if mutation == "version":
        document["version"] = 2
    elif mutation == "empty_metrics":
        document["metrics"] = []
    elif mutation == "bad_id":
        first["id"] = "Bad-ID"
    elif mutation == "duplicate_id":
        document["metrics"][1]["id"] = first["id"]
    elif mutation == "shared_synonym":
        document["metrics"][1]["synonyms"][0] = first["synonyms"][0].upper()
    elif mutation == "bad_unit":
        first["unit"] = "dollars"
    elif mutation == "bad_placeholders":
        first["variants"][0]["sql"] = "SUM({revenue})"
    elif mutation == "forbidden_word":
        first["variants"][0]["sql"] = "SELECT {profit}"
    elif mutation == "semicolon":
        first["variants"][0]["sql"] = "SUM({profit});"
    path = _write_catalog(tmp_path, document)
    with pytest.raises(MetricCatalogError, match=expected):
        load_catalog(path)


def test_bad_json_is_a_readable_catalog_error(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(MetricCatalogError, match=r"Cannot read metrics catalog .*broken\.json"):
        load_catalog(path)


def test_catalog_path_uses_environment_then_default(monkeypatch, tmp_path):
    custom = tmp_path / "custom.json"
    monkeypatch.setenv("BI_METRICS_PATH", str(custom))
    assert catalog_path_from_environment() == custom
    monkeypatch.delenv("BI_METRICS_PATH")
    assert catalog_path_from_environment() == DEFAULT_CATALOG_PATH


@pytest.mark.parametrize(("texts", "expected"), [
    (["What is the profit margin by region?"], ["profit_margin"]),
    (["Which 3 stores had the highest total profit?"], ["profit"]),
    (["What is the average discount percentage by promotion?"], ["average_discount"]),
    (["What is the total inventory value (stock times unit cost) by warehouse?"], ["inventory_value"]),
    (["What is total revenue by category?"], []),
    (["Show profit and margin by region"], ["profit", "profit_margin"]),
    (["What were the margins by month?"], ["profit_margin"]),
    (["profit margin", "profit", "average price"], ["profit_margin", "profit", "average_price"]),
])
def test_match_metrics_uses_longest_matches_and_first_appearance(texts, expected):
    catalog = load_catalog()
    assert [metric.id for metric in match_metrics(texts, catalog)] == expected


def test_resolve_uses_exact_columns_and_first_available_variant():
    catalog = load_catalog()
    by_id = {metric.id: metric for metric in catalog.metrics}
    retail = {"date", "region", "category", "product", "units", "unit_price", "revenue"}
    extended = retail | {"profit", "cost", "discount_pct", "list_price", "sales_channel", "promotion"}
    inventory = {"product_id", "product_name", "category", "warehouse", "stock", "unit_cost"}

    assert [isinstance(item, ResolvedMetric) for item in resolve_all(catalog, retail)] == [
        False, False, True, False, False, False,
    ]
    assert [isinstance(item, ResolvedMetric) for item in resolve_all(catalog, extended)] == [
        True, True, True, True, False, False,
    ]
    assert [isinstance(item, ResolvedMetric) for item in resolve_all(catalog, inventory)] == [
        False, False, False, False, False, True,
    ]
    cost_only_profit = resolve(by_id["profit"], {"revenue", "cost"})
    assert isinstance(cost_only_profit, ResolvedMetric)
    assert cost_only_profit.sql == 'SUM("revenue") - SUM("cost")'


def test_missing_messages_and_join_and_are_exact():
    catalog = load_catalog()
    by_id = {metric.id: metric for metric in catalog.metrics}
    missing_profit = resolve(by_id["profit"], {"revenue", "units"})
    missing_margin = resolve(by_id["profit_margin"], {"revenue", "units"})
    assert isinstance(missing_profit, MissingMetric)
    assert isinstance(missing_margin, MissingMetric)
    assert missing_message(missing_profit) == (
        "Profit needs the profit field, or the revenue and cost fields. Missing from this data: cost, profit. "
        "Ask about a metric this data has, or add those fields to your file."
    )
    assert missing_message(missing_margin) == (
        "Profit margin needs the profit and revenue fields, or the revenue and cost fields. "
        "Missing from this data: cost, profit. Ask about a metric this data has, or add those fields to your file."
    )
    assert [join_and(items) for items in (["a"], ["a", "b"], ["a", "b", "c"])] == [
        "a", "a and b", "a, b and c",
    ]


def test_resolve_ids_skips_unknown_unavailable_and_preserves_order():
    catalog = load_catalog()
    metrics = resolve_ids(catalog, {"revenue", "units"}, ["average_price", "missing", "profit", "average_price"])
    assert [metric.id for metric in metrics] == ["average_price", "average_price"]
