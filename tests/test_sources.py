import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pandas.testing import assert_frame_equal

from bi_analyst.generation import SYSTEM_PROMPT, LLMSettings, build_system_prompt, generate_demo, generate_with_llm
from bi_analyst.sources import CsvSqliteSource, DataSource, SourceError
from bi_analyst.sources.csv_source import OPEN_ERROR
from bi_analyst.storage import QueryError

ROOT = Path(__file__).resolve().parents[1]
RETAIL_CSV = ROOT / "sample_data" / "retail_sales.csv"


@pytest.fixture
def source(tmp_path):
    return CsvSqliteSource(tmp_path / "analyst.sqlite3")


@pytest.fixture
def retail_source(source):
    source.import_csv(RETAIL_CSV.read_bytes(), RETAIL_CSV.name)
    return source


def test_csv_source_implements_protocol(source):
    assert isinstance(source, DataSource)


def test_empty_source(source):
    assert source.snapshot() is None
    assert source.dataset is None
    with pytest.raises(QueryError, match="Upload a dataset before running a query"):
        source.run("SELECT 1", "x")
    with pytest.raises(QueryError, match="Upload a dataset before running a query"):
        source.preview("main.dataset")


def test_snapshot_mirrors_the_dataset(source):
    dataset = source.import_csv(RETAIL_CSV.read_bytes(), RETAIL_CSV.name)
    assert source.dataset == dataset

    with patch.object(source.store, "active", side_effect=AssertionError("snapshot read the database")):
        snapshot = source.snapshot()
    assert snapshot is not None
    assert snapshot.dialect == "sqlite"
    assert snapshot.server_version == sqlite3.sqlite_version
    assert snapshot.default_schema == "main"
    assert snapshot.fingerprint == dataset.dataset_id
    (table,) = snapshot.tables
    assert table.qualified_name == "main.dataset"
    assert table.approx_rows == 24
    assert [(c.name, c.kind, c.original_name) for c in table.columns] == [
        (c.name, c.kind, c.original_name) for c in dataset.columns
    ]
    assert [c.db_type for c in table.columns] == ["TEXT" if c.kind == "DATE" else c.kind for c in dataset.columns]


def test_snapshot_preserves_legacy_payload(retail_source):
    dataset = retail_source.dataset
    snapshot = retail_source.snapshot()
    assert snapshot is not None and dataset is not None
    assert snapshot.for_llm() == dataset.schema_for_llm()
    assert json.dumps(snapshot.for_llm()) == json.dumps(dataset.schema_for_llm())


def test_llm_request_matches_the_legacy_input_and_prompt(retail_source):
    dataset = retail_source.dataset
    snapshot = retail_source.snapshot()
    assert snapshot is not None and dataset is not None
    question = "How did total revenue change by month where region = 'West'?"
    payload = json.dumps({"schema": dataset.schema_for_llm(), "question": question})
    content = json.dumps({"monthly_trend": {
        "date_column": "date", "metric": "revenue",
        "filters": [{"column": "region", "operator": "=", "value": "West"}],
    }})
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(output_text=content)
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )
    context = MagicMock()
    context.__enter__.return_value = client
    expected = generate_demo(question, dataset)
    assert expected.monthly_trend is not None
    with patch("bi_analyst.generation.OpenAI", return_value=context):
        for api_style in ("responses", "chat_completions"):
            settings = LLMSettings(api_key="test-key", api_style=api_style)
            assert generate_with_llm(question, dataset, settings) == expected
            assert generate_with_llm(question, snapshot, settings) == expected

    responses = client.responses.create.call_args_list
    assert [call.kwargs["input"] for call in responses] == [payload, payload]
    assert [call.kwargs["instructions"] for call in responses] == [SYSTEM_PROMPT, SYSTEM_PROMPT]
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": payload}]
    assert [call.kwargs["messages"] for call in client.chat.completions.create.call_args_list] == [messages, messages]


def test_system_prompt_for_sqlite_is_unchanged():
    assert build_system_prompt("sqlite") == SYSTEM_PROMPT
    with pytest.raises(NotImplementedError):
        build_system_prompt("mysql")


