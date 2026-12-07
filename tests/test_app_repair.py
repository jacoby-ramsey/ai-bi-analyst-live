import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from streamlit.testing.v1 import AppTest

from bi_analyst.query_log import QueryLog
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.storage import QueryError
from test_app import start_app
from test_app_postgres import choose_postgres, start_postgres_app


ROOT = Path(__file__).resolve().parents[1]


QUESTION = "What is the total revenue?"
FIRST_SQL = "SELECT printf('%d', SUM(\"revenue\")) FROM dataset"
FIXED_SQL = 'SELECT SUM("revenue") AS total_revenue FROM dataset'
FIRST_ERROR = "This query is not allowed. Read only the active dataset using standard analysis functions."


def mock_replies(monkeypatch, *replies):
    constructor = MagicMock()
    client = constructor.return_value.__enter__.return_value
    client.responses.create.side_effect = [
        SimpleNamespace(output_text=json.dumps(reply)) for reply in replies
    ]
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return client.responses.create


def connected_app(monkeypatch, tmp_path, *replies, logging=True):
    monkeypatch.setenv("OPENAI_API_KEY", "mocked-test-credential")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", "")
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1")
    monkeypatch.setenv("BI_QUERY_LOG", "on" if logging else "off")
    log_path = tmp_path / "query_log.sqlite3"
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(log_path))
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.radio(key="mode").set_value("Connected AI").run()
    create = mock_replies(monkeypatch, *replies)
    app.text_area(key="question").input(QUESTION).run()
    app.button(key="generate").click().run()
    return app, create, log_path


def markdown_values(app):
    return [item.value for item in app.markdown]


def caption_values(app):
    return [item.value for item in app.caption]


def badge_markdown(app, label):
    return any(f" {label}]" in item for item in markdown_values(app))


def test_fixed_answer_badge_run_and_linked_log(monkeypatch, tmp_path):
    app, create, log_path = connected_app(
        monkeypatch, tmp_path, {"sql": FIRST_SQL}, {"sql": FIXED_SQL},
    )

    assert not app.exception
    assert badge_markdown(app, "Fixed automatically")
    assert app.code[0].value == FIXED_SQL
    assert "Generated with gpt-4.1 · Schema, question and one automatic fix" in caption_values(app)
    assert any("AI corrected it once" in value for value in caption_values(app))
    assert create.call_count == 2

    log = QueryLog(log_path)
    repaired, failed = log.recent()
    assert (failed.event, failed.outcome, failed.stage, failed.sql) == ("generate", "error", "validation", FIRST_SQL)
    assert (repaired.event, repaired.outcome, repaired.sql) == ("generate", "sql", FIXED_SQL)
    assert log.repair_links([failed.id, repaired.id]) == [(failed.id, repaired.id)]

    app.button(key="run_query").click().run()
    assert not app.exception
    assert badge_markdown(app, "Verified")
    answer = next(item for item in app.expander if item.label == "How this was answered")
    assert "**Automatic fix**" in [item.value for item in answer.markdown]
    assert any(FIRST_ERROR in value for value in [item.value for item in answer.caption])


def test_failed_fix_displays_second_error_and_disables_run(monkeypatch, tmp_path):
    app, _, _ = connected_app(
        monkeypatch, tmp_path,
        {"sql": FIRST_SQL}, {"sql": "SELECT printf('%d', 2) FROM dataset"},
        logging=False,
    )

    assert not app.exception
    assert FIRST_ERROR in [item.value for item in app.error]
    assert any("tried one automatic fix" in value and FIRST_ERROR in value for value in caption_values(app))
    assert not app.code
    assert app.button(key="run_query").disabled


def test_fix_can_return_a_clarification(monkeypatch, tmp_path):
    app, _, _ = connected_app(
        monkeypatch, tmp_path,
        {"sql": FIRST_SQL}, {"clarification": "Would revenue by region help instead?"},
        logging=False,
    )

    assert not app.exception
    assert "Would revenue by region help instead?" in [item.value for item in app.info]
    assert any("so the AI asked this instead" in value and FIRST_ERROR in value for value in caption_values(app))


def test_changing_the_question_clears_the_automatic_fix_note(monkeypatch, tmp_path):
    app, _, _ = connected_app(
        monkeypatch, tmp_path, {"sql": FIRST_SQL}, {"sql": FIXED_SQL}, logging=False,
    )
    assert badge_markdown(app, "Fixed automatically")

    app.text_area(key="question").input("What is total revenue by region?").run()

    assert not badge_markdown(app, "Fixed automatically")
    assert not any("automatic fix" in value.lower() or "corrected it once" in value for value in caption_values(app))
    assert app.button(key="run_query").disabled


