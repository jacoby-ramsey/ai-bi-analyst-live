"""Read-only PostgreSQL data source for the analyst."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import uuid
from dataclasses import asdict
from datetime import date, datetime, time as datetime_time
from decimal import Decimal
from urllib.parse import unquote, urlsplit

import pandas as pd
import psycopg
from psycopg import sql as pg_sql

from bi_analyst.storage import RESULT_ROW_LIMIT, QueryError, QueryResult

from .base import ColumnInfo, Dialect, Relationship, SchemaSnapshot, SourceError, TableInfo

_SCHEMA_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_WRITABLE_USER_ERROR = "This database user can change data. Connect with a read-only user (see README)."
_STALE_ERROR = "The data source changed. Generate a new SQL preview before running it."
_UNIQUE_COLUMNS_ERROR = "Each result column needs a unique name. Generate a query with distinct aliases."


def check_statement_text(statement: str) -> str:
    """Apply the simple, deliberately conservative one-statement text check."""
    if not isinstance(statement, str):
        raise QueryError("The query is empty or too long.")
    statement = statement.strip()
    if statement.endswith(";"):
        statement = statement[:-1].rstrip()
    if not statement or len(statement) > 20_000:
        raise QueryError("The query is empty or too long.")
    if ";" in statement:
        raise QueryError("Run one statement at a time.", repairable=False)
    if re.match(r"(?is)^(?:SELECT|WITH)\b", statement) is None:
        raise QueryError("Only SELECT queries can run.", repairable=False)
    return statement


def check_plan(plan, schema: str) -> tuple[str, ...]:
    """Reject plan nodes that read outside the configured schema or write/lock."""
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except (TypeError, ValueError) as exc:
            raise QueryError("PostgreSQL returned an unreadable query plan.", repairable=False) from exc

    nodes: list[dict] = []

    def visit(value) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            if "Node Type" in value:
                nodes.append(value)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child)

    visit(plan)
    if any(node.get("Node Type") in {"ModifyTable", "LockRows"} for node in nodes):
        raise QueryError("This query would change or lock data.", repairable=False)

    outside = {
        f"{node.get('Schema', '<unknown>')}.{node['Relation Name']}"
        for node in nodes
        if "Relation Name" in node and node.get("Schema") != schema
    }
    if outside:
        names = ", ".join(sorted(outside))
        raise QueryError(f"This query reads tables outside the {schema} schema ({names}).")
    return tuple(sorted({
        f"{node['Schema']}.{node['Relation Name']}"
        for node in nodes
        if "Relation Name" in node and node.get("Schema") == schema
    }))


def kind_for_postgres_type(db_type: str) -> str:
    """Map PostgreSQL's formatted type name to the analyst's coarse types."""
    value = db_type.strip().lower()
    if value.startswith(("smallint", "integer", "bigint")):
        return "INTEGER"
    if value.startswith(("numeric", "real", "double precision")):
        return "REAL"
    if value.startswith("date"):
        return "DATE"
    if value.startswith("timestamp"):
        return "DATETIME"
    if value.startswith("boolean"):
        return "BOOLEAN"
    if value.startswith(("text", "character", "uuid")):
        return "TEXT"
    return "OTHER"


def normalize_frame(columns: list[str] | tuple[str, ...], rows) -> pd.DataFrame:
    """Convert psycopg values into stable values suitable for the UI."""
    columns = list(columns)
    rows = list(rows)
    normalized_columns: list[list] = []
    for index in range(len(columns)):
        values = [row[index] for row in rows]
        non_null = [value for value in values if value is not None]

        if any(isinstance(value, Decimal) for value in non_null):
            integral = bool(non_null) and all(_is_whole_number(value) for value in non_null)
            if integral:
                values = [None if value is None else int(value) for value in values]
            else:
                values = [float(value) if isinstance(value, Decimal) else value for value in values]

        datetimes = [value for value in non_null if isinstance(value, datetime)]
        if datetimes:
            date_only = all(value.tzinfo is None and value.time() == datetime_time.min for value in datetimes)
            values = [
                value.strftime("%Y-%m-%d") if date_only and isinstance(value, datetime)
                else value.isoformat(sep=" ", timespec="seconds") if isinstance(value, datetime)
                else value
                for value in values
            ]

        values = [_normalize_value(value) for value in values]
        normalized_columns.append(values)

    frame = pd.DataFrame(
        {name: values for name, values in zip(columns, normalized_columns)},
        columns=columns,
    )
    for name in columns:
        values = [value for value in frame[name].tolist() if value is not None and not pd.isna(value)]
        if values and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            frame[name] = pd.to_numeric(frame[name])
    return frame


def map_query_error(sqlstate: str | None, primary_message: str | None, timeout_seconds: float, schema: str) -> str:
    """Map a PostgreSQL error code to a safe, user-facing message."""
    if sqlstate == "57014":
        return f"The query exceeded the {_seconds_label(timeout_seconds)}-second runtime limit. Try a narrower question."
    if sqlstate in {"42501", "25006"}:
        return f"This query is not allowed. Read only the tables in the {schema} schema."
    if sqlstate in {"42P01", "42703"}:
        return "The database could not find a referenced table or column. Refresh the schema or generate the SQL again."
    detail = (primary_message or "unknown database error")[:300]
    if sqlstate == "42601":
        return f"PostgreSQL could not understand this query: {detail}"
    return f"PostgreSQL could not run this query: {detail}"


class PostgresSource:
    key = "postgres"
    dialect: Dialect = "postgresql"

    def __init__(
        self,
        url: str,
        schema: str = "public",
        *,
        label: str | None = None,
        timeout_seconds: float = 5.0,
    ):
        if not isinstance(url, str) or not url.strip():
            raise SourceError("BI_POSTGRES_URL must be a PostgreSQL connection URL.")
        self.url = url.strip()
        try:
            parsed = urlsplit(self.url)
            port = parsed.port
        except ValueError as exc:
            raise SourceError("BI_POSTGRES_URL must be a valid PostgreSQL connection URL.") from exc
        if parsed.scheme.lower() not in {"postgresql", "postgres"}:
            raise SourceError("BI_POSTGRES_URL must use postgresql:// or postgres://.")
        if not parsed.hostname or not parsed.path.strip("/"):
            raise SourceError("BI_POSTGRES_URL must include a host and database name.")
        if port is not None and not 1 <= port <= 65535:
            raise SourceError("BI_POSTGRES_URL must contain a valid port.")
        if not isinstance(schema, str) or _SCHEMA_PATTERN.fullmatch(schema) is None:
            raise SourceError("BI_POSTGRES_SCHEMA must match ^[A-Za-z_][A-Za-z0-9_]{0,62}$.")
        try:
            timeout_seconds = float(timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise SourceError("BI_POSTGRES_TIMEOUT must be a number from 1 to 30.") from exc
        if not math.isfinite(timeout_seconds) or not 1 <= timeout_seconds <= 30:
            raise SourceError("BI_POSTGRES_TIMEOUT must be a number from 1 to 30.")

        self.schema = schema
        self.label = label.strip() if isinstance(label, str) and label.strip() else f"Postgres ({schema})"
        host = parsed.hostname
        display_host = f"[{host}]" if ":" in host else host
        username = unquote(parsed.username or "")
        database = unquote(parsed.path.lstrip("/"))
        self.display_target = f"{username}@{display_host}:{port or 5432}/{database}"
        self._timeout_seconds = timeout_seconds
        self._snapshot: SchemaSnapshot | None = None
        self.last_error: str | None = None

    @classmethod
    def from_environment(cls) -> PostgresSource | None:
        url = os.getenv("BI_POSTGRES_URL", "").strip()
        if not url:
            return None
        schema = os.getenv("BI_POSTGRES_SCHEMA", "public")
        label = os.getenv("BI_POSTGRES_LABEL")
        timeout = os.getenv("BI_POSTGRES_TIMEOUT", "5")
        try:
            timeout_seconds = float(timeout)
        except (TypeError, ValueError) as exc:
            raise SourceError("BI_POSTGRES_TIMEOUT must be a number from 1 to 30.") from exc
        return cls(url, schema, label=label, timeout_seconds=timeout_seconds)

    def _connect(self):
        return psycopg.connect(
            self.url,
            autocommit=True,
            connect_timeout=5,
            application_name="ai-bi-analyst",
            options=f"-c search_path={self.schema}",
        )

    def snapshot(self) -> SchemaSnapshot | None:
        return self._snapshot

    def refresh(self) -> SchemaSnapshot:
        try:
            snapshot = self._read_snapshot()
        except SourceError as exc:
            self._snapshot = None
            self.last_error = str(exc)
            raise
        except psycopg.OperationalError as exc:
            error = SourceError(self._connection_error_message(exc))
            self._snapshot = None
            self.last_error = str(error)
            raise error from exc
        except psycopg.Error as exc:
            error = SourceError(f"Could not read the schema for {self.label}. Check the database permissions and schema name.")
            self._snapshot = None
            self.last_error = str(error)
            raise error from exc
        self._snapshot = snapshot
        self.last_error = None
        return snapshot

    def _read_snapshot(self) -> SchemaSnapshot:
        with self._connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
                row = cursor.fetchone()
                is_superuser = bool(row and row[0])

                cursor.execute(
                    """SELECT EXISTS (
                           SELECT 1
                           FROM pg_class c
                           JOIN pg_namespace n ON n.oid = c.relnamespace
                           WHERE n.nspname = %s
                             AND c.relkind IN ('r', 'p')
                             AND has_table_privilege(current_user, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE')
                       )""",
                    (self.schema,),
                )
                can_write_tables = bool(cursor.fetchone()[0])

                cursor.execute(
                    "SELECT has_schema_privilege(current_user, %s, 'CREATE')",
                    (self.schema,),
                )
                can_create_in_schema = bool(cursor.fetchone()[0])
                if is_superuser or can_write_tables or can_create_in_schema:
                    raise SourceError(_WRITABLE_USER_ERROR)

                cursor.execute(
                    """SELECT c.relname, c.relkind IN ('v','m') AS is_view,
                              obj_description(c.oid, 'pg_class') AS comment,
                              CASE WHEN c.reltuples < 0 THEN NULL ELSE c.reltuples::bigint END AS approx_rows
                       FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE n.nspname = %s AND c.relkind IN ('r','p','v','m')
                         AND has_table_privilege(c.oid, 'SELECT')
                       ORDER BY c.relname""",
                    (self.schema,),
                )
                table_rows = cursor.fetchall()
                readable_names = {row[0] for row in table_rows}
                if not table_rows:
                    raise SourceError(f"No readable tables were found in schema {self.schema}.")

                cursor.execute(
                    """SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) AS db_type,
                              NOT a.attnotnull AS nullable, col_description(c.oid, a.attnum) AS comment,
                              EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisprimary
                                      AND a.attnum = ANY(i.indkey)) AS pk
                       FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                       JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE n.nspname = %s AND a.attnum > 0 AND NOT a.attisdropped
                         AND c.relkind IN ('r','p','v','m')
                       ORDER BY c.relname, a.attnum""",
                    (self.schema,),
                )
                column_rows = cursor.fetchall()

                cursor.execute(
                    """SELECT cl.relname, array_agg(a.attname ORDER BY k.ord), fn.nspname, fc.relname,
                              array_agg(fa.attname ORDER BY k.ord)
                       FROM pg_constraint con
                       JOIN pg_class cl ON cl.oid = con.conrelid
                       JOIN pg_namespace n ON n.oid = cl.relnamespace
                       JOIN pg_class fc ON fc.oid = con.confrelid
                       JOIN pg_namespace fn ON fn.oid = fc.relnamespace
                       CROSS JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS k(col, fcol, ord)
                       JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.col
                       JOIN pg_attribute fa ON fa.attrelid = con.confrelid AND fa.attnum = k.fcol
                       WHERE con.contype = 'f' AND n.nspname = %s
                       GROUP BY con.oid, cl.relname, fn.nspname, fc.relname
                       ORDER BY cl.relname""",
                    (self.schema,),
                )
                relationship_rows = cursor.fetchall()

                cursor.execute("SHOW server_version")
                version_row = cursor.fetchone()
                server_version = str(version_row[0]).split()[0]

        columns_by_table: dict[str, list[ColumnInfo]] = {name: [] for name in readable_names}
        for table_name, column_name, db_type, nullable, comment, primary_key in column_rows:
            if table_name not in readable_names:
                continue
            columns_by_table[table_name].append(ColumnInfo(
                name=column_name,
                db_type=db_type,
                kind=kind_for_postgres_type(db_type),
                nullable=bool(nullable),
                primary_key=bool(primary_key),
                comment=comment[:300] if comment else None,
            ))

        tables = tuple(
            TableInfo(
                schema=self.schema,
                name=name,
                columns=tuple(columns_by_table[name]),
                is_view=bool(is_view),
                comment=comment[:300] if comment else None,
                approx_rows=approx_rows,
            )
            for name, is_view, comment, approx_rows in table_rows
        )
        relationships = tuple(
            Relationship(
                from_table=from_table,
                from_columns=tuple(from_columns),
                to_table=to_table,
                to_columns=tuple(to_columns),
            )
            for from_table, from_columns, to_schema, to_table, to_columns in relationship_rows
            if to_schema == self.schema and from_table in readable_names and to_table in readable_names
        )
        snapshot = SchemaSnapshot(
            dialect="postgresql",
            server_version=server_version,
            default_schema=self.schema,
            tables=tables,
            relationships=relationships,
        )
        fingerprint_payload = asdict(snapshot)
        fingerprint_payload.pop("fingerprint", None)
        canonical = json.dumps(fingerprint_payload, sort_keys=True).encode("utf-8")
        fingerprint = hashlib.sha256(canonical).hexdigest()
        return SchemaSnapshot(
            dialect=snapshot.dialect,
            server_version=snapshot.server_version,
            default_schema=snapshot.default_schema,
            tables=snapshot.tables,
            relationships=snapshot.relationships,
            fingerprint=fingerprint,
        )

    def _connection_error_message(self, error: psycopg.OperationalError) -> str:
        sqlstate = getattr(error, "sqlstate", None) or getattr(getattr(error, "diag", None), "sqlstate", None)
        if sqlstate in {"28P01", "28000"}:
            return "The database rejected the username or password in BI_POSTGRES_URL."
        if sqlstate == "3D000":
            return "The database in BI_POSTGRES_URL does not exist."
        return f"Could not connect to {self.label}. Check that the server is running and BI_POSTGRES_URL is correct."

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    @property
    def execution_label(self) -> str:
        version = self._snapshot.server_version if self._snapshot else ""
        return f"Executed in PostgreSQL {version} · read-only".replace("PostgreSQL  ·", "PostgreSQL ·")

    def _check_fingerprint(self, fingerprint: str) -> None:
        if self._snapshot is None or fingerprint != self._snapshot.fingerprint:
            raise QueryError(_STALE_ERROR, repairable=False)

    def _explain(self, statement: str, timeout_seconds: float) -> tuple[str, ...]:
        milliseconds = _timeout_milliseconds(timeout_seconds)
        try:
            with self._connect() as connection:
                with connection.transaction(force_rollback=True):
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION READ ONLY")
                        cursor.execute(f"SET LOCAL statement_timeout = '{milliseconds}ms'")
                        cursor.execute(f"EXPLAIN (VERBOSE, FORMAT JSON) {statement}")
                        plan = cursor.fetchone()[0]
            return check_plan(plan, self.schema)
        except QueryError:
            raise
        except psycopg.Error as exc:
            raise self._query_error(exc, timeout_seconds) from exc

    def _query_error(self, error: psycopg.Error, timeout_seconds: float) -> QueryError:
        sqlstate = getattr(error, "sqlstate", None) or getattr(getattr(error, "diag", None), "sqlstate", None)
        diagnostic = getattr(error, "diag", None)
        primary = getattr(diagnostic, "message_primary", None)
        hint = getattr(diagnostic, "message_hint", None)
        detail = None
        if primary:
            detail = (primary + (f" Hint: {hint}" if hint else ""))[:300]
        if isinstance(error, psycopg.OperationalError) and not sqlstate:
            return QueryError(
                f"Could not connect to {self.label}. Check that the server is running and BI_POSTGRES_URL is correct.",
                repairable=False,
                detail=detail,
            )
        return QueryError(
            map_query_error(sqlstate, primary, timeout_seconds, self.schema),
            repairable=sqlstate not in {"57014", "25006"},
            detail=detail,
        )

    def _validate(self, statement: str, fingerprint: str, timeout_seconds: float) -> str:
        self._check_fingerprint(fingerprint)
        statement = check_statement_text(statement)
        self._explain(statement, timeout_seconds)
        return statement

    def validate(self, sql: str, fingerprint: str) -> tuple[str, ...]:
        self._check_fingerprint(fingerprint)
        statement = check_statement_text(sql)
        return self._explain(statement, self.timeout_seconds)

    def run(
        self,
        sql: str,
        fingerprint: str,
        *,
        row_limit: int = RESULT_ROW_LIMIT,
        timeout_seconds: float | None = None,
        parameters: tuple = (),
    ) -> QueryResult:
        if parameters:
            raise QueryError("Bound parameters are not supported for database connections.")
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        statement = self._validate(sql, fingerprint, timeout)
        milliseconds = _timeout_milliseconds(timeout)
        started = time.perf_counter()
        try:
            with self._connect() as connection:
                with connection.transaction(force_rollback=True):
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION READ ONLY")
                        cursor.execute(f"SET LOCAL statement_timeout = '{milliseconds}ms'")
                    with connection.cursor(name=f"ai_bi_{uuid.uuid4().hex}") as cursor:
                        cursor.execute(statement)
                        columns = [column.name for column in cursor.description]
                        if len(columns) != len(set(columns)):
                            raise QueryError(_UNIQUE_COLUMNS_ERROR)
                        rows = cursor.fetchmany(row_limit + 1)
            frame = normalize_frame(columns, rows[:row_limit])
            return QueryResult(
                frame=frame,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                truncated=len(rows) > row_limit,
                row_limit=row_limit,
            )
        except QueryError:
            raise
        except psycopg.Error as exc:
            raise self._query_error(exc, timeout) from exc

    def preview(self, table: str, rows: int = 8) -> pd.DataFrame:
        snapshot = self._snapshot
        table_name = table.split(".", 1)[1] if table.startswith(f"{self.schema}.") else table
        if snapshot is None or table_name not in {item.name for item in snapshot.tables}:
            raise QueryError("Unknown table.")
        if "." in table_name:
            raise QueryError("Unknown table.")
        rows = max(0, int(rows))
        query = pg_sql.SQL("SELECT * FROM {}.{} LIMIT {}").format(
            pg_sql.Identifier(self.schema), pg_sql.Identifier(table_name), pg_sql.Literal(rows),
        )
        milliseconds = _timeout_milliseconds(self.timeout_seconds)
        try:
            with self._connect() as connection:
                with connection.transaction(force_rollback=True):
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION READ ONLY")
                        cursor.execute(f"SET LOCAL statement_timeout = '{milliseconds}ms'")
                    with connection.cursor() as cursor:
                        cursor.execute(query)
                        columns = [column.name for column in cursor.description]
                        if len(columns) != len(set(columns)):
                            raise QueryError(_UNIQUE_COLUMNS_ERROR)
                        values = cursor.fetchall()
            return normalize_frame(columns, values)
        except QueryError:
            raise
        except psycopg.Error as exc:
            raise self._query_error(exc, self.timeout_seconds) from exc


def _normalize_value(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, uuid.UUID) or isinstance(value, (dict, list)):
        return str(value)
    if isinstance(value, (bytes, memoryview)):
        return f"<binary {value.nbytes if isinstance(value, memoryview) else len(value)} bytes>"
    if isinstance(value, Decimal):
        return float(value)
    return value


def _is_whole_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value) and value.is_integer()
    return False


def _timeout_milliseconds(timeout_seconds: float) -> int:
    try:
        seconds = float(timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise QueryError("The runtime limit must be a positive number of seconds.") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise QueryError("The runtime limit must be a positive number of seconds.")
    return max(1, int(seconds * 1000))


def _seconds_label(timeout_seconds: float) -> str:
    return f"{float(timeout_seconds):g}"
