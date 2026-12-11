import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from streamlit.testing.v1 import AppTest

from bi_analyst.query_log import QueryLog
from test_app import start_app


SQL = 'SELECT SUM("revenue") AS total_revenue FROM dataset'
INVALID_SQL = 'SELECT printf(\'%d\', SUM("revenue")) FROM dataset'


def clear_environment_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", "")
    monkeypatch.setenv("LLM_BASE_URL", "")


def connected_app(monkeypatch, tmp_path, *, logging=False, clear_env=True):
    if clear_env:
        clear_environment_keys(monkeypatch)
    monkeypatch.setenv("BI_QUERY_LOG", "on" if logging else "off")
    log_path = tmp_path / "query_log.sqlite3"
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(log_path))
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.radio(key="mode").set_value("Connected AI").run()
    return app, log_path


def mock_replies(monkeypatch, *replies):
    constructor = MagicMock()
    client = constructor.return_value.__enter__.return_value
    client.responses.create.side_effect = [
        SimpleNamespace(output_text=json.dumps(reply)) for reply in replies
    ]
    monkeypatch.setattr("bi_analyst.generation.OpenAI", constructor)
    return constructor


def rendered_text(app):
    collections = (app.text, app.markdown, app.caption, app.warning, app.error, app.info, app.success, app.code)
    return "\n".join(str(item.value) for collection in collections for item in collection)


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        ("OpenAI", "https://api.openai.com/v1"),
        ("U-M GPT Toolkit", "https://api.toolkit.umgpt.umich.edu/v1"),
    ],
)
def test_typed_key_enables_generation_and_is_used_for_generation_and_repair(
    monkeypatch, tmp_path, provider, base_url,
):
    app, _ = connected_app(monkeypatch, tmp_path)
    assert any("Enter an API key above" in item.value for item in app.warning)
    key = "session-only-provider-test-key"
    app.radio(key="user_api_provider").set_value(provider).run()
    app.text_input(key="user_api_key").set_value(f"  {key}  ").run()

    assert not app.button(key="generate").disabled
    assert "Using the key you entered." in [item.value for item in app.caption]
    constructor = mock_replies(monkeypatch, {"sql": INVALID_SQL}, {"sql": SQL})
    app.text_area(key="question").input("What is the total revenue?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert constructor.call_count == 2
    assert all(
        call.kwargs["api_key"] == key and call.kwargs["base_url"] == base_url
        for call in constructor.call_args_list
    )
    assert app.code[0].value == SQL


def test_typed_key_is_absent_from_page_query_log_and_files(monkeypatch, tmp_path):
    app, log_path = connected_app(monkeypatch, tmp_path, logging=True)
    key = "sk-session-secret-should-never-appear-8d2a"
    app.text_input(key="user_api_key").set_value(key).run()
    mock_replies(monkeypatch, {"sql": SQL})
    app.text_area(key="question").input("What is the total revenue?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert app.session_state["user_api_key"] == key
    assert key not in rendered_text(app)
    entries = QueryLog(log_path).recent()
    assert entries
    assert key not in repr(entries)
    assert all(key.encode() not in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())


def test_changing_key_or_provider_clears_generated_analysis(monkeypatch, tmp_path):
    app, _ = connected_app(monkeypatch, tmp_path)
    app.text_input(key="user_api_key").set_value("first-session-key").run()
    mock_replies(monkeypatch, {"sql": SQL}, {"sql": SQL})
    app.text_area(key="question").input("What is the total revenue?").run()
    app.button(key="generate").click().run()
    assert "generated_sql" in app.session_state

    app.radio(key="user_api_provider").set_value("U-M GPT Toolkit").run()
    assert "generated_sql" not in app.session_state
    app.button(key="generate").click().run()
    assert "generated_sql" in app.session_state

    app.text_input(key="user_api_key").set_value("second-session-key").run()
    assert "generated_sql" not in app.session_state


def test_empty_key_uses_environment_settings(monkeypatch, tmp_path):
    clear_environment_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "environment-test-key")
    app, _ = connected_app(monkeypatch, tmp_path, clear_env=False)
    assert app.text_input(key="user_api_key").value == ""
    assert not app.button(key="generate").disabled
    assert "API key found in your environment." in [item.value for item in app.caption]
    constructor = mock_replies(monkeypatch, {"sql": SQL})
    app.text_area(key="question").input("What is the total revenue?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    constructor.assert_called_once()
    assert constructor.call_args.kwargs["api_key"] == "environment-test-key"


def test_llm_base_url_overrides_selected_provider_for_typed_key(monkeypatch, tmp_path):
    app, _ = connected_app(monkeypatch, tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://proxy.example/v1/")
    app.radio(key="user_api_provider").set_value("U-M GPT Toolkit").run()
    app.text_input(key="user_api_key").set_value("proxy-test-key").run()
    constructor = mock_replies(monkeypatch, {"sql": SQL})
    app.text_area(key="question").input("What is the total revenue?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert constructor.call_args.kwargs["api_key"] == "proxy-test-key"
    assert constructor.call_args.kwargs["base_url"] == "https://proxy.example/v1"


def test_demo_mode_generates_without_any_api_key(monkeypatch, tmp_path):
    clear_environment_keys(monkeypatch)
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input("What is the total revenue?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    assert app.code
    assert "SUM" in app.code[0].value
    assert "API key" not in rendered_text(app)