def test_fix_works_with_logging_disabled_without_creating_a_log(monkeypatch, tmp_path):
    app, _, log_path = connected_app(
        monkeypatch, tmp_path, {"sql": FIRST_SQL}, {"sql": FIXED_SQL}, logging=False,
    )

    assert not app.exception
    assert badge_markdown(app, "Fixed automatically")
    assert not log_path.exists()


def test_query_log_panel_labels_and_inspects_the_repair_link(monkeypatch, tmp_path):
    app, _, log_path = connected_app(
        monkeypatch, tmp_path, {"sql": FIRST_SQL}, {"sql": FIXED_SQL}, logging=True,
    )
    log = QueryLog(log_path)
    repaired, failed = log.recent()
    app.session_state["query_log_panel"] = True
    app.run()

    assert not app.exception
    panel = next(item for item in app.expander if item.label.startswith("Query log"))
    assert panel.dataframe[0].value["Event"].tolist() == ["Generate (fix)", "Generate"]
    app.selectbox(key="query_log_inspect").select(repaired.id).run()
    panel = next(item for item in app.expander if item.label.startswith("Query log"))
    assert f"Automatic fix of generation #{failed.id}" in [item.value for item in panel.caption]
    app.selectbox(key="query_log_inspect").select(failed.id).run()
    panel = next(item for item in app.expander if item.label.startswith("Query log"))
    assert f"Fixed automatically in generation #{repaired.id}" in [item.value for item in panel.caption]


def test_postgres_detail_is_sent_to_ai_but_not_shown_or_logged(monkeypatch, tmp_path):
    from test_app_postgres import FakePostgresSource

    monkeypatch.setenv("LLM_MODEL", "gpt-4.1")
    label = "Repair fake Postgres"
    app = choose_postgres(
        start_postgres_app(monkeypatch, tmp_path, label, api_key="mocked-test-credential", logging=True),
        label,
    )
    detail = 'column oi.revenu does not exist Hint: Perhaps you meant to reference the column "oi.revenue".'
    first_sql = "SELECT revenu FROM sales.order_items"
    fixed_sql = "SELECT revenue FROM sales.order_items"

    def validate(self, sql, fingerprint):
        assert fingerprint == self.snapshot().fingerprint
        if sql == first_sql:
            raise QueryError("The database could not find a referenced table or column.", detail=detail)
        assert sql == fixed_sql
        return ("sales.order_items",)

    monkeypatch.setattr(FakePostgresSource, "validate", validate)
    create = mock_replies(monkeypatch, {"sql": first_sql}, {"sql": fixed_sql})
    app.text_area(key="question").input("What is revenue?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert badge_markdown(app, "Fixed automatically")
    repair_payload = json.loads(create.call_args_list[1].kwargs["input"])
    assert detail in repair_payload["error"]
    visible = "\n".join(
        [item.value for collection in (app.markdown, app.caption, app.text, app.error, app.warning, app.info)
         for item in collection]
        + [item.value for item in app.code]
    )
    assert detail not in visible
    log = QueryLog(tmp_path / "query_log.sqlite3")
    assert all(detail not in str(entry) for entry in log.recent())


def test_connected_profit_trend_shows_results_without_investigation_button(monkeypatch, tmp_path):
    database = tmp_path / "ui.sqlite3"
    extended = ROOT / "sample_data" / "retail_sales_extended.csv"
    CsvSqliteSource(database).import_csv(extended.read_bytes(), extended.name)
    monkeypatch.setenv("BI_DATABASE_PATH", str(database))
    monkeypatch.setenv("OPENAI_API_KEY", "mocked-test-credential")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", "")
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1")
    monkeypatch.setenv("BI_QUERY_LOG", "off")
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(tmp_path / "query_log.sqlite3"))
    app = AppTest.from_file(ROOT / "app.py", default_timeout=30).run()
    app.radio(key="mode").set_value("Connected AI").run()
    mock_replies(monkeypatch, {"monthly_trend": {
        "date_column": "date", "metric": "profit", "filters": [],
    }})
    app.text_area(key="question").input("How did total profit change by month?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert app.session_state["generated_trend"] is None
    assert app.session_state["generated_sql"]
    app.button(key="run_query").click().run()

    assert not app.exception
    result = app.session_state["query_result"]
    assert result.frame["month"].tolist() == [f"2026-{month:02d}" for month in range(1, 7)]
    assert not any(button.key == "investigation_open_button" for button in app.button)
    assert any("Results" in item.value for item in app.markdown)
