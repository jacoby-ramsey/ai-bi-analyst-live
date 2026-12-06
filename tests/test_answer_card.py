import json
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import streamlit as st
import pytest

from test_app import start_app
from test_app_postgres import FakePostgresSource, choose_postgres, start_postgres_app


QUESTION = "Which five product categories generated the most revenue?"
GROUPED_SQL = (
    'SELECT "region", SUM("revenue") AS "total_revenue" FROM dataset '
    'GROUP BY "region" ORDER BY "total_revenue" DESC'
)
STEPS = ["Groups rows by region", "Adds up revenue for each region"]
ROOT = Path(__file__).resolve().parents[1]


def mock_ai(monkeypatch, reply):
    constructor = MagicMock()
    client = constructor.return_value.__enter__.return_value
    client.responses.create.return_value = SimpleNamespace(output_text=json.dumps(reply))
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return client.responses.create


def generate_connected(monkeypatch, tmp_path, reply):
    monkeypatch.setenv("OPENAI_API_KEY", "mocked-test-credential")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", "")
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1")
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.radio(key="mode").set_value("Connected AI").run()
    mock_ai(monkeypatch, reply)
    app.text_area(key="question").input(QUESTION).run()
    app.button(key="generate").click().run()
    return app


def text_values(elements):
    return [element.value for element in elements]


