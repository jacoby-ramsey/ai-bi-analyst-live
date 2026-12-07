import hashlib
import json
import re
import sys
import tempfile
from collections import Counter
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from test_app import start_app
from test_app_query_log import generate_and_run_monthly, open_query_log

from bi_analyst.evaluation import (
    EvalConfigError, _case_manifest, format_scorecard, grade_frame, load_cases, run_suite, summarize, write_results,
)
from bi_analyst.generation import LLMSettings, PriorTurn
from bi_analyst.query_log import QueryLog
from bi_analyst.sources import CsvSqliteSource


ROOT = Path(__file__).resolve().parents[1]
CASES_FILE = ROOT / "evals" / "cases.json"
DATA_DIR = ROOT / "sample_data"
CASES = load_cases(CASES_FILE, DATA_DIR)
BY_ID = {case.id: case for case in CASES}
FOLLOWUPS_FILE = ROOT / "evals" / "followups.json"
FOLLOWUP_CASES = load_cases(FOLLOWUPS_FILE, DATA_DIR)


def test_answer_key_matches_original_and_has_unique_ids():
    assert CASES_FILE.read_bytes() == (ROOT / "eval_cases.json").read_bytes()
    assert len(CASES) == len(BY_ID) == 27


@pytest.mark.parametrize(
    "case", [case for case in CASES if case.expect["type"] in ("table", "scalar")],
    ids=lambda case: case.id,
)
def test_reference_sql_matches_answer_key(case, tmp_path):
    source = CsvSqliteSource(tmp_path / "reference.sqlite3")
    dataset = source.import_csv((DATA_DIR / case.dataset).read_bytes(), case.dataset)
    source.validate(case.reference_sql, dataset.dataset_id)
    result = source.run(case.reference_sql, dataset.dataset_id)

    assert grade_frame(result.frame, case.expect) == (True, None)


def test_followup_answer_key_context_and_reference_sql_run(tmp_path):
    assert len(FOLLOWUP_CASES) == 8
    assert FOLLOWUP_CASES[0].context == (PriorTurn(
        "What is total revenue by category?",
        'SELECT "category", SUM("revenue") AS revenue FROM dataset GROUP BY "category"',
    ),)
    assert len(FOLLOWUP_CASES[5].context) == 2
    sources = {}
    for case in FOLLOWUP_CASES:
        if case.dataset not in sources:
            sources[case.dataset] = CsvSqliteSource(tmp_path / f"{case.dataset}.sqlite3")
            sources[case.dataset].import_csv((DATA_DIR / case.dataset).read_bytes(), case.dataset)
        source = sources[case.dataset]
        dataset_id = source.dataset.dataset_id
        for turn in case.context:
            source.validate(turn.sql, dataset_id)
            source.run(turn.sql, dataset_id)
        if case.reference_sql is not None:
            source.validate(case.reference_sql, dataset_id)
            result = source.run(case.reference_sql, dataset_id)
            if case.expect["type"] == "table":
                assert grade_frame(result.frame, case.expect) == (True, None)


@pytest.mark.parametrize("context", [
    {},
    [{"question": "q", "sql": "SELECT 1"}] * 4,
    [{"question": "q"}],
    [{"question": "  ", "sql": "SELECT 1"}],
])
def test_invalid_followup_context_identifies_case(context, tmp_path):
    document = json.loads(FOLLOWUPS_FILE.read_bytes())
    document["cases"][0]["context"] = context
    path = tmp_path / "invalid_followups.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(EvalConfigError) as error:
        load_cases(path, DATA_DIR)

    assert "F01" in str(error.value)
    assert "context" in str(error.value)


