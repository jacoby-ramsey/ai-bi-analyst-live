from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import pandas as pd

from bi_analyst.storage import RESULT_ROW_LIMIT, QueryResult

Dialect = Literal["sqlite", "postgresql", "mysql"]
Kind = Literal["INTEGER", "REAL", "TEXT", "DATE", "DATETIME", "BOOLEAN", "OTHER"]


class SourceError(ValueError):
    """Readable failure to open or describe a source. The message is safe to display."""


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    db_type: str
    kind: Kind
    nullable: bool = True
    primary_key: bool = False
    comment: str | None = None
    original_name: str | None = None

    @property
    def numeric(self) -> bool:
        return self.kind in {"INTEGER", "REAL"}


@dataclass(frozen=True)
class TableInfo:
    schema: str
    name: str
    columns: tuple[ColumnInfo, ...]
    is_view: bool = False
    comment: str | None = None
    approx_rows: int | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass(frozen=True)
class SchemaSnapshot:
    dialect: Dialect
    server_version: str | None
    default_schema: str
    tables: tuple[TableInfo, ...]
    fingerprint: str = ""

    def for_llm(self) -> dict:
        """Schema payload for the AI. Never rows, values, counts, hosts or users."""
        if self.dialect == "sqlite":
            # Preserve the legacy CSV schema shape and key order.
            (table,) = self.tables
            return {
                "table": table.name,
                "columns": [
                    {"name": c.name, "original_header": c.original_name, "type": c.kind}
                    for c in table.columns
                ],
            }
        raise NotImplementedError("Only the CSV (sqlite) source exists.")


@runtime_checkable
class DataSource(Protocol):
    key: str
    label: str
    dialect: Dialect

    def snapshot(self) -> SchemaSnapshot | None:
        """Return the cached schema without I/O, or None when no data is loaded."""
        ...

    def refresh(self) -> SchemaSnapshot | None:
        """Re-read the source and cache its schema."""
        ...

    def validate(self, sql: str, fingerprint: str) -> None: ...

    def run(
        self, sql: str, fingerprint: str, *, row_limit: int = RESULT_ROW_LIMIT,
        timeout_seconds: float | None = None, parameters: tuple = (),
    ) -> QueryResult:
        """Run a read-only query with optional bound values."""
        ...

    def preview(self, table: str, rows: int = 8) -> pd.DataFrame: ...

    @property
    def timeout_seconds(self) -> float: ...

    @property
    def execution_label(self) -> str: ...
