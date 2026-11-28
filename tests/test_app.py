from pathlib import Path

from streamlit.testing.v1 import AppTest


def start_app(monkeypatch, tmp_path):
    monkeypatch.setenv("BI_DATABASE_PATH", str(tmp_path / "ui.sqlite3"))
    return AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=30).run()


def test_upload_to_preview_to_results_and_question_invalidation(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    assert not app.exception
    assert app.button(key="generate").disabled
    assert app.button(key="run_query").disabled
    app.button(key="load_sample").click().run()
    assert not app.exception
    assert app.metric[0].value == "24"
    app.text_area(key="question").input("Which five product categories generated the most revenue?").run()
    app.button(key="generate").click().run()
    assert not app.exception
    assert "SUM" in app.code[0].value
    assert "query_result" not in app.session_state
    assert not app.button(key="run_query").disabled
    app.button(key="run_query").click().run()
    assert not app.exception
    assert app.session_state["query_result"].frame.iloc[0]["total_revenue"] == 109200
    metrics = {item.label: item.value for item in app.metric}
    assert metrics["Top category"] == "Electronics"
    assert metrics["Top revenue"] == "109,200"
    assert metrics["Displayed total revenue"] == "270,200"
    assert any("109,200" in markdown.value for markdown in app.markdown)
    app.text_area(key="question").input("What is total revenue?").run()
    assert app.button(key="run_query").disabled
    assert not app.code
    assert "query_result" not in app.session_state


def test_clarification_disables_execution_and_sample_replacement_clears_results(monkeypatch, tmp_path):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input("What was our profit by category?").run()
    app.button(key="generate").click().run()
    assert not app.exception
    assert any("profit" in item.value for item in app.info)
    assert app.button(key="run_query").disabled
    app.text_area(key="question").input("How did total revenue change by month?").run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    assert not app.exception
    assert len(app.session_state["query_result"].frame) == 6
    metrics = {item.label: item.value for item in app.metric}
    assert metrics["Latest month"] == "59,400"
    assert metrics["Change vs first period"] == "+82.2%"
    app.button(key="load_sample").click().run()
    assert not app.exception
    assert "query_result" not in app.session_state
    assert app.button(key="run_query").disabled