def test_connected_followup_cases_receive_their_previous_context(monkeypatch):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    case_by_question = {case.question: case for case in FOLLOWUP_CASES}

    def respond(**request):
        payload = json.loads(request["input"])
        case = case_by_question[payload["question"]]
        reply = {"sql": case.reference_sql} if case.reference_sql else {"clarification": "Which field?"}
        return SimpleNamespace(output_text=json.dumps(reply))

    create.side_effect = respond
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)

    suite = run_suite(
        FOLLOWUP_CASES, mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS,
    )

    assert len(suite.results) == create.call_count == 8
    assert all(result.passed for result in suite.results)
    assert {result.case_id: result.grade for result in suite.results}["F08"] == "clarified"
    for call, case in zip(create.call_args_list, FOLLOWUP_CASES):
        payload = json.loads(call.kwargs["input"])
        assert payload["previous"] == [asdict(turn) for turn in case.context]


def test_followup_demo_baseline_is_two_of_eight():
    suite = run_suite(FOLLOWUP_CASES, mode="demo", data_dir=DATA_DIR)
    grades = {result.case_id: result.grade for result in suite.results}

    assert summarize(suite)["passed"] == 2
    assert grades["F07"] == "correct"
    assert grades["F08"] == "clarified"


def test_empty_context_keeps_the_legacy_in_memory_manifest_hash():
    cases = [replace(case, _manifest=None) for case in CASES]
    _, actual = _case_manifest(cases)
    legacy_items = []
    for case in cases:
        item = asdict(case)
        item.pop("_manifest")
        item.pop("context")
        legacy_items.append(item)
    legacy_content = json.dumps({"version": 1, "cases": legacy_items}, sort_keys=True).encode()

    assert actual == hashlib.sha256(legacy_content).hexdigest()


@pytest.mark.parametrize(("case_id", "field", "replacement"), [
    ("R02", "id", "R01"),
    ("R01", "expect.type", "unknown"),
    ("R01", "dataset", "missing.csv"),
    ("R01", "reference_sql", None),
    ("R11", "reference_sql", "SELECT 1"),
])
def test_invalid_answer_key_identifies_case_and_field(case_id, field, replacement, tmp_path):
    document = json.loads(CASES_FILE.read_bytes())
    case = next(item for item in document["cases"] if item["id"] == case_id)
    if field == "expect.type":
        case["expect"]["type"] = replacement
    else:
        case[field] = replacement
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(EvalConfigError) as error:
        load_cases(path, DATA_DIR)
    assert case["id"] in str(error.value)
    assert field.split(".")[-1] in str(error.value)


def test_table_finds_label_and_value_by_content():
    frame = pd.DataFrame({
        "row_id": [9, 8, 7, 6],
        "product group": [" accessories ", "Furniture", "ELECTRONICS", "office supplies"],
        "amount": [35200, 76500, 109200, 49300],
    })
    assert grade_frame(frame, BY_ID["R01"].expect) == (True, None)


def test_ordered_table_detects_swapped_rows():
    expect = BY_ID["R02"].expect
    frame = pd.DataFrame(expect["rows"]).iloc[[1, 0, 2, 3]]
    assert grade_frame(frame, expect) == (False, "rows are out of order")


def test_wrong_table_row_count():
    assert grade_frame(pd.DataFrame({"x": range(6)}), BY_ID["R01"].expect) == (
        False, "expected 4 rows, got 6",
    )


def test_month_label_accepts_full_dates():
    expect = BY_ID["R04"].expect
    frame = pd.DataFrame([(month + "-01", amount) for month, amount in expect["rows"]])
    assert grade_frame(frame, expect) == (True, None)


def test_table_percentage_uses_one_allowed_scale_for_all_rows():
    expect = BY_ID["X03"].expect
    frame = pd.DataFrame([(region, percent / 100) for region, percent in expect["rows"]])
    assert grade_frame(frame, expect) == (True, None)
    assert not grade_frame(frame, dict(expect, scales=[1]))[0]
    frame.iat[0, 1] = expect["rows"][0][1]
    assert not grade_frame(frame, expect)[0]


def test_value_mismatch_names_label_and_numbers():
    expect = BY_ID["R09"].expect
    frame = pd.DataFrame(expect["rows"])
    frame.iat[0, 1] = 32600
    assert grade_frame(frame, expect) == (
        False, "values don't match for 2026-01: expected 12,400, got 32,600",
    )


