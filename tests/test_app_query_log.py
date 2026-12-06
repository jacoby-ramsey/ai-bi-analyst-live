from datetime import datetime

import pytest

from bi_analyst.query_log import QueryLog
from bi_analyst.sources import CsvSqliteSource
from bi_analyst.storage import QueryError
from test_app import start_app


MONTHLY_QUESTION = "How did total revenue change by month?"
LOG_CAPTION = "Questions and generated SQL are logged on this computer. See Query log at the bottom of the page."


@pytest.fixture
def log(monkeypatch, tmp_path):
    monkeypatch.delenv("BI_QUERY_LOG", raising=False)
    monkeypatch.delenv("BI_QUERY_LOG_PATH", raising=False)
    return QueryLog(tmp_path / "query_log.sqlite3")


def generate_and_run_monthly(app):
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input(MONTHLY_QUESTION).run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    assert not app.exception


def test_generate_and_run_are_logged_and_linked(monkeypatch, tmp_path, log):
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)

    run, generation = log.recent()
    assert (generation.event, generation.outcome) == ("generate", "sql")
    assert generation.question == MONTHLY_QUESTION
    assert generation.mode == "demo"
    assert generation.model is None
    assert generation.monthly_trend is True
    assert generation.dataset_name == "retail_sales.csv"
    assert generation.origin == run.origin == "app"
    assert generation.source_key == run.source_key == "csv"
    assert (run.event, run.outcome) == ("run", "ok")
    assert run.sql == generation.sql == app.session_state["generated_sql"]
    assert run.row_count == 6
    assert run.truncated is False
    assert run.duration_ms == app.session_state["query_result"].elapsed_ms
    assert run.generation_id == generation.id
    assert run.session_id == generation.session_id == app.session_state["log_session_id"]
    assert run.fingerprint == generation.fingerprint
    assert run.fingerprint


def test_clarification_is_logged(monkeypatch, tmp_path, log):
    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    app.text_area(key="question").input("What was our profit by category?").run()
    app.button(key="generate").click().run()

    assert not app.exception
    entry, = log.recent()
    assert (entry.event, entry.outcome) == ("generate", "clarification")
    assert entry.sql is None
    assert entry.clarification == app.session_state["clarification"]
    assert entry.clarification in [item.value for item in app.info]


@pytest.mark.parametrize("stage, message", [
    ("generation", "Enter a question about your dataset first."),
    ("validation", "The generated query did not pass validation."),
    ("execution", "The validated query could not be executed."),
])
def test_action_error_logs_the_displayed_message(monkeypatch, tmp_path, log, stage, message):
    def fail_query(*args, **kwargs):
        raise QueryError(message)

    app = start_app(monkeypatch, tmp_path)
    app.button(key="load_sample").click().run()
    if stage != "generation":
        app.text_area(key="question").input(MONTHLY_QUESTION).run()
    if stage == "validation":
        monkeypatch.setattr(CsvSqliteSource, "validate", fail_query)
    app.button(key="generate").click().run()
    if stage == "execution":
        monkeypatch.setattr(CsvSqliteSource, "run", fail_query)
        app.button(key="run_query").click().run()

    assert not app.exception
    entries = log.recent()
    error = entries[0]
    assert error.outcome == "error"
    assert error.stage == stage
    assert error.error == message == app.error[-1].value
    assert error.duration_ms >= 0
    if stage == "execution":
        assert len(entries) == 2
        assert error.event == "run"
        assert error.generation_id == entries[1].id
        assert error.sql == entries[1].sql
    else:
        assert len(entries) == 1
        assert error.event == "generate"
        assert error.generation_id is None
        if stage == "validation":
            assert "SUM" in error.sql
        else:
            assert error.sql is None
            assert error.question == ""


def test_investigation_activity_is_excluded_from_the_log(monkeypatch, tmp_path, log):
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)
    before = log.recent()
    assert len(before) == 2

    app.button(key="investigation_open_button").click().run()
    app.radio(key="investigation_group").set_value("Electronics").run()
    app.chat_input(key="investigation_chat").set_value("Was it price or volume?").run()
    assert not app.exception
    assert any("units contributed" in element.value for element in app.text)
    assert log.recent() == before


def test_dataset_replacement_keeps_entries_and_updates_fingerprint(monkeypatch, tmp_path, log):
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)
    before = log.recent()

    app.button(key="load_sample").click().run()
    app.button(key="generate").click().run()
    assert not app.exception

    generation, *previous = log.recent()
    assert previous == before
    assert (generation.event, generation.outcome) == ("generate", "sql")
    assert generation.question == MONTHLY_QUESTION
    assert generation.fingerprint != previous[0].fingerprint


