import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bi_analyst.evaluation import grade_frame, load_cases
from bi_analyst.followups import (
    chain_question_key,
    drill_fields_csv,
    drill_fields_postgres,
    drill_literal,
    drill_question,
    extend_chain,
    metric_phrase,
    selection_value,
    short_question,
    text_distinct_counts,
    trail,
)
from bi_analyst.generation import PriorTurn, generate_demo
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.storage import QueryError
from test_app_postgres import fake_snapshot


ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DATA = ROOT / "sample_data"
CASES = load_cases(ROOT / "evals" / "cases.json", SAMPLE_DATA)


def load_csv(tmp_path, filename):
    source = CsvSqliteSource(tmp_path / (filename + ".sqlite3"))
    dataset = source.import_csv((SAMPLE_DATA / filename).read_bytes(), filename)
    return source, dataset


def test_chain_helpers_trim_join_and_keep_only_the_last_three_turns():
    context = [PriorTurn(f"Question {index}", f"SELECT {index}") for index in range(4)]

    assert short_question("  What is total revenue?  ") == "What is total revenue?"
    assert short_question("abcdefghijk", limit=10) == "abcdefghi…"
    assert short_question("abcdef ghijk", limit=8) == "abcdef…"
    assert trail(["  First question  ", "A very long question that needs shortening"])
    assert trail(["First question", "Second question"]) == "First question › Second question"
    extended = extend_chain(context, "  Next question  ", "SELECT next")
    assert extended == [*context[-2:], PriorTurn("Next question", "SELECT next")]
    assert chain_question_key([], "  Start fresh  ") == "Start fresh"
    assert chain_question_key(context[-2:], "  Next question  ") == "Question 2 › Question 3 › Next question"


@pytest.mark.parametrize(("metric", "expected"), [
    ("revenue", "total revenue"),
    ("total_revenue", "total revenue"),
    ("avg_discount", "avg discount"),
    ("count_orders", "count orders"),
    ("discount_pct", "total discount pct"),
])
def test_metric_phrase(metric, expected):
    assert metric_phrase(metric) == expected


@pytest.mark.parametrize(("value", "expected"), [
    (12, "12"),
    (2026.0, "2026"),
    (12.5, "12.5"),
    ("Electronics", "'Electronics'"),
    ("O'Neil", '"O\'Neil"'),
    ('A "quoted" value', '\'A "quoted" value\''),
    ('both \' and "', None),
    (True, None),
    (None, None),
])
def test_drill_literal(value, expected):
    assert drill_literal(value) == expected


def test_drill_question_is_understood_by_demo_rules_and_matches_r09(tmp_path):
    source, dataset = load_csv(tmp_path, "retail_sales.csv")
    question = drill_question("revenue", "month", "category", "Electronics")
    assert question == "What is total revenue by month where category = 'Electronics'?"
    generation = generate_demo(question, dataset)
    result = source.run(generation.sql, dataset.dataset_id)
    case = next(case for case in CASES if case.id == "R09")

    assert grade_frame(result.frame, case.expect) == (True, None)


def test_csv_drill_fields_and_distinct_count_query(tmp_path):
    retail_source, retail = load_csv(tmp_path, "retail_sales.csv")
    extended_source, extended = load_csv(tmp_path, "retail_sales_extended.csv")

    class CountingSource:
        def __init__(self, source):
            self.source = source
            self.calls = []

        def run(self, sql, fingerprint):
            self.calls.append(sql)
            return self.source.run(sql, fingerprint)

    counting = CountingSource(retail_source)
    counts = text_distinct_counts(counting, retail)
    assert len(counting.calls) == 1
    assert drill_fields_csv(retail_source, retail, counts, {"category"}) == ["month", "region", "product"]

    extended_counts = text_distinct_counts(extended_source, extended)
    assert drill_fields_csv(
        extended_source, extended, extended_counts, {"category"},
    ) == ["month", "region", "sales_channel", "customer_segment", "promotion"]

    class BrokenSource:
        def run(self, *_):
            raise QueryError("Could not count fields.")

    assert text_distinct_counts(BrokenSource(), retail) == {}


def test_postgres_drill_fields_use_default_schema_text_tables():
    snapshot = fake_snapshot()

    assert drill_fields_postgres(snapshot, set()) == ["month", "category", "region"]
    assert drill_fields_postgres(snapshot, {"category"}) == ["month", "region"]
    assert len(drill_fields_postgres(snapshot, set())) <= 5


def test_selection_value_handles_populated_empty_and_missing_events():
    populated = SimpleNamespace(selection={"drill": [{"category": "Electronics"}]})

    assert selection_value(populated, "drill", "category") == "Electronics"
    assert selection_value({"selection": {"drill": []}}, "drill", "category") is None
    assert selection_value({"selection": {}}, "drill", "category") is None