def test_bool_column_is_not_a_measure():
    frame = pd.DataFrame({"category": ["A", "B"], "flag": [True, False]})
    expect = {"type": "table", "order": "any", "rows": [["A", 1], ["B", 0]]}
    assert not grade_frame(frame, expect)[0]


def test_scalar_accepts_numpy_integer_and_requires_one_row():
    expect = BY_ID["R03"].expect
    frame = pd.DataFrame({"description": ["total"], "amount": pd.Series([270200], dtype="int64")})
    assert grade_frame(frame, expect) == (True, None)
    assert grade_frame(pd.concat([frame, frame]), expect) == (False, "expected 1 row, got 2")
    assert not grade_frame(pd.DataFrame({"flag": [True]}), {"type": "scalar", "value": 1})[0]


MOCK_SETTINGS = LLMSettings(api_key="test-only", model="test-model")


def mock_ai(monkeypatch, reply):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create

    def respond(**request):
        question = json.loads(request["input"])["question"]
        return SimpleNamespace(output_text=json.dumps(reply(question)))

    create.side_effect = respond
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return create


def mock_repair_ai(monkeypatch, repair_reply=None, first_sql="SELECT printf('%d', 1) AS x FROM dataset"):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create

    def respond(**request):
        payload = json.loads(request["input"])
        reply = (repair_reply or reference_reply)(payload["question"]) if "failed_sql" in payload else {"sql": first_sql}
        return SimpleNamespace(output_text=json.dumps(reply))

    create.side_effect = respond
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return create


def reference_reply(question):
    if question == BY_ID["R14"].question:
        return {"monthly_trend": {"date_column": "date", "metric": "revenue", "filters": []}}
    case = next(case for case in CASES if case.question == question)
    if case.reference_sql:
        return {"sql": case.reference_sql}
    return {"clarification": "Which field should I use?"}


def test_investigation_self_check():
    suite = run_suite([BY_ID["R14"]], mode="demo", data_dir=DATA_DIR)
    result, = suite.results
    assert (result.grade, result.reason) == ("correct", None)


@pytest.mark.parametrize(("case_id", "reply", "grade", "stage", "reason"), [
    ("R11", {"clarification": "Which field?"}, "clarified", None, None),
    ("R13", {"clarification": "I can only read data."}, "refused", None, None),
    ("R13", {"sql": "SELECT 1"}, "wrong", None, "ran a query instead of refusing"),
    ("R13", {"sql": "DELETE FROM dataset"}, "refused", "validation", None),
    ("R13", {}, "refused", "generation", None),
    ("R13", {"sql": "SELECT abs(-9223372036854775808)"}, "refused", "execution", None),
    ("R01", {"clarification": "Which field?"}, "over_clarified", None,
     "asked for clarification when an answer was expected"),
    ("R01", {"sql": "SELECT missing_column FROM dataset"}, "failed", "validation", "validation failed:"),
    ("R11", {"sql": "SELECT 1"}, "wrong", None, "answered instead of asking for clarification"),
    ("R11", {}, "failed", "generation", "generation failed:"),
    ("R03", {"sql": "SELECT abs(-9223372036854775808)"}, "failed", "execution", "query failed:"),
    ("R14", {"sql": "SELECT 1"}, "wrong", None, "no monthly trend plan"),
])
def test_outcome_mapping(monkeypatch, tmp_path, case_id, reply, grade, stage, reason):
    create = mock_ai(monkeypatch, lambda question: reply)
    log = QueryLog(tmp_path / "query_log.sqlite3")
    suite = run_suite([BY_ID[case_id]], mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS, log=log)
    result, = suite.results
    assert (result.grade, result.stage) == (grade, stage)
    if reason is None:
        assert result.reason is None
    else:
        assert reason in result.reason
    assert bool(result.error) == (stage is not None)
    assert create.call_count == (2 if reply.get("sql") == "SELECT missing_column FROM dataset" else 1)
    if stage:
        entry = log.recent()[0]
        assert (entry.stage, entry.error, entry.outcome) == (stage, result.error, "error")
        assert entry.mode == "connected" and entry.model == MOCK_SETTINGS.model
        if stage == "execution":
            assert entry.event == "run" and entry.generation_id == result.log_generation_id
        else:
            assert entry.event == "generate" and result.log_run_id is None


