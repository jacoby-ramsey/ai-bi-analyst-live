from pathlib import Path

import pandas as pd
from streamlit.testing.v1 import AppTest

from bi_analyst.query_log import QueryLog
from bi_analyst.sources import ColumnInfo, Relationship, SchemaSnapshot, SourceError, TableInfo
from bi_analyst.storage import QueryResult


ROOT = Path(__file__).resolve().parents[1]


def fake_snapshot():
    tables = (
        TableInfo("sales", "categories", (
            ColumnInfo("category_id", "integer", "INTEGER", nullable=False, primary_key=True),
            ColumnInfo("name", "text", "TEXT", nullable=False),
        ), approx_rows=4),
        TableInfo("sales", "order_items", (
            ColumnInfo("order_item_id", "integer", "INTEGER", nullable=False, primary_key=True),
            ColumnInfo("order_id", "integer", "INTEGER", nullable=False),
            ColumnInfo("product_id", "integer", "INTEGER", nullable=False),
            ColumnInfo("units", "integer", "INTEGER", nullable=False),
            ColumnInfo("revenue", "numeric(12,2)", "REAL", nullable=False),
        ), comment="Line items", approx_rows=24),
        TableInfo("sales", "orders", (
            ColumnInfo("order_id", "integer", "INTEGER", nullable=False, primary_key=True),
            ColumnInfo("order_date", "date", "DATE", nullable=False),
            ColumnInfo("region_id", "integer", "INTEGER", nullable=False),
        ), approx_rows=24),
        TableInfo("sales", "products", (
            ColumnInfo("product_id", "integer", "INTEGER", nullable=False, primary_key=True),
            ColumnInfo("category_id", "integer", "INTEGER", nullable=False),
            ColumnInfo("unit_cost", "numeric(10,2)", "REAL", nullable=False),
        ), approx_rows=4),
        TableInfo("sales", "regions", (
            ColumnInfo("region_id", "integer", "INTEGER", nullable=False, primary_key=True),
            ColumnInfo("name", "text", "TEXT", nullable=False),
        ), approx_rows=3),
    )
    return SchemaSnapshot(
        dialect="postgresql",
        server_version="16.15",
        default_schema="sales",
        tables=tables,
        relationships=(
            Relationship("order_items", ("order_id",), "orders", ("order_id",)),
            Relationship("order_items", ("product_id",), "products", ("product_id",)),
            Relationship("orders", ("region_id",), "regions", ("region_id",)),
            Relationship("products", ("category_id",), "categories", ("category_id",)),
        ),
        fingerprint="fake-postgres-fingerprint",
    )


class FakePostgresSource:
    key = "postgres"
    dialect = "postgresql"
    display_target = "readonly@localhost:5433/bi_demo"
    timeout_seconds = 5.0
    execution_label = "Executed in PostgreSQL 16.15 · read-only"

    def __init__(self, url, schema, *, label=None, timeout_seconds=5.0, fail=False):
        self.label = label or f"Postgres ({schema})"
        self._timeout_seconds = float(timeout_seconds)
        self.fail = fail
        self.last_error = None
        self._snapshot = None

    @property
    def timeout_seconds(self):
        return self._timeout_seconds

    def snapshot(self):
        return self._snapshot

    def refresh(self):
        if self.fail:
            self.last_error = "Could not connect to test database."
            raise SourceError(self.last_error)
        self.last_error = None
        self._snapshot = fake_snapshot()
        return self._snapshot

    def validate(self, sql, fingerprint):
        assert fingerprint == fake_snapshot().fingerprint

    def run(self, sql, fingerprint, **kwargs):
        assert fingerprint == fake_snapshot().fingerprint
        return QueryResult(
            pd.DataFrame({"category": ["Electronics", "Furniture"], "total_revenue": [109_200, 76_500]}),
            elapsed_ms=2.5,
            truncated=False,
            row_limit=500,
        )

    def preview(self, table, rows=8):
        return pd.DataFrame({"product_id": [1, 2], "unit_cost": [180.0, 9.0]})


def start_postgres_app(monkeypatch, tmp_path, label, *, fail=False, api_key="", logging=False):
    monkeypatch.setenv("BI_DATABASE_PATH", str(tmp_path / "ui.sqlite3"))
    monkeypatch.setenv("BI_POSTGRES_URL", f"postgresql://readonly@localhost:5433/{label.replace(' ', '_')}")
    monkeypatch.setenv("BI_POSTGRES_SCHEMA", "sales")
    monkeypatch.setenv("BI_POSTGRES_LABEL", label)
    monkeypatch.setenv("BI_POSTGRES_TIMEOUT", "5")
    monkeypatch.setenv("UMICH_OPENAI_API_KEY", api_key)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("BI_QUERY_LOG", "on" if logging else "off")
    monkeypatch.setenv("BI_QUERY_LOG_PATH", str(tmp_path / "query_log.sqlite3"))

    monkeypatch.setattr(
        "bi_analyst.sources.postgres_source.PostgresSource",
        lambda url, schema, *, label=None, timeout_seconds=5.0: FakePostgresSource(
            url, schema, label=label, timeout_seconds=timeout_seconds, fail=fail,
        ),
    )
    return AppTest.from_file(ROOT / "app.py", default_timeout=30).run()


