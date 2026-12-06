import os
from pathlib import Path

import psycopg
from psycopg import sql as pg_sql
import pytest

from bi_analyst.sources.postgres_source import PostgresSource
from bi_analyst.sources import SourceError
from bi_analyst.storage import QueryError
from bi_analyst.verification import check_verified, load_verified_cases


pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not os.getenv("BI_TEST_POSTGRES_URL"), reason="BI_TEST_POSTGRES_URL is not configured"),
]


def make_source(url=None):
    return PostgresSource(url or os.environ["BI_TEST_POSTGRES_URL"], "sales")


def test_postgres_schema_contains_only_readable_sales_tables_and_relationships():
    snapshot = make_source().refresh()
    assert [table.name for table in snapshot.tables] == ["categories", "order_items", "orders", "products", "regions"]
    assert len(snapshot.relationships) == 4
    assert "employee_salaries" not in {table.name for table in snapshot.tables}
    columns = {table.name: {column.name: column for column in table.columns} for table in snapshot.tables}
    assert columns["order_items"]["revenue"].kind == "REAL"
    assert columns["orders"]["order_date"].kind == "DATE"
    assert columns["order_items"]["revenue"].comment == "Line revenue before tax"
    assert columns["products"]["unit_cost"].comment == "Cost per unit"


def test_postgres_known_answers_match_seeded_database():
    source = make_source()
    snapshot = source.refresh()
    answers = [
        (
            "SELECT c.name AS category, SUM(oi.revenue) AS total_revenue "
            "FROM sales.order_items AS oi JOIN sales.products AS p USING (product_id) "
            "JOIN sales.categories AS c USING (category_id) GROUP BY c.name ORDER BY total_revenue DESC",
            [("Electronics", 109200), ("Furniture", 76500), ("Office Supplies", 49300), ("Accessories", 35200)],
        ),
        (
            "SELECT to_char(date_trunc('month', o.order_date), 'YYYY-MM') AS month, "
            "SUM(oi.revenue) AS total_revenue FROM sales.order_items AS oi "
            "JOIN sales.orders AS o USING (order_id) GROUP BY month ORDER BY month",
            [("2026-01", 32600), ("2026-02", 38100), ("2026-03", 43300),
             ("2026-04", 44500), ("2026-05", 52300), ("2026-06", 59400)],
        ),
        (
            "SELECT r.name AS region, SUM(oi.revenue) AS total_revenue FROM sales.order_items AS oi "
            "JOIN sales.orders AS o USING (order_id) JOIN sales.regions AS r USING (region_id) "
            "GROUP BY r.name ORDER BY total_revenue DESC",
            [("Central", 95300), ("West", 91800), ("East", 83100)],
        ),
        (
            "SELECT c.name AS category, SUM(oi.revenue - oi.units * p.unit_cost) AS profit "
            "FROM sales.order_items AS oi JOIN sales.products AS p USING (product_id) "
            "JOIN sales.categories AS c USING (category_id) GROUP BY c.name ORDER BY profit DESC",
            [("Electronics", 46560), ("Furniture", 30510), ("Office Supplies", 27115), ("Accessories", 19712)],
        ),
        (
            "SELECT p.name AS product, SUM(oi.units) AS total_units FROM sales.order_items AS oi "
            "JOIN sales.products AS p USING (product_id) GROUP BY p.name ORDER BY total_units DESC",
            [("Notebook set", 2465), ("USB-C hub", 704), ("Studio monitor", 348), ("Workstation desk", 219)],
        ),
        ("SELECT SUM(revenue) AS total_revenue FROM sales.order_items", [(270200,)]),
    ]
    for statement, expected in answers:
        result = source.run(statement, snapshot.fingerprint)
        assert list(result.frame.itertuples(index=False, name=None)) == expected


def test_postgres_verified_answer_key_matches_seeded_database():
    root = Path(__file__).resolve().parents[1]
    cases = load_verified_cases(
        root / "evals" / "cases.json",
        root / "evals" / "verified_postgres.json",
        root / "sample_data",
    )
    postgres_cases = [case for case in cases if case.source == "postgres"]
    source = make_source()
    snapshot = source.refresh()
    identity_sql = postgres_cases[0]._identity_sql
    identity_expected = postgres_cases[0]._identity_expect_row

    identity_result = source.run(identity_sql, snapshot.fingerprint)
    assert len(identity_result.frame) == 1
    assert tuple(identity_result.frame.iloc[0].tolist()) == identity_expected
    for case in postgres_cases:
        result = source.run(case.reference_sql, snapshot.fingerprint)
        assert check_verified(case, result.frame) == (True, None)


