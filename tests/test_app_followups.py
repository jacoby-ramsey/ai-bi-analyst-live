import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from streamlit.testing.v1 import AppTest

from bi_analyst.evaluation import grade_frame, load_cases
from bi_analyst.generation import FOLLOWUP_INSTRUCTIONS, POSTGRES_PROMPT
from bi_analyst.sources import CsvSqliteSource
from test_app import start_app
from test_app_postgres import FakePostgresSource, choose_postgres, start_postgres_app


ROOT = Path(__file__).resolve().parents[1]
R09 = next(case for case in load_cases(ROOT / "evals" / "cases.json", ROOT / "sample_data") if case.id == "R09")
BASE_QUESTION = "What is total revenue by category?"
FOLLOWUP_QUESTION = "Now only for the West region"
BASE_SQL = (
    'SELECT "category", SUM("revenue") AS total_revenue FROM dataset '
    'GROUP BY "category" ORDER BY total_revenue DESC'
)
WEST_CATEGORY_SQL = (
    'SELECT "category", SUM("revenue") AS total_revenue FROM dataset '
    'WHERE "region" = \'West\' GROUP BY "category" ORDER BY total_revenue DESC'
)


def mock_replies(monkeypatch, *replies):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    create.side_effect = [SimpleNamespace(output_text=json.dumps(reply)) for reply in replies]
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return create


def mock_responder(monkeypatch, responder):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    create.side_effect = lambda **request: SimpleNamespace(
        output_text=json.dumps(responder(json.loads(request["input"])))
    )
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return create


def start_connected_csv(monkeypatch, tmp_path, *, dataset="retail_sales.csv", logging="off"):
    database = tmp_path / "ui.sqlite3"
    monkeypatch.setenv("BI_DATABASE_PATH", str(database))
    monkeypatch.setenv("OPENAI_API_KEY", "mocked-test-credential")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", "")
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1")
    monkeypatch.setenv("BI_QUERY_LOG", logging)
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(tmp_path / "query_log.sqlite3"))
    monkeypatch.setenv("BI_CONFIRMED_ANSWERS_PATH", str(tmp_path / "confirmed_answers.json"))
    if dataset != "retail_sales.csv":
        source = CsvSqliteSource(database)
        path = ROOT / "sample_data" / dataset
        source.import_csv(path.read_bytes(), dataset)
    app = start_app(monkeypatch, tmp_path)
    if dataset == "retail_sales.csv":
        app.button(key="load_sample").click().run()
    app.radio(key="mode").set_value("Connected AI").run()
    return app


def run_question(app, question):
    app.text_area(key="question").input(question).run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    assert not app.exception


def badge_markdown(app, label):
    return any(f" {label}]" in item.value for item in app.markdown)


def test_followup_sends_reviewed_sql_and_shows_answer_trail(monkeypatch, tmp_path):
    create = mock_replies(
        monkeypatch, {"sql": BASE_SQL}, {"sql": WEST_CATEGORY_SQL},
    )
    app = start_connected_csv(monkeypatch, tmp_path)

    run_question(app, BASE_QUESTION)
    assert app.button(key="followup_clear").label == BASE_QUESTION
    app.text_area(key="question").input(FOLLOWUP_QUESTION).run()
    app.button(key="generate").click().run()

    assert not app.exception
    request = create.call_args_list[1].kwargs
    payload = json.loads(request["input"])
    assert payload["previous"] == [{"question": BASE_QUESTION, "sql": BASE_SQL}]
    assert "Generated with gpt-4.1 · Schema, question and 1 earlier question" in [item.value for item in app.caption]
    app.button(key="run_query").click().run()

    assert not app.exception
    assert any(BASE_QUESTION in item.value and FOLLOWUP_QUESTION in item.value for item in app.caption)
    answer = next(item for item in app.expander if item.label == "How this was answered")
    assert "**Follow-up to**" in [item.value for item in answer.markdown]
    assert BASE_QUESTION in [item.value for item in answer.caption]
    assert "The AI also received the earlier questions and their SQL, no data rows." in [item.value for item in answer.caption]


def test_start_fresh_removes_chip_and_next_request_has_no_previous(monkeypatch, tmp_path):
    create = mock_replies(
        monkeypatch, {"sql": BASE_SQL}, {"sql": 'SELECT SUM("revenue") FROM dataset'},
    )
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)

    app.button(key="followup_clear").click().run()
    assert not any(button.key == "followup_clear" for button in app.button)
    app.text_area(key="question").input("What is total revenue?").run()
    app.button(key="generate").click().run()

    assert "previous" not in json.loads(create.call_args_list[1].kwargs["input"])


def test_suggestion_click_starts_a_fresh_chain(monkeypatch, tmp_path):
    mock_replies(monkeypatch, {"sql": BASE_SQL})
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)

    app.button(key="suggestion_0").click().run()

    assert not any(button.key == "followup_clear" for button in app.button)
    assert "followup_chain" not in app.session_state


def test_switching_to_demo_clears_the_followup_chain(monkeypatch, tmp_path):
    mock_replies(monkeypatch, {"sql": BASE_SQL})
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)

    app.radio(key="mode").set_value("Demo mode").run()

    assert "followup_chain" not in app.session_state
    assert not any(button.key == "followup_clear" for button in app.button)


