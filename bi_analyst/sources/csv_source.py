import sqlite3
from pathlib import Path
from typing import cast

import pandas as pd

from bi_analyst.storage import (
    QUERY_TIMEOUT_SECONDS,
    RESULT_ROW_LIMIT,
    TABLE_NAME,
    Dataset,
    DatasetStore,
    QueryError,
    QueryResult,
)

from .base import ColumnInfo, Dialect, Kind, SchemaSnapshot, SourceError, TableInfo

OPEN_ERROR = "The saved dataset could not be opened. Check BI_DATABASE_PATH and the database file permissions."


def snapshot_from_dataset(dataset: Dataset) -> SchemaSnapshot:
    columns = tuple(
        ColumnInfo(
            name=column.name,
            db_type="TEXT" if column.kind == "DATE" else column.kind,
            kind=cast(Kind, column.kind),
            original_name=column.original_name,
        )
        for column in dataset.columns
    )
    return SchemaSnapshot(
        dialect="sqlite",
        server_version=sqlite3.sqlite_version,
        default_schema="main",
        tables=(TableInfo(schema="main", name=TABLE_NAME, columns=columns, approx_rows=dataset.row_count),),
        fingerprint=dataset.dataset_id,
    )


class CsvSqliteSource:
    key = "csv"
    label = "Uploaded CSV"
    dialect: Dialect = "sqlite"

    def __init__(self, path: Path | str):
        self.store = DatasetStore(path)
        self._dataset: Dataset | None = None
        self._snapshot: SchemaSnapshot | None = None
        self.refresh()

    @property
    def dataset(self) -> Dataset | None:
        return self._dataset

    def snapshot(self) -> SchemaSnapshot | None:
        return self._snapshot

    def refresh(self) -> SchemaSnapshot | None:
        try:
            dataset = self.store.active()
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise SourceError(OPEN_ERROR) from exc
        snapshot = snapshot_from_dataset(dataset) if dataset is not None else None
        self._dataset = dataset
        self._snapshot = snapshot
        return snapshot

    def validate(self, sql: str, fingerprint: str) -> tuple[str, ...]:
        self.store.validate_query(sql, fingerprint)
        return ("dataset",)

    def run(
        self, sql: str, fingerprint: str, *, row_limit: int = RESULT_ROW_LIMIT,
        timeout_seconds: float | None = None, parameters: tuple = (),
    ) -> QueryResult:
        return self.store.run_query(
            sql, fingerprint, row_limit=row_limit, parameters=parameters,
            timeout_seconds=QUERY_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds,
        )

    def preview(self, table: str, rows: int = 8) -> pd.DataFrame:
        if table not in (f"main.{TABLE_NAME}", TABLE_NAME):
            raise QueryError("Unknown table.")
        if self._dataset is None:
            raise QueryError("Upload a dataset before running a query.")
        return self.store.preview(self._dataset, rows)

    @property
    def timeout_seconds(self) -> float:
        return QUERY_TIMEOUT_SECONDS

    @property
    def execution_label(self) -> str:
        return "Executed locally in SQLite"

    def import_csv(self, content: bytes, filename: str) -> Dataset:
        dataset = self.store.import_csv(content, filename)
        self.refresh()
        return dataset