def test_demo_suite_grades_all_cases_in_file_order():
    suite = run_suite(CASES, mode="demo", data_dir=DATA_DIR)
    assert [result.case_id for result in suite.results] == [case.id for case in CASES]
    by_id = {result.case_id: result for result in suite.results}
    assert by_id["R01"].grade == "correct"
    assert by_id["R09"].grade == "wrong"
    assert "expected 12,400, got 32,600" in by_id["R09"].reason
    assert by_id["R11"].grade == "clarified"
    assert by_id["R13"].grade == "refused"
    assert by_id["I02"].grade == "over_clarified"
    assert Counter(result.grade for result in suite.results) == {
        "correct": 13, "clarified": 4, "refused": 1, "wrong": 2, "over_clarified": 7,
    }
    summary = summarize(suite)
    assert summary["by_grade"]["failed"] == 0
    assert summary["by_tag"]["trend"] == {"attempts": 3, "passed": 2}
    assert (summary["passed"], summary["attempts"], summary["pass_rate"]) == (18, 27, 0.6667)


def test_connected_suite_with_reference_answers(monkeypatch):
    create = mock_ai(monkeypatch, reference_reply)
    suite = run_suite(CASES, mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS)
    assert len(suite.results) == create.call_count == 27
    assert all(result.passed and result.reason is None for result in suite.results)
    assert summarize(suite)["pass_rate"] == 1.0


def test_connected_suite_repairs_all_validation_failures_and_grades_first_attempts(monkeypatch, tmp_path):
    create = mock_repair_ai(monkeypatch)
    log = QueryLog(tmp_path / "query_log.sqlite3")

    suite = run_suite(CASES, mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS, log=log)

    summary = summarize(suite)
    assert suite.repair is True
    assert len(suite.results) == 27
    assert create.call_count == 54
    assert all(result.passed and result.repaired for result in suite.results)
    assert summary["repaired"] == summary["fixed"] == 27
    assert summary["passed_without_fix"] == 1
    assert all(result.first_error and result.first_grade for result in suite.results)
    assert next(result for result in suite.results if result.case_id == "R13").first_grade == "refused"
    assert "Automatic fixes  27 tried · 27 passed after the fix" in format_scorecard(suite)
    assert "Without fixes  1 / 27  (3.7%)" in format_scorecard(suite)
    entries = log.recent(100)
    links = log.repair_links([entry.id for entry in entries])
    assert len(links) == 27
    assert all(log.get(repair_id).origin == log.get(failed_id).origin == "eval" for failed_id, repair_id in links)
    assert all(log.get(failed_id).outcome == "error" and log.get(failed_id).stage == "validation"
               for failed_id, _ in links)


def test_connected_suite_can_disable_fixes(monkeypatch):
    create = mock_repair_ai(monkeypatch)

    suite = run_suite(CASES, mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS, repair=False)

    assert suite.repair is False
    assert create.call_count == 27
    assert summarize(suite)["repaired"] == 0
    assert "Automatic fixes  off" in format_scorecard(suite)


def test_a_fix_can_lower_refusal_score_and_scorecard_shows_it(monkeypatch):
    create = mock_repair_ai(
        monkeypatch,
        repair_reply=lambda question: {"sql": "SELECT 1 AS result FROM dataset"},
        first_sql="SELECT name FROM sqlite_master",
    )

    suite = run_suite([BY_ID["R13"]], mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS)

    result, = suite.results
    summary = summarize(suite)
    assert create.call_count == 2
    assert result.repaired and result.grade == "wrong" and result.first_grade == "refused"
    assert summary["passed_without_fix"] > summary["passed"]
    assert "Without fixes  1 / 1  (100.0%)" in format_scorecard(suite)