def query_log_panel(app):
    return next(panel for panel in app.expander if panel.label.startswith("Query log"))


def open_query_log(app):
    app.session_state["query_log_panel"] = True
    app.run()
    assert not app.exception
    return query_log_panel(app)


def assert_monthly_results(app):
    assert len(app.session_state["query_result"].frame) == 6
    metrics = {item.label: item.value for item in app.metric}
    assert metrics["Latest month"] == "59,400"
    assert metrics["Change vs first period"] == "+82.2%"


def test_panel_lists_inspects_downloads_and_clears_entries(monkeypatch, tmp_path, log):
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)
    run, generation = log.recent()
    assert query_log_panel(app).label == "Query log · 2 entries"
    assert not query_log_panel(app).proto.expanded
    assert LOG_CAPTION in [item.value for item in app.sidebar.caption]

    panel = open_query_log(app)
    table = panel.dataframe[0].value
    assert table.columns.tolist() == ["Time", "Event", "Question", "Mode", "Outcome", "Rows", "ms"]
    assert table["Time"].tolist() == [
        datetime.fromisoformat(entry.created_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        for entry in (run, generation)
    ]
    assert table["Event"].tolist() == ["Run", "Generate"]
    assert table["Question"].tolist() == [MONTHLY_QUESTION] * 2
    assert table["Mode"].tolist() == ["Demo", "Demo"]
    assert table["Outcome"].tolist() == ["OK", "SQL ready"]
    assert table["Rows"].astype(str).tolist() == ["6", ""]
    assert table["ms"].tolist() == [round(entry.duration_ms, 1) for entry in (run, generation)]

    inspector = app.selectbox(key="query_log_inspect")
    assert inspector.options == [f"#{run.id} · Run · {MONTHLY_QUESTION}", f"#{generation.id} · Generate · {MONTHLY_QUESTION}"]
    inspector.select(generation.id).run()
    assert query_log_panel(app).code[0].value == generation.sql
    app.selectbox(key="query_log_inspect").select(run.id).run()
    assert query_log_panel(app).code[0].value == run.sql
    assert any(
        item.value == f"From generation #{generation.id}"
        for item in query_log_panel(app)
        if item.type in ("caption", "markdown", "text")
    )
    download, = [item for item in app.get("download_button") if item.proto.id.endswith("-query_log_download")]
    assert download.proto.label == "Download log (CSV)"
    assert download.proto.id.endswith("-query_log_download")

    assert app.button(key="query_log_clear").disabled
    confirm = app.checkbox(key="query_log_clear_confirm")
    assert confirm.label == "I understand this permanently deletes all 2 entries"
    confirm.check().run()
    assert not app.button(key="query_log_clear").disabled
    app.button(key="query_log_clear").click().run()

    assert not app.exception
    assert log.count() == 0
    panel = query_log_panel(app)
    assert panel.label == "Query log · 0 entries"
    assert panel.proto.expanded
    assert "Cleared 2 entries." in [item.value for item in panel.success]
    assert "No queries logged yet. Generate SQL to start the log." in [item.value for item in panel.caption]
    assert_monthly_results(app)


def test_log_storage_failure_leaves_analysis_working(monkeypatch, tmp_path):
    broken_path = tmp_path / "log.sqlite3"
    broken_path.mkdir()
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(broken_path))
    monkeypatch.setenv("BI_QUERY_LOG", "on")
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)
    assert_monthly_results(app)

    panel = open_query_log(app)
    assert [item.value for item in panel.warning] == [
        "The query log could not be written. Check BI_QUERY_LOG_PATH."
    ]
    assert not panel.dataframe
    assert not panel.caption


def test_disabled_logging_hides_panel_and_caption_and_creates_no_file(monkeypatch, tmp_path):
    monkeypatch.setenv("BI_QUERY_LOG", "off")
    monkeypatch.delenv("BI_QUERY_LOG_PATH", raising=False)
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)

    assert_monthly_results(app)
    assert not (tmp_path / "query_log.sqlite3").exists()
    assert not any(panel.label.startswith("Query log") for panel in app.expander)
    assert LOG_CAPTION not in [item.value for item in app.sidebar.caption]


def test_query_log_inspector_shows_run_feedback_without_changing_columns(monkeypatch, tmp_path, log):
    app = start_app(monkeypatch, tmp_path)
    generate_and_run_monthly(app)
    run, _ = log.recent()
    log.record_feedback(run.id, "up", run.session_id)
    log.record_feedback(run.id, "down", run.session_id)

    panel = open_query_log(app)
    assert panel.dataframe[0].value.columns.tolist() == [
        "Time", "Event", "Question", "Mode", "Outcome", "Rows", "ms",
    ]
    assert "Feedback: Not right" in [item.value for item in panel.caption]
