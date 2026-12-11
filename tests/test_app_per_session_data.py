import os
from pathlib import Path
from time import time

from streamlit.testing.v1 import AppTest

from bi_analyst.sources import CsvSqliteSource


ROOT = Path(__file__).resolve().parents[1]


def start_per_session_app(monkeypatch, tmp_path):
    monkeypatch.setenv("BI_PER_SESSION_DATA", "on")
    monkeypatch.setenv("BI_DATABASE_PATH", str(tmp_path / "analyst.sqlite3"))
    monkeypatch.setenv("BI_CONFIRMED_ANSWERS_PATH", str(tmp_path / "shared_confirmed.json"))
    monkeypatch.setenv("BI_QUERY_LOG", "off")
    return AppTest.from_file(ROOT / "app.py", default_timeout=30).run()


def import_session_csv(app, tmp_path, filename, content):
    session_id = app.session_state["log_session_id"]
    database = tmp_path / "sessions" / f"{session_id}.sqlite3"
    CsvSqliteSource(database).import_csv(content, filename)
    app.run()
    return database


def visible_text(app):
    return "\n".join(
        str(item.value)
        for collection in (app.text, app.markdown, app.caption, app.info, app.warning, app.error)
        for item in collection
    )


def test_sessions_load_and_keep_different_datasets_separate(monkeypatch, tmp_path):
    app_a = start_per_session_app(monkeypatch, tmp_path)
    app_b = start_per_session_app(monkeypatch, tmp_path)
    session_a = app_a.session_state["log_session_id"]
    session_b = app_b.session_state["log_session_id"]
    assert session_a != session_b

    database_a = import_session_csv(app_a, tmp_path, "alpha.csv", b"customer,amount\nAlpha,111\n")
    database_b = import_session_csv(
        app_b, tmp_path, "beta.csv", b"customer,amount\nBeta,222\nGamma,333\n",
    )

    text_a = visible_text(app_a)
    text_b = visible_text(app_b)
    assert database_a.is_file() and database_b.is_file()
    assert "alpha.csv" in text_a and "beta.csv" not in text_a
    assert "beta.csv" in text_b and "alpha.csv" not in text_b
    assert app_a.metric[0].value == "1"
    assert app_b.metric[0].value == "2"
    assert not (tmp_path / "analyst.sqlite3").exists()


def test_old_session_files_are_removed_on_app_start(monkeypatch, tmp_path):
    session_directory = tmp_path / "sessions"
    session_directory.mkdir()
    old_time = time() - 25 * 60 * 60
    old_database = session_directory / "old-session.sqlite3"
    old_database.write_bytes(b"stale")
    os.utime(old_database, (old_time, old_time))
    old_confirmed = session_directory / "old-session_confirmed.json"
    old_confirmed.write_text("{}", encoding="utf-8")
    os.utime(old_confirmed, (old_time, old_time))
    recent_database = session_directory / "recent-session.sqlite3"
    recent_database.write_bytes(b"keep")

    app = start_per_session_app(monkeypatch, tmp_path)

    assert not app.exception
    assert not old_database.exists()
    assert not old_confirmed.exists()
    assert recent_database.exists()


def test_confirmed_answers_are_stored_per_session(monkeypatch, tmp_path):
    app = start_per_session_app(monkeypatch, tmp_path)
    session_id = app.session_state["log_session_id"]
    import_session_csv(app, tmp_path, "private.csv", b"category,amount\nA,10\nB,20\n")

    app.text_area(key="question").input("What is the total amount?").run()
    app.button(key="generate").click().run()
    app.button(key="run_query").click().run()
    app.button(key="feedback_up").click().run()
    app.button(key="save_confirmed").click().run()

    expected = tmp_path / "sessions" / f"{session_id}_confirmed.json"
    assert expected.is_file()
    assert not (tmp_path / "shared_confirmed.json").exists()
    assert not app.exception


def test_session_mode_off_uses_shared_database_path(monkeypatch, tmp_path):
    monkeypatch.setenv("BI_PER_SESSION_DATA", "off")
    shared_database = tmp_path / "shared.sqlite3"
    CsvSqliteSource(shared_database).import_csv(b"customer,amount\nShared,12\n", "shared.csv")
    monkeypatch.setenv("BI_DATABASE_PATH", str(shared_database))
    monkeypatch.setenv("BI_QUERY_LOG", "off")

    app = AppTest.from_file(ROOT / "app.py", default_timeout=30).run()

    assert not app.exception
    assert "shared.csv" in visible_text(app)
    assert app.metric[0].value == "1"
    assert shared_database.is_file()
    assert not (tmp_path / "sessions").exists()

    app.button(key="load_sample").click().run()
    assert CsvSqliteSource(shared_database).dataset.filename == "retail_sales.csv"