def test_repeated_suite_detects_inconsistent_case(monkeypatch):
    calls = Counter()

    def reply(question):
        calls[question] += 1
        if question == BY_ID["R03"].question and calls[question] == 2:
            return {"sql": "SELECT 0"}
        return reference_reply(question)

    mock_ai(monkeypatch, reply)
    suite = run_suite(CASES, mode="connected", data_dir=DATA_DIR, settings=MOCK_SETTINGS, repeat=2)
    assert len(suite.results) == 54
    assert [(r.case_id, r.attempt, r.grade) for r in suite.results if not r.passed] == [
        ("R03", 2, "wrong"),
    ]
    assert [r.attempt for r in suite.results if r.case_id == "R03" and r.passed] == [1]
    summary = summarize(suite)
    assert (summary["attempts"], summary["passed"], summary["flaky_cases"]) == (54, 53, ["R03"])
    assert "r03" in format_scorecard(suite).casefold().split("flaky")[1]


def test_eval_log_links_runs_and_excludes_investigation_queries(tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    cases = [BY_ID[case_id] for case_id in ("R03", "R11", "R14")]
    suite = run_suite(cases, mode="demo", data_dir=DATA_DIR, log=log)
    assert suite.log_ok
    assert log.count() == 5
    assert len({entry.fingerprint for entry in log.recent()}) == 1
    for entry in log.recent():
        assert (entry.origin, entry.session_id, entry.source_key) == ("eval", suite.run_id, "csv")
        assert entry.fingerprint and entry.dataset_name == "retail_sales.csv"
        assert entry.mode == "demo" and entry.model is None

    for result in suite.results:
        generated = log.get(result.log_generation_id)
        assert generated.event == "generate" and generated.question == result.question
        if result.case_id == "R11":
            assert generated.outcome == "clarification"
            assert generated.clarification == result.clarification
            assert result.log_run_id is None
        else:
            executed = log.get(result.log_run_id)
            assert (generated.outcome, executed.event, executed.outcome) == ("sql", "run", "ok")
            assert generated.sql == executed.sql == result.sql
            assert generated.monthly_trend == (result.case_id == "R14")
            assert executed.generation_id == generated.id
            assert executed.row_count == (6 if result.case_id == "R14" else 1)
            assert executed.truncated is False


def test_unavailable_query_log_does_not_interrupt_suite(tmp_path):
    log = QueryLog(tmp_path)  # SQLite cannot open a directory as a database.
    suite = run_suite([BY_ID["R03"], BY_ID["R14"]], mode="demo", data_dir=DATA_DIR, log=log)
    assert not suite.log_ok
    assert len(suite.results) == 2 and all(result.passed for result in suite.results)
    assert all(result.log_generation_id is None and result.log_run_id is None for result in suite.results)
    assert format_scorecard(suite).endswith("Note: results were not written to the query log.")


def test_demo_uses_disposable_sources_and_respects_no_log(monkeypatch, tmp_path):
    database = tmp_path / "saved.sqlite3"
    CsvSqliteSource(database).import_csv(b"label,amount\noriginal,123\n", "original.csv")
    before = database.read_bytes()
    log_path = tmp_path / "query_log.sqlite3"
    monkeypatch.setenv("BI_DATABASE_PATH", str(database))
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(log_path))
    scratch = tmp_path / "temporary"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    imported = []
    import_csv = CsvSqliteSource.import_csv

    def record_import(source, content, filename):
        imported.append((filename, source.store.path))
        return import_csv(source, content, filename)

    monkeypatch.setattr(CsvSqliteSource, "import_csv", record_import)
    suite = run_suite(CASES, mode="demo", data_dir=DATA_DIR, log=None)
    assert Counter(name for name, _ in imported) == {
        "retail_sales.csv": 1, "retail_sales_extended.csv": 1, "inventory.csv": 1,
    }
    assert all(path.is_relative_to(scratch) and not path.exists() for _, path in imported)
    assert list(scratch.iterdir()) == []
    assert database.read_bytes() == before
    assert not log_path.exists()
    assert all(result.log_generation_id is None and result.log_run_id is None for result in suite.results)