@pytest.mark.parametrize("statement", [
    "SELECT * FROM internal.employee_salaries",
    "SELECT (SELECT COUNT(*) FROM internal.employee_salaries) AS n",
    "SELECT rolname FROM pg_roles",
    "SELECT table_name FROM information_schema.tables",
    "WITH d AS (DELETE FROM sales.orders RETURNING *) SELECT count(*) FROM d",
    "SELECT * FROM sales.orders FOR UPDATE",
    "DELETE FROM sales.orders",
    "SELECT 1; SELECT 2",
])
def test_postgres_plan_check_rejects_unsafe_queries(statement):
    source = make_source()
    snapshot = source.refresh()
    with pytest.raises(QueryError):
        source.validate(statement, snapshot.fingerprint)


def test_postgres_plan_check_accepts_join_and_safe_cte_name():
    source = make_source()
    snapshot = source.refresh()
    tables = source.validate(
        "SELECT oi.order_id FROM sales.order_items oi "
        "JOIN sales.products p USING (product_id) JOIN sales.categories c USING (category_id)",
        snapshot.fingerprint,
    )
    assert tables == ("sales.categories", "sales.order_items", "sales.products")
    source.validate(
        "WITH employee_salaries AS (SELECT category_id FROM sales.categories) "
        "SELECT count(*) FROM employee_salaries",
        snapshot.fingerprint,
    )


def test_database_user_cannot_write_when_bypassing_app_checks():
    url = os.environ["BI_TEST_POSTGRES_URL"]
    with psycopg.connect(url) as connection:
        connection.execute("SET TRANSACTION READ WRITE")
        with pytest.raises(psycopg.Error) as error:
            connection.execute("DELETE FROM sales.orders")
        assert error.value.sqlstate == "42501"
    with psycopg.connect(url) as connection:
        assert connection.execute("SELECT count(*) FROM sales.orders").fetchone()[0] == 24


def test_postgres_query_timeout_is_reported():
    source = make_source()
    snapshot = source.refresh()
    with pytest.raises(QueryError, match="query exceeded the 0.5-second runtime limit"):
        source.run("SELECT pg_sleep(3)", snapshot.fingerprint, timeout_seconds=0.5)


def test_postgres_row_cap_reports_truncation():
    source = make_source()
    snapshot = source.refresh()
    result = source.run(
        "SELECT a.order_item_id AS left_id, b.order_item_id AS right_id "
        "FROM sales.order_items AS a CROSS JOIN sales.order_items AS b",
        snapshot.fingerprint,
        row_limit=500,
    )
    assert len(result.frame) == 500
    assert result.truncated


def test_postgres_stale_fingerprint_is_rejected_by_validate_and_run():
    source = make_source()
    snapshot = source.refresh()
    for operation in (source.validate, source.run):
        with pytest.raises(QueryError, match="data source changed"):
            operation("SELECT 1", "not-the-current-fingerprint")


@pytest.mark.skipif(not os.getenv("BI_TEST_POSTGRES_ADMIN_URL"), reason="BI_TEST_POSTGRES_ADMIN_URL is not configured")
def test_postgres_refuses_a_writable_account():
    source = make_source(os.environ["BI_TEST_POSTGRES_ADMIN_URL"])
    with pytest.raises(SourceError, match="This database user can change data"):
        source.refresh()


@pytest.mark.skipif(not os.getenv("BI_TEST_POSTGRES_ADMIN_URL"), reason="BI_TEST_POSTGRES_ADMIN_URL is not configured")
def test_postgres_fingerprint_tracks_comment_changes_and_restores_them():
    admin_url = os.environ["BI_TEST_POSTGRES_ADMIN_URL"]
    source = make_source()
    original_snapshot = source.refresh()
    original_fingerprint = original_snapshot.fingerprint
    with psycopg.connect(admin_url, autocommit=True) as admin:
        original_comment = admin.execute(
            "SELECT col_description('sales.products'::regclass, "
            "(SELECT attnum FROM pg_attribute WHERE attrelid = 'sales.products'::regclass AND attname = 'unit_cost'))"
        ).fetchone()[0]
        try:
            admin.execute(pg_sql.SQL("COMMENT ON COLUMN sales.products.unit_cost IS {}").format(
                pg_sql.Literal("temporary integration-test comment"),
            ))
            changed_snapshot = source.refresh()
            assert changed_snapshot.fingerprint != original_fingerprint
            with pytest.raises(QueryError, match="data source changed"):
                source.validate("SELECT 1", original_fingerprint)
        finally:
            admin.execute(pg_sql.SQL("COMMENT ON COLUMN sales.products.unit_cost IS {}").format(
                pg_sql.Literal(original_comment),
            ))
    restored_snapshot = source.refresh()
    assert restored_snapshot.fingerprint == original_fingerprint


def test_postgres_preview_normalizes_numeric_values():
    source = make_source()
    source.refresh()
    frame = source.preview("products")
    assert len(frame) == 4
    assert pd_numeric(frame["unit_cost"])


def pd_numeric(series):
    import pandas as pd

    return pd.api.types.is_numeric_dtype(series)
