import sqlite3

import pytest

from bi_analyst.storage import DatasetStore, ImportError as CSVImportError, QueryError


def test_dataset_survives_a_new_store_instance(store, retail):
    reopened = DatasetStore(store.path)
    assert reopened.active() == retail
    result = reopened.run_query("SELECT SUM(revenue) AS revenue FROM dataset", retail.dataset_id)
    assert result.frame.iloc[0, 0] == 270_200
    assert reopened.preview(retail).shape == (8, 6)


@pytest.mark.parametrize("content", [
    b"", b" \n", b"date,revenue\n", b"date,revenue\n,,\n", b"date,revenue\n2026-01-01,10,extra\n",
    b'date,revenue\n"unterminated,10\n', b",revenue\nx,10\n", b"date,revenue\nx,\xff\n", b"date,revenue\nx,\x00\n",
])
def test_bad_import_keeps_previous_dataset(store, retail, content):
    with pytest.raises(CSVImportError):
        store.import_csv(content, "invalid.csv")
    assert store.active() == retail
    assert store.run_query("SELECT COUNT(*) AS n FROM dataset", retail.dataset_id).frame.iloc[0, 0] == 24


def test_failed_database_write_rolls_back_replacement(store, retail):
    # Simulate a storage failure after staging the new rows, before replacing the table.
    with sqlite3.connect(store.path) as connection:
        connection.execute("CREATE TABLE audit (value TEXT)")
        connection.execute("CREATE TRIGGER preserve_data BEFORE DELETE ON _dataset_meta BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        connection.execute("CREATE TRIGGER preserve_update BEFORE INSERT ON _dataset_meta BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    with pytest.raises(CSVImportError):
        store.import_csv(b"name,value\nnew,99\n", "new.csv")
    assert store.active() == retail
    assert store.run_query("SELECT COUNT(*) AS n FROM dataset", retail.dataset_id).frame.iloc[0, 0] == 24


def test_headers_are_unique_stable_and_preserve_original_labels(store):
    dataset = store.import_csv(b"Revenue,Revenue,revenue_2,2026 %,rowid\n1,2,3,4,5\n", "duplicate.csv")
    assert [c.name for c in dataset.columns] == ["revenue", "revenue_2", "revenue_2_2", "field_2026", "field_rowid"]
    assert [c.original_name for c in dataset.columns][:2] == ["Revenue", "Revenue"]
    assert store.preview(dataset).columns.is_unique


def test_inference_preserves_identifiers_dates_missing_values_and_real_numbers(store):
    dataset = store.import_csv(
        b"postal code,amount,units,date,note\n00123,10.50,2,2026-01-02,\n00456,2.25,,2026-02-03,NA\n", "types.csv"
    )
    assert [c.kind for c in dataset.columns] == ["TEXT", "REAL", "INTEGER", "DATE", "TEXT"]
    assert dataset.columns[2].null_count == 1
    preview = store.preview(dataset)
    assert preview.iloc[0, 0] == "00123"
    assert preview.iloc[1, 4] == "NA"


def test_quoted_commas_and_unicode_headers_work(store):
    dataset = store.import_csv('Café,説明,amount\n"hello, world",東京,3.5\n'.encode(), "unicode.csv")
    assert [c.name for c in dataset.columns] == ["cafe", "column_2", "amount"]
    assert store.preview(dataset).iloc[0, 0] == "hello, world"


@pytest.mark.parametrize("sql", [
    "DROP TABLE dataset", "DELETE FROM dataset", "UPDATE dataset SET revenue=0", "INSERT INTO dataset VALUES (1)",
    "PRAGMA table_info(dataset)", "ATTACH DATABASE ':memory:' AS other",
    "SELECT * FROM sqlite_master", "SELECT payload FROM _dataset_meta",
    "SELECT * FROM dataset; DELETE FROM dataset", "SELECT load_extension('test')",
    "SELECT randomblob(100000000)", "WITH x AS (SELECT * FROM _dataset_meta) SELECT * FROM x",
    "SELECT * FROM pragma_table_info('dataset')",
])
def test_rejects_writes_other_tables_multiple_statements_and_unsafe_functions(store, retail, sql):
    with pytest.raises(QueryError):
        store.run_query(sql, retail.dataset_id)
    assert store.active() == retail


def test_validation_checks_syntax_and_access_without_executing_query(store, retail):
    store.validate_query("SELECT SUM(revenue) AS total FROM dataset", retail.dataset_id)
    with pytest.raises(QueryError):
        store.validate_query("SELECT missing_field FROM dataset", retail.dataset_id)
    with pytest.raises(QueryError):
        store.validate_query("SELECT * FROM _dataset_meta", retail.dataset_id)


def test_result_cap_reports_truncation(store, retail):
    result = store.run_query("SELECT * FROM dataset", retail.dataset_id, row_limit=5)
    assert len(result.frame) == 5
    assert result.truncated
    assert result.row_limit == 5


def test_long_query_is_interrupted(store, retail):
    sql = """WITH RECURSIVE n(x) AS (
        SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<100000000
    ) SELECT SUM(x) AS total FROM n"""
    with pytest.raises(QueryError, match="runtime limit"):
        store.run_query(sql, retail.dataset_id, timeout_seconds=0.01)


def test_dataset_replacement_invalidates_old_query(store, retail):
    replacement = store.import_csv(b"name,value\nnew,25\n", "replacement.csv")
    assert store.active() == replacement
    with pytest.raises(QueryError, match="dataset changed"):
        store.run_query("SELECT SUM(revenue) FROM dataset", retail.dataset_id)
    assert store.run_query("SELECT value FROM dataset", replacement.dataset_id).frame.iloc[0, 0] == 25


def test_empty_results_are_valid(store, retail):
    result = store.run_query("SELECT category, revenue FROM dataset WHERE revenue < 0", retail.dataset_id)
    assert result.frame.empty
    assert result.frame.columns.tolist() == ["category", "revenue"]


def test_large_integer_does_not_overflow_and_bad_iso_dates_stay_text(store):
    dataset = store.import_csv(b"number,date\n999999999999999999999999,2026-02-31\n", "edge.csv")
    assert [c.kind for c in dataset.columns] == ["TEXT", "TEXT"]