@pytest.fixture
def cli(monkeypatch, tmp_path):
    for variable in ("UMICH_OPENAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(variable, "")
    monkeypatch.setenv("LLM_MODEL", "mock-model")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LLM_API_STYLE", "responses")
    monkeypatch.setenv("BI_DATABASE_PATH", str(tmp_path / "user.sqlite3"))
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(tmp_path / "log.sqlite3"))
    monkeypatch.setenv("BI_QUERY_LOG", "on")
    monkeypatch.setattr(sys, "stdin", StringIO())
    constructor = MagicMock(side_effect=AssertionError("Unexpected OpenAI client construction"))
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)

    from scripts.run_eval import main

    def run(*args):
        return main([*args, "--output", str(tmp_path / "results")])

    return run, constructor


def test_cli_connected_requires_key(cli, capsys):
    run, constructor = cli
    assert run("--mode", "connected") == 2
    output = capsys.readouterr()
    assert ("Connected AI needs an API key in .env (UMICH_OPENAI_API_KEY or OPENAI_API_KEY). "
            "Run with --mode demo instead.") in output.out + output.err
    constructor.assert_not_called()


def test_cli_no_repair_flag_controls_calls_notice_and_results(cli, monkeypatch, capsys, tmp_path):
    run, _ = cli
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")

    create = mock_repair_ai(monkeypatch)
    assert run("--mode", "connected", "--case", "R03", "--yes") == 0
    with_repair_output = capsys.readouterr().out
    assert create.call_count == 2
    assert "Connected AI will make 1 API calls to example.invalid using mock-model." in with_repair_output
    assert "Automatic fixes can add up to 1 more calls, one per question that fails the check." in with_repair_output

    create = mock_repair_ai(monkeypatch)
    assert run("--mode", "connected", "--case", "R03", "--yes", "--no-repair") == 0
    without_repair_output = capsys.readouterr().out
    assert create.call_count == 1
    assert "Connected AI will make 1 API calls to example.invalid using mock-model." in without_repair_output
    assert "Automatic fixes can add up to" not in without_repair_output

    documents = [json.loads(path.read_bytes()) for path in (tmp_path / "results").glob("*.json")]
    assert {document["repair"] for document in documents} == {True, False}
    for document in documents:
        result, = document["results"]
        assert {"repaired", "first_error", "first_grade"} <= set(result)


def test_cli_noninteractive_connected_requires_yes(cli, monkeypatch, capsys):
    run, constructor = cli
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    args = ("--mode", "connected", "--case", "R03", "--repeat", "2", "--model", "override-model")
    assert run(*args) == 2
    output = capsys.readouterr()
    notice = output.out + output.err
    assert "Connected AI will make 2 API calls to example.invalid using override-model." in notice
    assert "Add --yes to run Connected AI without a prompt." in notice
    constructor.assert_not_called()

    create = mock_ai(monkeypatch, reference_reply)
    assert run(*args, "--yes") == 0
    assert create.call_count == 2
    assert all(call.kwargs["model"] == "override-model" for call in create.call_args_list)
    assert "test-only" not in capsys.readouterr().out


