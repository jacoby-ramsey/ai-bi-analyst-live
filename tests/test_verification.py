import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from bi_analyst.generation import generate_demo
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.verification import (
    applicable_cases,
    answer_identity,
    canonical_rows,
    check_answer,
    check_verified,
    find_case,
    load_verified_cases,
    matches_confirmed,
    normalize_question,
    ConfirmedAnswers,
    verified_suggestions,
)


ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = ROOT / "evals" / "cases.json"
POSTGRES_PATH = ROOT / "evals" / "verified_postgres.json"
DATA_DIR = ROOT / "sample_data"


def load_cases(postgres_path=POSTGRES_PATH, data_dir=DATA_DIR):
    return load_verified_cases(CASES_PATH, postgres_path, data_dir)


def active_csv(tmp_path, filename, data_dir=DATA_DIR):
    source = CsvSqliteSource(tmp_path / "active.sqlite3")
    dataset = source.import_csv((data_dir / filename).read_bytes(), filename)
    return source, dataset, source.snapshot()


def test_loading_includes_only_gradeable_csv_cases_and_postgres_cases(tmp_path):
    cases = load_cases()
    ids = [case.id for case in cases]

    assert len(cases) == 27
    assert len(ids) == len(set(ids))
    assert [case.id for case in cases if case.source == "postgres"] == [
        "P01", "P02", "P03", "P04", "P05", "P06",
    ]
    assert all(case.expect["type"] in ("table", "scalar") for case in cases)
    assert not {"R11", "R12", "R13", "R14", "X09", "I04"}.intersection(ids)

    csv_only = load_cases(tmp_path / "missing-postgres.json")
    assert len(csv_only) == 21
    assert all(case.source == "csv" for case in csv_only)


@pytest.mark.parametrize(("change", "case_id"), [
    (lambda doc: doc["cases"][1].update(id="P01"), "P01"),
    (lambda doc: doc["cases"][0].update(expect={"type": "table", "order": "any", "rows": []}), "P01"),
    (lambda doc: doc["cases"][0].pop("reference_sql"), "P01"),
])
def test_malformed_postgres_cases_name_the_case(change, case_id, tmp_path):
    document = json.loads(POSTGRES_PATH.read_text(encoding="utf-8"))
    change(document)
    path = tmp_path / "bad-postgres.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match=case_id):
        load_cases(path)


@pytest.mark.parametrize(("text", "expected"), [
    ("  What is the TOTAL revenue?? ", "what is the total revenue"),
    ("What   is\n total revenue?", "what is total revenue"),
    ("Question.", "question"),
    ("Question!", "question"),
    ("Question?", "question"),
])
def test_question_normalization(text, expected):
    assert normalize_question(text) == expected


def test_find_case_uses_normalized_question():
    cases = load_cases()
    assert find_case("  WHAT IS TOTAL REVENUE BY CATEGORY?? ", cases).id == "R01"
    assert find_case("Which five product categories generated the most revenue?", cases) is None


def test_csv_applicability_requires_the_sample_rows_to_match(tmp_path):
    cases = load_cases()
    source, dataset, snapshot = active_csv(tmp_path, "retail_sales.csv")
    retail = applicable_cases(cases, source, dataset, snapshot, DATA_DIR)
    assert [case.id for case in retail] == [f"R{number:02}" for number in range(1, 11)]

    lines = (DATA_DIR / "retail_sales.csv").read_text(encoding="utf-8").splitlines()
    cells = lines[1].split(",")
    cells[4] = str(float(cells[4]) + 1)
    lines[1] = ",".join(cells)
    altered_source = CsvSqliteSource(tmp_path / "altered-active.sqlite3")
    altered_dataset = altered_source.import_csv(
        ("\n".join(lines) + "\n").encode("utf-8"), "retail_sales.csv",
    )
    altered_snapshot = altered_source.snapshot()
    assert applicable_cases(
        cases, altered_source, altered_dataset, altered_snapshot, DATA_DIR,
    ) == []

    inventory_source, inventory, inventory_snapshot = active_csv(tmp_path / "inventory", "inventory.csv")
    assert [case.id for case in applicable_cases(
        cases, inventory_source, inventory, inventory_snapshot, DATA_DIR,
    )] == ["I01", "I02", "I03"]


def test_reference_answers_grade_and_demo_filter_mismatch_is_explained(tmp_path):
    cases = load_cases()
    source, dataset, snapshot = active_csv(tmp_path, "retail_sales.csv")
    applicable = applicable_cases(cases, source, dataset, snapshot, DATA_DIR)

    for case in applicable:
        result = source.run(case.reference_sql, snapshot.fingerprint)
        assert check_verified(case, result.frame) == (True, None)

    electronics = next(case for case in applicable if case.id == "R09")
    generation = generate_demo(electronics.question, dataset)
    result = source.run(generation.sql, snapshot.fingerprint)
    verified, reason = check_verified(electronics, result.frame)
    assert not verified
    assert "2026-01" in reason and "12,400" in reason and "32,600" in reason


def test_suggestions_keep_file_order_and_match_each_sample(tmp_path):
    cases = load_cases()
    expected = {
        "retail_sales.csv": [
            "What is total revenue by category?",
            "Rank categories by total revenue",
            "What is the total revenue?",
            "How did total revenue change by month?",
        ],
        "retail_sales_extended.csv": [
            "What is total profit by category?",
            "What is total revenue by sales channel?",
            "What is the profit margin by region?",
            "Which 3 stores had the highest total profit?",
        ],
        "inventory.csv": [
            "What is total stock by warehouse?",
            "What is the total inventory value (stock times unit cost) by warehouse?",
            "How many distinct products are in the inventory?",
        ],
    }
    for index, (filename, questions) in enumerate(expected.items()):
        source, dataset, snapshot = active_csv(tmp_path / str(index), filename)
        applicable = applicable_cases(cases, source, dataset, snapshot, DATA_DIR)
        assert verified_suggestions(applicable) == questions

    postgres = [case for case in cases if case.source == "postgres"]
    assert verified_suggestions(postgres) == [case.question for case in postgres[:4]]


