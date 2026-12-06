import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
from streamlit.testing.v1 import AppTest

from bi_analyst.query_log import QueryLog
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.storage import QueryResult
from bi_analyst.verification import ConfirmedAnswers, answer_identity
from test_app import start_app
from test_app_postgres import FakePostgresSource, choose_postgres, start_postgres_app


ROOT = Path(__file__).resolve().parents[1]
SAMPLE_QUESTIONS = [
    "What is total revenue by category?",
    "Rank categories by total revenue",
    "What is the total revenue?",
    "How did total revenue change by month?",
]


def badge_markdown(app, label):
    return [item.value for item in app.markdown if f" {label}]" in item.value]


def run_question(app, question):
    app.text_area(key="question").input(question).run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    assert not app.exception
    return app


def start_with_csv(monkeypatch, tmp_path, content, filename="my_sales.csv", logging="on"):
    database = tmp_path / "ui.sqlite3"
    monkeypatch.setenv("BI_DATABASE_PATH", str(database))
    monkeypatch.setenv("BI_QUERY_LOG", logging)
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(tmp_path / "query_log.sqlite3"))
    CsvSqliteSource(database).import_csv(content, filename)
    return AppTest.from_file(ROOT / "app.py", default_timeout=30).run()


def test_verified_suggestions_and_matching_badge(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()

    assert any("VERIFIED QUESTIONS" in item.value for item in app.markdown)
    assert [app.button(key=f"suggestion_{index}").label for index in range(4)] == SAMPLE_QUESTIONS
    app.button(key="suggestion_0").click().run()
    assert app.text_area(key="question").value == SAMPLE_QUESTIONS[0]
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()

    assert not app.exception
    assert badge_markdown(app, "Verified")
    answer = next(item for item in app.expander if item.label == "How this was answered")
    assert "Hand-checked answer R01 ✓" in [item.value for item in answer.caption]


def test_mismatched_verified_answer_warns_without_verified_badge(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    run_question(app, "How did Electronics revenue change by month?")

    assert not badge_markdown(app, "Verified")
    assert any("doesn't match" in item.value and "12,400" in item.value for item in app.warning)
    answer = next(item for item in app.expander if item.label == "How this was answered")
    assert "Hand-checked answer R09: doesn't match" in [item.value for item in answer.caption]


def test_unverified_question_has_no_verified_badge_or_warning(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    run_question(app, "Which five product categories generated the most revenue?")

    assert not badge_markdown(app, "Verified")
    assert not any("hand-checked answer" in item.value for item in app.warning)


def test_non_sample_csv_keeps_automatic_suggestions(monkeypatch, tmp_path):
    app = start_with_csv(
        monkeypatch, tmp_path,
        b"region,amount\nWest,10\nEast,20\nCentral,30\n",
    )

    assert not app.exception
    assert any("NEED A STARTING POINT?" in item.value for item in app.markdown)
    assert not any("VERIFIED QUESTIONS" in item.value for item in app.markdown)
    suggestion_buttons = [button for button in app.button if button.key.startswith("suggestion_")]
    assert [button.label for button in suggestion_buttons] == [
        "Which 5 region values generated the most amount?",
        "What is the total amount?",
    ]


def test_feedback_confirmation_and_removal_flow(monkeypatch, tmp_path):
    app = start_with_csv(
        monkeypatch, tmp_path,
        b"region,amount\nWest,10\nEast,20\nCentral,30\n",
    )
    run_question(app, "What is total amount?")
    log = QueryLog(tmp_path / "query_log.sqlite3")
    run_id = app.session_state["run_log_id"]
    assert run_id is not None

    app.button(key="feedback_up").click().run()
    assert log.feedback_for([run_id]) == {run_id: "up"}
    assert "Thanks, recorded." in [item.value for item in app.caption]
    app.button(key="save_confirmed").click().run()
    assert any("Saved. Next time you ask this about this data" in item.value for item in app.success)
    assert (tmp_path / "confirmed_answers.json").is_file()

    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    assert badge_markdown(app, "Confirmed by you")
    app.button(key="remove_confirmed").click().run()
    assert not app.exception
    assert not badge_markdown(app, "Confirmed by you")


def test_confirmed_answer_mismatch_warns(monkeypatch, tmp_path):
    content = b"region,amount\nWest,10\nEast,20\nCentral,30\n"
    database = tmp_path / "ui.sqlite3"
    source = CsvSqliteSource(database)
    dataset = source.import_csv(content, "my_sales.csv")
    snapshot = source.snapshot()
    identity = answer_identity(source, dataset, snapshot)
    store = ConfirmedAnswers(tmp_path / "confirmed_answers.json")
    saved = store.save(
        "What is total amount?", "csv", identity,
        "SELECT SUM(amount) AS total_amount FROM dataset",
        pd.DataFrame({"total_amount": [60]}),
    )
    document = json.loads(store.path.read_text(encoding="utf-8"))
    document["answers"][0]["rows"] = [["999.00"]]
    store.path.write_text(json.dumps(document), encoding="utf-8")
    assert saved is not None

    app = start_app(monkeypatch, tmp_path)
    run_question(app, "What is total amount?")
    warning = next(item.value for item in app.warning if "differs from the one you confirmed" in item.value)
    assert saved["saved_at"][:10] in warning
    assert badge_markdown(app, "Confirmed by you") == []


def test_not_right_feedback_is_recorded_without_save_button(monkeypatch, tmp_path):
    app = start_with_csv(
        monkeypatch, tmp_path,
        b"region,amount\nWest,10\nEast,20\n",
    )
    run_question(app, "What is total amount?")
    log = QueryLog(tmp_path / "query_log.sqlite3")
    run_id = app.session_state["run_log_id"]

    app.button(key="feedback_down").click().run()
    assert log.feedback_for([run_id]) == {run_id: "down"}
    assert not any(button.key == "save_confirmed" for button in app.button)


def test_logging_off_keeps_feedback_buttons_without_recording(monkeypatch, tmp_path):
    app = start_with_csv(
        monkeypatch, tmp_path,
        b"region,amount\nWest,10\nEast,20\n",
        logging="off",
    )
    app = run_question(app, "What is total amount?")
    assert app.button(key="feedback_up")
    app.button(key="feedback_up").click().run()

    assert "Thanks. Feedback isn't recorded because the query log is off." in [
        item.value for item in app.caption
    ]
    assert not (tmp_path / "query_log.sqlite3").exists()


def _fake_postgres_run(identity_matches=True):
    identity_sql = (
        "SELECT (SELECT count(*) FROM sales.orders) AS orders, "
        "(SELECT SUM(revenue) FROM sales.order_items) AS revenue"
    )
    categories = ["Electronics", "Furniture", "Office Supplies", "Accessories"]
    revenues = [109200, 76500, 49300, 35200]

    def run(self, sql, fingerprint, **kwargs):
        assert fingerprint == self.snapshot().fingerprint
        if sql == identity_sql:
            orders = 24 if identity_matches else 25
            frame = pd.DataFrame({"orders": [orders], "revenue": [270200]})
        else:
            frame = pd.DataFrame({"category": categories, "revenue": revenues})
        return QueryResult(frame, elapsed_ms=1.0, truncated=False, row_limit=500)

    return run


def _mock_ai(monkeypatch):
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(
        output_text=json.dumps({"sql": "SELECT 1 AS result"}),
    )
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr("bi_analyst.generation.OpenAI", MagicMock(return_value=context))


def test_postgres_verified_suggestions_and_matching_result(monkeypatch, tmp_path):
    monkeypatch.setattr(FakePostgresSource, "run", _fake_postgres_run())
    label = "Verified fake Postgres"
    app = choose_postgres(
        start_postgres_app(monkeypatch, tmp_path, label, api_key="mocked-test-credential"),
        label,
    )
    _mock_ai(monkeypatch)

    assert any("VERIFIED QUESTIONS" in item.value for item in app.markdown)
    assert [app.button(key=f"suggestion_{index}").label for index in range(4)] == [
        "What is total revenue by category?",
        "How did total revenue change by month?",
        "What is total revenue by region?",
        "What was our profit by category?",
    ]
    app.button(key="suggestion_0").click().run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()

    assert not app.exception
    assert badge_markdown(app, "Verified")


def test_postgres_identity_mismatch_hides_verified_suggestions(monkeypatch, tmp_path):
    monkeypatch.setattr(FakePostgresSource, "run", _fake_postgres_run(identity_matches=False))
    label = "Unverified fake Postgres"
    app = choose_postgres(start_postgres_app(monkeypatch, tmp_path, label), label)

    assert not any("VERIFIED QUESTIONS" in item.value for item in app.markdown)
    assert not any(button.key.startswith("suggestion_") for button in app.button)