def test_loading_a_different_sample_clears_the_followup_chain(monkeypatch, tmp_path):
    mock_replies(monkeypatch, {"sql": "SELECT 1 AS result"})
    app = start_connected_csv(monkeypatch, tmp_path, dataset="retail_sales_extended.csv")
    run_question(app, "What is total profit?")
    assert app.button(key="followup_clear")

    app.button(key="load_sample").click().run()

    assert "followup_chain" not in app.session_state
    assert not any(button.key == "followup_clear" for button in app.button)


def test_chain_is_limited_to_three_turns(monkeypatch, tmp_path):
    create = mock_replies(monkeypatch, *[{"sql": BASE_SQL} for _ in range(6)])
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)
    for index in range(1, 5):
        run_question(app, f"Follow-up {index}")

    app.text_area(key="question").input("Follow-up 5").run()
    app.button(key="generate").click().run()
    payload = json.loads(create.call_args_list[5].kwargs["input"])

    assert len(payload["previous"]) == 3
    assert [turn["question"] for turn in payload["previous"]] == ["Follow-up 2", "Follow-up 3", "Follow-up 4"]


def test_followup_clarification_does_not_extend_chain(monkeypatch, tmp_path):
    mock_replies(
        monkeypatch, {"sql": BASE_SQL}, {"clarification": "Which region did you mean?"},
    )
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)
    app.text_area(key="question").input(FOLLOWUP_QUESTION).run()
    app.button(key="generate").click().run()

    assert "Which region did you mean?" in [item.value for item in app.info]
    assert [turn.question for turn in app.session_state["followup_chain"]] == [BASE_QUESTION]
    assert app.button(key="followup_clear")


def test_confirmed_answers_are_keyed_by_the_whole_followup_chain(monkeypatch, tmp_path):
    create = mock_replies(
        monkeypatch,
        {"sql": BASE_SQL},
        {"sql": WEST_CATEGORY_SQL},
        {"sql": 'SELECT "region", SUM("revenue") AS total_revenue FROM dataset GROUP BY "region"'},
        {"sql": 'SELECT "region", SUM("revenue") AS total_revenue FROM dataset WHERE "region" = \'West\' GROUP BY "region"'},
    )
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)
    run_question(app, FOLLOWUP_QUESTION)
    app.button(key="feedback_up").click().run()
    app.button(key="save_confirmed").click().run()
    saved = json.loads((tmp_path / "confirmed_answers.json").read_text())["answers"][0]
    assert saved["question"] == f"{BASE_QUESTION} › {FOLLOWUP_QUESTION}"

    app.button(key="followup_clear").click().run()
    run_question(app, "What is total revenue by region?")
    app.text_area(key="question").input(FOLLOWUP_QUESTION).run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()

    assert not app.exception
    assert create.call_count == 4
    assert not badge_markdown(app, "Confirmed by you")
    assert not any("differs from the one you confirmed" in item.value for item in app.warning)


def test_postgres_followup_sends_context_and_postgres_prompt(monkeypatch, tmp_path):
    label = "Follow-up fake Postgres"
    app = choose_postgres(
        start_postgres_app(monkeypatch, tmp_path, label, api_key="mocked-test-credential"), label,
    )
    create = mock_replies(monkeypatch, {"sql": "SELECT 1 AS result"}, {"sql": "SELECT 1 AS result"})
    run_question(app, "How many products are there?")
    app.text_area(key="question").input("Only the West region").run()
    app.button(key="generate").click().run()

    request = create.call_args_list[1].kwargs
    assert request["instructions"].startswith(POSTGRES_PROMPT + "\n" + FOLLOWUP_INSTRUCTIONS)
    assert json.loads(request["input"])["previous"] == [{
        "question": "How many products are there?", "sql": "SELECT 1 AS result",
    }]


def test_bar_chart_drilldown_fills_a_followup_question(monkeypatch, tmp_path):
    mock_replies(monkeypatch, {"sql": BASE_SQL})
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, BASE_QUESTION)

    assert set(app.selectbox(key="drill_value").options) == {
        "Accessories", "Electronics", "Furniture", "Office Supplies",
    }
    assert app.pills(key="drill_field").options == ["month", "region", "product"]
    app.selectbox(key="drill_value").select("Electronics").run()
    app.pills(key="drill_field").select("month").run()

    drill_question = "What is total revenue by month where category = 'Electronics'?"
    assert drill_question in [item.value for item in app.caption]
    app.button(key="drill_use").click().run()

    assert app.text_area(key="question").value == drill_question
    assert "query_result" not in app.session_state
    assert [turn.question for turn in app.session_state["followup_chain"]] == [BASE_QUESTION]
    assert app.button(key="followup_clear")


def test_demo_drilldown_runs_without_a_followup_chip(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    run_question(app, BASE_QUESTION)

    app.selectbox(key="drill_value").select("Electronics").run()
    app.pills(key="drill_field").select("month").run()
    app.button(key="drill_use").click().run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()

    assert not app.exception
    assert grade_frame(app.session_state["query_result"].frame, R09.expect) == (True, None)
    assert not any(button.key == "followup_clear" for button in app.button)
    assert any("Demo mode answers each question on its own" in item.value for item in app.caption)


def test_line_chart_has_no_drilldown_controls(monkeypatch, tmp_path):
    mock_replies(monkeypatch, {
        "monthly_trend": {"date_column": "date", "metric": "revenue", "filters": []},
    })
    app = start_connected_csv(monkeypatch, tmp_path)
    run_question(app, "How did total revenue change by month?")

    assert not any(widget.key == "drill_value" for widget in app.selectbox)