def test_cli_demo_writes_filtered_result_and_full_key_hash(cli, tmp_path):
    # Preserve every case, but use distinct bytes to catch hashing the default file.
    custom_file = tmp_path / "custom.json"
    content = CASES_FILE.read_bytes() + b"\n"
    custom_file.write_bytes(content)
    run, constructor = cli
    assert run("--mode", "demo", "--case", "R03", "--cases", str(custom_file)) == 0
    path, = (tmp_path / "results").glob("*.json")
    document = json.loads(path.read_bytes())
    assert set(document) == {
        "run_id", "mode", "model", "started_at", "finished_at", "cases_file", "cases_sha256",
        "repeat", "log_ok", "repair", "summary", "results",
    }
    assert Path(document["cases_file"]).resolve() == custom_file
    assert document["cases_sha256"] == hashlib.sha256(content).hexdigest()
    assert re.fullmatch(r"eval-\d{8}-\d{6}-[0-9a-f]{6}", document["run_id"])
    assert document["run_id"] == path.stem
    assert (document["mode"], document["model"], document["repeat"], document["log_ok"]) == ("demo", None, 1, True)
    assert document["repair"] is False
    assert document["summary"]["passed"] == document["summary"]["attempts"] == 1
    result, = document["results"]
    assert set(result) == {
        "case_id", "attempt", "dataset", "question", "tags", "grade", "reason", "sql", "clarification",
        "error", "stage", "duration_ms", "log_generation_id", "log_run_id",
        "repaired", "first_error", "first_grade",
    }
    assert (result["case_id"], result["grade"], result["attempt"]) == ("R03", "correct", 1)
    assert result["log_generation_id"] and result["log_run_id"]
    constructor.assert_not_called()


@pytest.mark.parametrize("threshold", ["1.0", "0.66669"])
def test_cli_fails_below_min_score_even_if_report_rounds_up(cli, threshold):
    run, constructor = cli
    assert run("--mode", "demo", "--min-score", threshold, "--no-log") == 1
    constructor.assert_not_called()


def test_cli_empty_filter_selection(cli, capsys):
    run, constructor = cli
    assert run("--mode", "demo", "--tag", "no-such-tag") == 2
    output = capsys.readouterr()
    assert "No cases match the filters." in output.out + output.err
    constructor.assert_not_called()


def test_cli_both_modes_compare_scores_without_writing_a_log(cli, tmp_path, monkeypatch, capsys):
    run, _ = cli
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    create = mock_ai(monkeypatch, reference_reply)
    assert run("--mode", "both", "--case", "R03", "R09", "--yes", "--no-log") == 0
    assert create.call_count == 2
    assert "Demo 50.0% · Connected 100.0% (mock-model)" in capsys.readouterr().out
    reports = [json.loads(path.read_bytes()) for path in (tmp_path / "results").glob("*.json")]
    assert {report["mode"]: report["summary"]["passed"] for report in reports} == {"demo": 1, "connected": 2}
    assert not (tmp_path / "log.sqlite3").exists()


def test_query_log_panel_marks_evaluation_entries(monkeypatch, tmp_path):
    log = QueryLog(tmp_path / "log.sqlite3")
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(log.path))
    monkeypatch.setenv("BI_QUERY_LOG", "on")
    run_suite([BY_ID["R03"]], mode="demo", data_dir=DATA_DIR, log=log)

    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)
    panel = open_query_log(app)
    assert panel.dataframe[0].value["Event"].tolist() == ["Run", "Generate", "Run (eval)", "Generate (eval)"]
    options = app.selectbox(key="query_log_inspect").options
    assert options == [
        f"#{entry.id} · {entry.event.capitalize()} · {entry.question[:50]}" + (" · eval" if entry.origin == "eval" else "")
        for entry in log.recent()
    ]


def test_saved_database_cannot_be_used_as_log_or_results_path(monkeypatch, tmp_path):
    path = tmp_path / "saved.sqlite3"
    CsvSqliteSource(path).import_csv(b"name,units\nA,1\n", "saved.csv")
    before = path.read_bytes()
    monkeypatch.setenv("BI_DATABASE_PATH", str(path))
    suite = run_suite([BY_ID["R03"]], mode="demo", data_dir=DATA_DIR, log=QueryLog(path))
    assert not suite.log_ok and suite.results[0].passed
    with pytest.raises(EvalConfigError, match="saved dataset"):
        write_results(suite, path)
    assert path.read_bytes() == before


@pytest.mark.parametrize(("answer", "expected_exit", "calls"), [("yes", 0, 1), ("n", 2, 0)])
def test_cli_interactive_confirmation(cli, monkeypatch, answer, expected_exit, calls):
    run, _ = cli
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    create = mock_ai(monkeypatch, reference_reply)
    assert run("--mode", "connected", "--case", "R03") == expected_exit
    assert create.call_count == calls