def test_confirmed_answers_round_trip_replace_and_remove(tmp_path):
    path = tmp_path / "confirmed_answers.json"
    confirmed = ConfirmedAnswers(path)
    frame = pd.DataFrame({"revenue": [95_300, 83_100]})

    saved = confirmed.save("What is total revenue?", "csv", "identity-1", "SELECT 1", frame)
    assert saved is not None
    assert json.loads(path.read_text(encoding="utf-8"))["answers"] == [saved]
    assert confirmed.find("WHAT IS TOTAL REVENUE??", "csv", "identity-1") == saved
    assert confirmed.find("What is total revenue?", "csv", "identity-2") is None

    replacement = confirmed.save("What is total revenue?!", "csv", "identity-1", "SELECT 2", frame)
    assert replacement is not None and replacement["id"] != saved["id"]
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["version"] == 1 and document["answers"] == [replacement]
    assert confirmed.find("What is total revenue?", "csv", "identity-1") == replacement
    assert confirmed.remove(replacement["id"])
    assert json.loads(path.read_text(encoding="utf-8"))["answers"] == []
    assert not confirmed.remove(replacement["id"])


def test_confirmed_answers_keep_only_the_newest_500(tmp_path):
    confirmed = ConfirmedAnswers(tmp_path / "confirmed_answers.json")
    frame = pd.DataFrame({"answer": [1]})
    for index in range(501):
        saved = confirmed.save(f"Question {index}", "csv", "identity", "SELECT 1", frame)
        assert saved is not None

    document = json.loads(confirmed.path.read_text(encoding="utf-8"))
    assert len(document["answers"]) == 500
    assert confirmed.find("Question 0", "csv", "identity") is None
    assert confirmed.find("Question 500", "csv", "identity") is not None


def test_confirmed_answers_reject_more_than_500_rows(tmp_path):
    confirmed = ConfirmedAnswers(tmp_path / "confirmed_answers.json")
    frame = pd.DataFrame({"answer": range(501)})

    assert confirmed.save("Large result", "csv", "identity", "SELECT 1", frame) is None
    assert not confirmed.path.exists()


def test_confirmed_answers_storage_failure_is_silent(tmp_path):
    path = tmp_path / "confirmed_answers.json"
    path.mkdir()
    confirmed = ConfirmedAnswers(path)

    assert confirmed.find("Question", "csv", "identity") is None
    assert confirmed.save("Question", "csv", "identity", "SELECT 1", pd.DataFrame({"x": [1]})) is None
    assert not confirmed.remove("missing")
    assert not confirmed.available
    assert confirmed.last_error == (
        "Confirmed answers could not be saved. Check BI_CONFIRMED_ANSWERS_PATH."
    )


def test_canonical_rows_ignore_names_and_order_and_normalize_values():
    left = pd.DataFrame({
        "amount": [95300, -0.0],
        "active": [True, False],
        "missing": [float("nan"), pd.NA],
        "label": ["  East ", "West"],
    })
    right = pd.DataFrame({
        "renamed_amount": [0, 95300.0],
        "renamed_flag": [False, True],
        "renamed_missing": [pd.NA, None],
        "renamed_label": ["West", "East"],
    })

    assert canonical_rows(left) == [["0.00", "false", "", "West"], ["95300.00", "true", "", "East"]]
    assert matches_confirmed({"rows": canonical_rows(left)}, right)


def test_answer_identity_uses_csv_shape_and_postgres_fingerprint(tmp_path):
    source, dataset, snapshot = active_csv(tmp_path / "one", "retail_sales.csv")
    another_source = CsvSqliteSource(tmp_path / "two" / "active.sqlite3")
    another_dataset = another_source.import_csv((DATA_DIR / "retail_sales.csv").read_bytes(), "retail_sales.csv")
    same_identity = answer_identity(source, dataset, snapshot)
    assert answer_identity(another_source, another_dataset, another_source.snapshot()) == same_identity

    renamed = another_source.import_csv((DATA_DIR / "retail_sales.csv").read_bytes(), "renamed.csv")
    assert answer_identity(another_source, renamed, another_source.snapshot()) != same_identity
    rows = "\n".join(f"label_{index},{index}" for index in range(dataset.row_count))
    different_schema = another_source.import_csv(
        f"other,value\n{rows}\n".encode("utf-8"), "retail_sales.csv",
    )
    assert answer_identity(another_source, different_schema, another_source.snapshot()) != same_identity
    assert answer_identity(
        SimpleNamespace(key="postgres"), None, SimpleNamespace(fingerprint="schema-hash"),
    ) == "postgres:schema-hash"


def test_check_answer_combines_verified_and_confirmed_results(tmp_path):
    cases = load_cases()
    source, dataset, snapshot = active_csv(tmp_path, "retail_sales.csv")
    applicable = applicable_cases(cases, source, dataset, snapshot, DATA_DIR)
    case = next(item for item in applicable if item.id == "R01")
    frame = source.run(case.reference_sql, snapshot.fingerprint).frame
    identity = answer_identity(source, dataset, snapshot)
    confirmed = ConfirmedAnswers(tmp_path / "confirmed.json")
    confirmed.save(case.question, source.key, identity, case.reference_sql, frame)

    check = check_answer(case.question, frame, applicable, confirmed, identity, source.key)
    assert check.verified and check.confirmed_matches
    assert check.verified_case.id == "R01"
    assert check.mismatch_reason is None
