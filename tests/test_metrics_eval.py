import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from bi_analyst.evaluation import (
    grade_frame,
    load_cases,
    run_suite,
    summarize,
)
from bi_analyst.generation import LLMSettings
from bi_analyst.metrics import load_catalog
from bi_analyst.sources.csv_source import CsvSqliteSource


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "sample_data"
METRIC_CASES = load_cases(ROOT / "evals" / "metrics.json", DATA)
MAIN_CASES = load_cases(ROOT / "evals" / "cases.json", DATA)
FOLLOWUP_CASES = load_cases(ROOT / "evals" / "followups.json", DATA)


def test_metric_reference_sql_matches_answer_keys_and_row_averages_fail(tmp_path):
    source = CsvSqliteSource(tmp_path / "reference.sqlite3")
    for case in METRIC_CASES:
        source.import_csv((DATA / case.dataset).read_bytes(), case.dataset)
        if case.reference_sql is None:
            assert case.expect["type"] == "clarify"
            continue
        snapshot = source.snapshot()
        frame = source.run(case.reference_sql, snapshot.fingerprint).frame
        assert grade_frame(frame, case.expect) == (True, None), case.id

    row_average_sql = {
        "M01": 'SELECT "sales_channel", AVG("profit" * 100.0 / "revenue") AS margin '
               'FROM dataset GROUP BY "sales_channel"',
        "M02": 'SELECT "category", AVG("unit_price") AS price FROM dataset GROUP BY "category"',
        "M05": 'SELECT "sales_channel", AVG("discount_pct") AS discount '
               'FROM dataset GROUP BY "sales_channel"',
    }
    by_id = {case.id: case for case in METRIC_CASES}
    for case_id, sql in row_average_sql.items():
        case = by_id[case_id]
        source.import_csv((DATA / case.dataset).read_bytes(), case.dataset)
        frame = source.run(sql, source.snapshot().fingerprint).frame
        assert not grade_frame(frame, case.expect)[0], case_id


def test_demo_scores_with_and_without_catalog():
    main_with = run_suite(MAIN_CASES, mode="demo", data_dir=DATA)
    metrics_with = run_suite(METRIC_CASES, mode="demo", data_dir=DATA)
    followups = run_suite(FOLLOWUP_CASES, mode="demo", data_dir=DATA)
    assert summarize(main_with)["passed"] == 21
    assert summarize(main_with)["attempts"] == 27
    assert summarize(metrics_with)["passed"] == 8
    assert summarize(metrics_with)["attempts"] == 8
    assert summarize(followups)["passed"] == 2
    assert summarize(followups)["attempts"] == 8
    grades = {result.case_id: result.grade for result in main_with.results}
    assert {case_id: grades[case_id] for case_id in ("X03", "I02", "X06")} == {
        "X03": "correct", "I02": "correct", "X06": "correct",
    }

    main_without = run_suite(MAIN_CASES, mode="demo", data_dir=DATA, metric_catalog=None)
    metrics_without = run_suite(METRIC_CASES, mode="demo", data_dir=DATA, metric_catalog=None)
    assert summarize(main_without)["passed"] == 18
    assert summarize(main_without)["attempts"] == 27
    assert summarize(metrics_without)["passed"] == 2
    assert summarize(metrics_without)["attempts"] == 8
    metric_grades = {result.case_id: result.grade for result in metrics_without.results}
    assert {case_id: metric_grades[case_id] for case_id in ("M01", "M04", "M05", "M02", "M03", "M06")} == {
        "M01": "wrong", "M04": "wrong", "M05": "wrong",
        "M02": "over_clarified", "M03": "over_clarified", "M06": "over_clarified",
    }


def test_connected_metric_cases_send_matching_definitions_and_grade(monkeypatch):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    by_question = {case.question: case for case in METRIC_CASES}
    id_by_case = {
        "M01": "profit_margin", "M02": "average_price", "M03": "average_price",
        "M04": "profit_margin", "M05": "average_discount", "M06": "inventory_value",
        "M07": "profit_margin", "M08": "average_order_value",
    }

    def respond(**request):
        payload = json.loads(request["input"])
        case = by_question[payload["question"]]
        if case.reference_sql is None:
            reply = {"clarification": "The required fields are not in this data."}
        else:
            reply = {"sql": case.reference_sql, "metrics": [id_by_case[case.id]]}
        return SimpleNamespace(output_text=json.dumps(reply))

    create.side_effect = respond
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    suite = run_suite(
        METRIC_CASES, mode="connected", data_dir=DATA,
        settings=LLMSettings(api_key="test-only"), metric_catalog=load_catalog(),
    )
    assert len(suite.results) == create.call_count == 8
    assert summarize(suite)["passed"] == 8
    for call, case in zip(create.call_args_list, METRIC_CASES):
        payload = json.loads(call.kwargs["input"])
        metric = payload["metrics"][0]
        assert metric["id"] == id_by_case[case.id]
        assert metric["available"] is (case.reference_sql is not None)


def test_cli_no_metrics_and_invalid_catalog(monkeypatch, tmp_path, capsys):
    from scripts import run_eval

    broken = tmp_path / "bad_metrics.json"
    broken.write_text("not json", encoding="utf-8")
    monkeypatch.setenv("BI_METRICS_PATH", str(broken))
    output = tmp_path / "results"
    assert run_eval.main([
        "--mode", "demo", "--no-log", "--cases", "evals/metrics.json", "--case", "M01",
        "--output", str(output),
    ]) == 2
    assert "Cannot read metrics catalog" in capsys.readouterr().out

    passed_catalog_values = []
    original_run_suite = run_eval.run_suite

    def capture_catalog(*args, **kwargs):
        passed_catalog_values.append(kwargs.get("metric_catalog"))
        return original_run_suite(*args, **kwargs)

    monkeypatch.setattr(run_eval, "run_suite", capture_catalog)
    assert run_eval.main([
        "--mode", "demo", "--no-log", "--no-metrics", "--cases", "evals/metrics.json", "--case", "M01",
        "--output", str(output),
    ]) == 0
    captured = capsys.readouterr().out
    assert "Metrics catalog: off" in captured
    assert passed_catalog_values == [None]

