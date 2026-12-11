import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from streamlit.testing.v1 import AppTest

from bi_analyst.sources import CsvSqliteSource
from test_app import start_app
from test_app_postgres import choose_postgres, start_postgres_app


ROOT = Path(__file__).resolve().parents[1]
X03_SQL = (
    'SELECT "region", ROUND(SUM("profit") * 100.0 / NULLIF(SUM("revenue"), 0), 2) '
    'AS profit_margin_pct FROM dataset GROUP BY "region"'
)
X03_ROWS = {"East": 40.32, "Central": 40.14, "West": 39.23}


def start_with_dataset(monkeypatch, tmp_path, filename="retail_sales_extended.csv", api_key=""):
    database = tmp_path / "ui.sqlite3"
    monkeypatch.setenv("BI_DATABASE_PATH", str(database))
    monkeypatch.setenv("BI_QUERY_LOG", "off")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", api_key)
    CsvSqliteSource(database).import_csv((ROOT / "sample_data" / filename).read_bytes(), filename)
    return AppTest.from_file(ROOT / "app.py", default_timeout=30).run()


def mock_reply(monkeypatch, reply):
    constructor = MagicMock()
    create = constructor.return_value.__enter__.return_value.responses.create
    create.return_value = SimpleNamespace(output_text=json.dumps(reply))
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return create


def run_demo_question(app, question):
    app.text_area(key="question").input(question).run()
    app.button(key="generate").click().run()
    return app


def run_connected_question(app, question):
    app.text_area(key="question").input(question).run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    assert not app.exception
    return app


def test_metrics_tab_lists_availability_and_required_fields(monkeypatch, tmp_path):
    app = start_with_dataset(monkeypatch, tmp_path)
    assert not app.exception
    assert any(tab.label == "Metrics" for tab in app.tabs)
    table = next(frame.value for frame in app.dataframe if frame.value.columns.tolist() == [
        "Metric", "Status", "Formula", "Also called",
    ])
    assert len(table) == 6
    status = dict(zip(table["Metric"], table["Status"]))
    assert status == {
        "Profit": "Available",
        "Profit margin": "Available",
        "Average selling price": "Available",
        "Average discount": "Available",
        "Average order value": "Needs: order_id",
        "Inventory value": "Needs: stock, unit_cost",
    }


def test_bad_catalog_warns_and_demo_question_still_runs(monkeypatch, tmp_path):
    broken = tmp_path / "bad_metrics.json"
    broken.write_text("not json", encoding="utf-8")
    monkeypatch.setenv("BI_METRICS_PATH", str(broken))
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    assert any("The metrics catalog couldn't be loaded:" in warning.value for warning in app.warning)
    run_demo_question(app, "What is total revenue by category?")
    assert not app.exception
    assert app.code and "SUM" in app.code[0].value


def test_demo_answer_card_shows_catalog_definition_and_verified_result(monkeypatch, tmp_path):
    app = start_with_dataset(monkeypatch, tmp_path)
    run_demo_question(app, "What is the profit margin by region?")
    assert "Uses the catalog definition of Profit margin" in [item.value for item in app.caption]
    app.button(key="run_query").click().run()
    assert not app.exception
    assert app.session_state["query_result"].frame.set_index("region")["profit_margin_pct"].to_dict() == X03_ROWS
    assert any("Metric · Profit margin" in item.value for item in app.markdown)
    assert any("Verified" in item.value for item in app.markdown)
    answer = next(item for item in app.expander if item.label == "How this was answered")
    assert "**Metric definitions**" in [item.value for item in answer.markdown]
    assert any("Profit margin: total profit ÷ total revenue × 100." in item.value for item in answer.caption)


def test_connected_metric_captions_and_reported_metric_badge(monkeypatch, tmp_path):
    create = mock_reply(monkeypatch, {"sql": X03_SQL, "metrics": ["profit_margin"], "explanation": ["Uses totals."]})
    app = start_with_dataset(monkeypatch, tmp_path, api_key="test-only")
    app.radio(key="mode").set_value("Connected AI").run()
    app.text_area(key="question").input("What is the profit margin by region?").run()
    app.button(key="generate").click().run()
    assert "Generated with gpt-4.1 · Schema, question and 1 metric definition" in [item.value for item in app.caption]
    payload = json.loads(create.call_args.kwargs["input"])
    assert list(payload) == ["schema", "question", "metrics"]
    app.button(key="run_query").click().run()
    assert "gpt-4.1 · only the question, schema and 1 metric definition were sent" in [item.value for item in app.caption]
    assert any("Metric · Profit margin" in item.value for item in app.markdown)
    assert not app.exception


def test_connected_ai_must_report_metric_before_answer_is_labeled(monkeypatch, tmp_path):
    mock_reply(monkeypatch, {"sql": X03_SQL, "explanation": ["Uses totals."]})
    app = start_with_dataset(monkeypatch, tmp_path, api_key="test-only")
    app.radio(key="mode").set_value("Connected AI").run()
    app.text_area(key="question").input("What is the profit margin by region?").run()
    app.button(key="generate").click().run()
    assert "Generated with gpt-4.1 · Schema, question and 1 metric definition" in [item.value for item in app.caption]
    app.button(key="run_query").click().run()
    assert not app.exception
    assert "gpt-4.1 · only the question, schema and 1 metric definition were sent" in [item.value for item in app.caption]
    assert not any("Metric ·" in item.value for item in app.markdown)
    answer = next(item for item in app.expander if item.label == "How this was answered")
    assert "**Metric definitions**" not in [item.value for item in answer.markdown]


def test_connected_caption_without_metrics_stays_unchanged(monkeypatch, tmp_path):
    mock_reply(monkeypatch, {"sql": 'SELECT "category", SUM("revenue") AS total_revenue '
                             'FROM dataset GROUP BY "category"'})
    app = start_with_dataset(monkeypatch, tmp_path, api_key="test-only")
    app.radio(key="mode").set_value("Connected AI").run()
    app.text_area(key="question").input("What is total revenue by category?").run()
    app.button(key="generate").click().run()
    assert "Generated with gpt-4.1 · Schema and question only" in [item.value for item in app.caption]


def test_demo_missing_metric_shows_exact_message_and_disables_run(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    run_demo_question(app, "What is the profit margin by category?")
    assert any(item.value == (
        "Profit margin needs the profit and revenue fields, or the revenue and cost fields. "
        "Missing from this data: cost, profit. Ask about a metric this data has, or add those fields to your file."
    ) for item in app.info)
    assert app.button(key="run_query").disabled


def test_postgres_has_no_metrics_tab_and_sends_no_metric_payload(monkeypatch, tmp_path):
    create = mock_reply(monkeypatch, {"sql": "SELECT c.name FROM sales.categories AS c"})
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    label = "Fake metrics Postgres"
    app = choose_postgres(start_postgres_app(monkeypatch, tmp_path, label, api_key="test-only"), label)
    app.text_area(key="question").input("What was our profit by category?").run()
    app.button(key="generate").click().run()
    assert not any(tab.label == "Metrics" for tab in app.tabs)
    payload = json.loads(create.call_args.kwargs["input"])
    assert list(payload) == ["schema", "question"]
    assert not app.exception