def choose_postgres(app, label):
    app.radio(key="data_source").set_value(label).run()
    assert not app.exception
    return app


def test_unconfigured_app_has_no_data_source_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("BI_POSTGRES_URL", "")
    monkeypatch.setenv("BI_DATABASE_PATH", str(tmp_path / "ui.sqlite3"))
    app = AppTest.from_file(ROOT / "app.py", default_timeout=30).run()
    assert not app.exception
    assert not any(radio.label == "Data source" for radio in app.radio)
    assert app.button(key="load_sample")


def test_database_switch_shows_schema_relationships_and_preview(monkeypatch, tmp_path):
    label = "Fake Postgres panel"
    app = start_postgres_app(monkeypatch, tmp_path, label)
    assert app.radio(key="data_source").options == ["Uploaded CSV", label]
    choose_postgres(app, label)

    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Tables"] == "5"
    assert metrics["Relationships"] == "4"
    assert "orders · ≈24 rows" in [expander.label for expander in app.expander]
    assert app.selectbox(key="postgres_preview_table").options == [
        "categories", "order_items", "orders", "products", "regions",
    ]
    assert any(frame.value.columns.tolist() == ["From", "To"] for frame in app.dataframe)
    assert any(frame.value.columns.tolist() == ["product_id", "unit_cost"] for frame in app.dataframe)
    assert any("Preview runs in your database. It is never sent to the AI." in item.value for item in app.caption)


def test_database_mode_is_connected_ai_and_requires_a_key(monkeypatch, tmp_path):
    label = "Fake Postgres mode"
    app = choose_postgres(start_postgres_app(monkeypatch, tmp_path, label), label)
    assert app.radio(key="mode").disabled
    assert app.radio(key="mode").value == "Connected AI"
    assert any("Database connections use Connected AI." in item.value for item in app.caption)
    assert app.text_area(key="question").disabled is False
    assert app.button(key="generate").disabled


def test_postgres_generate_run_and_query_log_use_source_label(monkeypatch, tmp_path):
    label = "Fake Postgres query"
    app = start_postgres_app(monkeypatch, tmp_path, label, api_key="test-only", logging=True)
    app = choose_postgres(app, label)

    from types import SimpleNamespace
    from unittest.mock import MagicMock

    mock_client = MagicMock()
    mock_client.responses.create.return_value = SimpleNamespace(output_text=json_sql())
    context = MagicMock()
    context.__enter__.return_value = mock_client
    monkeypatch.setattr("bi_analyst.generation.OpenAI", MagicMock(return_value=context))

    app.text_area(key="question").input("What was our profit by category?").run()
    app.button(key="generate").click().run()
    assert not app.exception
    assert "JOIN" in app.code[0].value
    app.button(key="run_query").click().run()
    assert not app.exception
    assert any("Executed in PostgreSQL 16.15 · read-only" in item.value for item in app.caption)
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Top category"] == "Electronics"
    assert metrics["Top revenue"] == "109,200"

    log = QueryLog(tmp_path / "query_log.sqlite3")
    run, generation = log.recent()
    assert run.source_key == generation.source_key == "postgres"
    assert run.dataset_name == generation.dataset_name == label
    assert run.event == "run" and generation.event == "generate"


def json_sql():
    import json

    return json.dumps({"sql": "SELECT c.name AS category, SUM(oi.revenue - oi.units * p.unit_cost) AS total_revenue "
                            "FROM sales.order_items AS oi JOIN sales.products AS p USING (product_id) "
                            "JOIN sales.categories AS c USING (category_id) GROUP BY c.name ORDER BY total_revenue DESC"})


def test_failed_database_connection_has_retry_and_csv_fallback(monkeypatch, tmp_path):
    label = "Fake Postgres unavailable"
    app = start_postgres_app(monkeypatch, tmp_path, label, fail=True)
    app = choose_postgres(app, label)
    assert "Could not connect to test database." in [error.value for error in app.error]
    assert app.button(key="postgres_retry")
    assert app.text_area(key="question").disabled
    app.radio(key="data_source").set_value("Uploaded CSV").run()
    assert not app.exception
    assert app.button(key="load_sample")