def test_readme_demo_answers_match_the_store(store, retail_source):
    dataset = retail_source.dataset
    snapshot = retail_source.snapshot()
    assert snapshot is not None and dataset is not None
    examples = [
        ("Which five product categories generated the most revenue?", [
            ("Electronics", 109_200), ("Furniture", 76_500), ("Office Supplies", 49_300), ("Accessories", 35_200),
        ]),
        ("How did total revenue change by month?", [
            ("2026-01", 32_600), ("2026-02", 38_100), ("2026-03", 43_300),
            ("2026-04", 44_500), ("2026-05", 52_300), ("2026-06", 59_400),
        ]),
        ("What is the total revenue?", [(270_200,)]),
    ]
    for question, rows in examples:
        sql = generate_demo(question, dataset).sql
        assert sql is not None
        retail_source.validate(sql, snapshot.fingerprint)
        result = retail_source.run(sql, snapshot.fingerprint)
        assert list(result.frame.itertuples(index=False, name=None)) == rows
        assert_frame_equal(result.frame, store.run_query(sql, dataset.dataset_id).frame)


def test_replacing_csv_invalidates_a_validated_query(retail_source):
    previous = retail_source.snapshot()
    assert previous is not None
    sql = "SELECT SUM(revenue) FROM dataset"
    retail_source.validate(sql, previous.fingerprint)
    replacement = retail_source.import_csv(RETAIL_CSV.read_bytes(), RETAIL_CSV.name)

    snapshot = retail_source.snapshot()
    assert snapshot is not None
    assert snapshot.fingerprint == replacement.dataset_id != previous.fingerprint
    with pytest.raises(QueryError) as error:
        retail_source.run(sql, previous.fingerprint)
    assert str(error.value) == "The dataset changed. Generate a new SQL preview before running it."


def test_csv_validate_returns_table_names_for_valid_queries(retail_source):
    snapshot = retail_source.snapshot()
    assert snapshot is not None
    assert retail_source.validate("SELECT SUM(revenue) FROM dataset", snapshot.fingerprint) == ("dataset",)


@pytest.mark.parametrize("sql", [
    "DROP TABLE dataset", "DELETE FROM dataset", "UPDATE dataset SET revenue=0", "INSERT INTO dataset VALUES (1)",
    "PRAGMA table_info(dataset)", "ATTACH DATABASE ':memory:' AS other",
    "SELECT * FROM sqlite_master", "SELECT payload FROM _dataset_meta",
    "SELECT * FROM dataset; DELETE FROM dataset", "SELECT load_extension('test')",
    "SELECT randomblob(100000000)", "WITH x AS (SELECT * FROM _dataset_meta) SELECT * FROM x",
    "SELECT * FROM pragma_table_info('dataset')",
])
def test_source_rejects_the_same_queries_as_the_store(retail_source, sql):
    snapshot = retail_source.snapshot()
    assert snapshot is not None
    with pytest.raises(QueryError):
        retail_source.validate(sql, snapshot.fingerprint)
    with pytest.raises(QueryError):
        retail_source.run(sql, snapshot.fingerprint)


def test_source_preserves_query_limits(retail_source):
    snapshot = retail_source.snapshot()
    assert snapshot is not None
    result = retail_source.run("SELECT a.revenue FROM dataset AS a CROSS JOIN dataset AS b", snapshot.fingerprint)
    assert result.truncated
    assert len(result.frame) == result.row_limit == 500
    assert retail_source.timeout_seconds == 3.0
    assert retail_source.execution_label == "Executed locally in SQLite"


def test_preview_matches_the_store(store, retail_source):
    dataset = retail_source.dataset
    assert dataset is not None
    assert_frame_equal(retail_source.preview("main.dataset"), store.preview(dataset))
    assert_frame_equal(retail_source.preview("dataset", rows=3), store.preview(dataset, rows=3))
    with pytest.raises(QueryError, match=r"^Unknown table\.$"):
        retail_source.preview("other")


def test_corrupt_database_has_a_readable_open_error(tmp_path):
    path = tmp_path / "invalid.sqlite3"
    path.write_bytes(b"This is not a SQLite database.")
    with pytest.raises(SourceError) as error:
        CsvSqliteSource(path)
    assert str(error.value) == OPEN_ERROR


def test_app_uses_the_source_for_query_operations():
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    for direct_storage_access in ("DatasetStore", "store.validate_query", "store.run_query", "store.preview"):
        assert direct_storage_access not in app