def test_review_plan_shows_steps_tables_sql_and_badge(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input(QUESTION).run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert any("#### Review the plan" in value for value in text_values(app.markdown))
    assert any("1. Groups rows by category" in value for value in text_values(app.markdown))
    assert "Tables used: retail_sales.csv" in text_values(app.caption)
    assert "SUM" in app.code[0].value
    assert any("Ready for review" in value for value in text_values(app.markdown))


def test_answer_card_runs_and_downloads_the_displayed_csv(monkeypatch, tmp_path):
    captured_downloads = {}
    original_download_button = st.download_button

    def record_download(*args, **kwargs):
        if kwargs.get("key") == "results_download":
            captured_downloads.update(kwargs)
        return original_download_button(*args, **kwargs)

    monkeypatch.setattr(st, "download_button", record_download)
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input(QUESTION).run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()

    assert not app.exception
    assert QUESTION in [item.value for item in app.subheader]
    markdown = text_values(app.markdown)
    assert any("Read-only" in value for value in markdown)
    assert any("Demo rules" in value for value in markdown)
    assert any("CSV · retail_sales.csv" in value for value in markdown)
    assert {tab.label for tab in app.tabs} >= {"Chart", "Table"}

    downloads = [item for item in app.get("download_button") if item.proto.label == "Download CSV"]
    assert len(downloads) == 1
    download = downloads[0]
    assert download.proto.url.endswith(".csv")
    assert captured_downloads["file_name"] == "which-five-product-categories-generated-the-most-revenue.csv"
    csv_text = captured_downloads["data"].decode("utf-8")
    assert csv_text.splitlines()[0] == "category,total_revenue"
    assert len(csv_text.splitlines()) - 1 == 4

    answer_expander = next(item for item in app.expander if item.label == "How this was answered")
    assert any("Groups rows by category" in value for value in text_values(answer_expander.markdown))
    assert any("SUM" in item.value for item in answer_expander.code)
    assert any("4 rows returned" in value and "Executed locally in SQLite" in value
               for value in text_values(answer_expander.caption))
    assert len(app.code) == 1
    assert any(value.startswith("✓ This plan ran") for value in text_values(app.caption))


def test_connected_ai_steps_show_before_and_after_running(monkeypatch, tmp_path):
    app = generate_connected(monkeypatch, tmp_path, {"sql": GROUPED_SQL, "explanation": STEPS})
    assert not app.exception
    assert any("1. Groups rows by region" in value for value in text_values(app.markdown))
    app.button(key="run_query").click().run()

    assert not app.exception
    assert any("AI · gpt-4.1" in value for value in text_values(app.markdown))
    answer_expander = next(item for item in app.expander if item.label == "How this was answered")
    assert any("1. Groups rows by region" in value for value in text_values(answer_expander.markdown))
    assert any("2. Adds up revenue for each region" in value for value in text_values(answer_expander.markdown))


def test_connected_ai_without_steps_shows_fallback_caption(monkeypatch, tmp_path):
    app = generate_connected(monkeypatch, tmp_path, {"sql": GROUPED_SQL})
    assert not app.exception
    fallback = "No plain-English steps were provided for this query."
    assert fallback in text_values(app.caption)
    app.button(key="run_query").click().run()
    assert not app.exception
    answer_expander = next(item for item in app.expander if item.label == "How this was answered")
    assert fallback in text_values(answer_expander.caption)


def test_truncated_connected_result_has_badge_and_warning(monkeypatch, tmp_path):
    app = generate_connected(monkeypatch, tmp_path, {
        "sql": "SELECT a.category AS category FROM dataset AS a CROSS JOIN dataset AS b",
    })
    app.button(key="run_query").click().run()

    assert not app.exception
    assert len(app.session_state["query_result"].frame) == 500
    assert app.session_state["query_result"].truncated
    assert any("First 500 rows" in value for value in text_values(app.markdown))
    assert any("Showing the first 500 rows." in value for value in text_values(app.warning))


@pytest.mark.parametrize("tables", [
    ("sales.categories", "sales.order_items", "sales.products"),
    None,
])
def test_postgres_tables_used_and_none_validate_return(monkeypatch, tmp_path, tables):
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1")
    monkeypatch.setattr(FakePostgresSource, "validate", lambda self, sql, fingerprint: tables)
    label = "Fake Postgres answer"
    app = choose_postgres(start_postgres_app(monkeypatch, tmp_path, label, api_key="mocked-test-credential"), label)
    mock_ai(monkeypatch, {"sql": "SELECT 1", "explanation": ["Counts the rows"]})
    question = "How many rows are there?"
    app.text_area(key="question").input(question).run()
    app.button(key="generate").click().run()

    assert not app.exception
    if tables:
        assert "Tables used: sales.categories, sales.order_items, sales.products" in text_values(app.caption)
    else:
        assert not any(value.startswith("Tables used:") for value in text_values(app.caption))
    app.button(key="run_query").click().run()
    assert not app.exception
    assert any("PostgreSQL · sales" in value for value in text_values(app.markdown))
    answer_expander = next(item for item in app.expander if item.label == "How this was answered")
    has_tables = "**Tables used**" in text_values(answer_expander.markdown)
    assert has_tables is bool(tables)
    if tables:
        assert "sales.categories, sales.order_items, sales.products" in text_values(answer_expander.caption)


def test_monthly_investigation_button_appears_below_chart_and_table_tabs(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input("How did total revenue change by month?").run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()

    assert not app.exception
    assert {tab.label for tab in app.tabs} >= {"Chart", "Table"}
    assert app.button(key="investigation_open_button")


def test_theme_config_defines_light_dark_and_preserves_server_browser_settings():
    config = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    theme = config["theme"]

    assert theme["light"]["primaryColor"] == "#147D70"
    assert theme["dark"]["primaryColor"] == "#3FB59E"
    assert theme["light"]["sidebar"]["primaryColor"] == "#A9E0C3"
    assert theme["dark"]["sidebar"]["primaryColor"] == "#A9E0C3"
    assert config["server"] == {"address": "127.0.0.1", "maxUploadSize": 10, "headless": True}
    assert config["browser"] == {"gatherUsageStats": False}


def test_custom_css_has_no_hex_colors_outside_the_brand_symbol():
    css = (ROOT / "assets" / "style.css").read_text(encoding="utf-8")
    for match in re.finditer(r"#[0-9a-fA-F]{3,8}\b", css):
        selector = css[css.rfind("}", 0, match.start()) + 1:css.rfind("{", 0, match.start())].strip()
        assert ".brand-symbol" in selector
