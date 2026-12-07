"""Plan monthly sums and compare their periods using the same SQLite scope."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from fractions import Fraction

from .sources import ColumnInfo, DataSource, SchemaSnapshot, TableInfo
from .storage import RESULT_ROW_LIMIT, Column, Dataset, DatasetStore, QueryError, QueryResult, quote_identifier

Number = int | float
FilterValue = str | Number | None
REVENUE_FIELDS = {
    "revenue", "total_revenue", "net_revenue", "gross_revenue", "sales_revenue",
    "sales", "total_sales", "sales_amount", "net_sales", "gross_sales",
}
UNIT_FIELDS = {"units", "total_units", "quantity", "units_sold", "quantity_sold", "qty", "qty_sold"}
PRODUCT_FIELDS = ("product", "product_name", "item", "item_name", "sku", "product_id", "item_id")
TOP_MOVEMENTS = 5


def metric_role(name: str) -> str | None:
    if name in REVENUE_FIELDS:
        return "revenue"
    if name in UNIT_FIELDS:
        return "units"
    return None


def _column(dataset: Dataset | TableInfo, name: str) -> Column | ColumnInfo:
    for column in dataset.columns:
        if column.name == name:
            return column
    raise QueryError(f"Unknown investigation field: {name}.")


@dataclass(frozen=True)
class TrendFilter:
    column: str
    operator: str
    value: FilterValue

    def predicate(self, dataset: Dataset | TableInfo) -> tuple[str, tuple[FilterValue, ...]]:
        column = _column(dataset, self.column)
        field = quote_identifier(column.name)
        operator, value = self.operator, self.value
        if operator == "year":
            if column.kind != "DATE" or not isinstance(value, str) or not re.fullmatch(r"\d{4}", value):
                raise QueryError("A year filter needs an ISO date field and a four-digit year.")
            return f"strftime('%Y', {field}) = ?", (value,)
        if operator not in ("=", "!=", "<", ">", "<=", ">="):
            raise QueryError("Use a supported comparison in the trend filter.")
        if value is None:
            if operator not in ("=", "!="):
                raise QueryError("Compare blank values using equality or inequality.")
            is_null = "IS NULL" if operator == "=" else "IS NOT NULL"
            return f"NULLIF({field}, '') {is_null}", ()
        if (
            type(value) not in (str, int, float)
            or (isinstance(value, str) and "\x00" in value)
            or (type(value) is int and not -(2**63) <= value < 2**63)
            or (type(value) is float and not math.isfinite(value))
        ):
            raise QueryError("The trend filter needs a valid text or numeric value.")
        return f"{field} {operator} ?", (value,)

    def preview(self, dataset: Dataset | TableInfo) -> str:
        sql, bindings = self.predicate(dataset)
        if not bindings:
            return sql
        value = bindings[0]
        literal = "'" + value.replace("'", "''") + "'" if isinstance(value, str) else str(value)
        return sql.removesuffix("?") + literal


@dataclass(frozen=True)
class MonthlyTrend:
    date_column: str
    metric: str
    filters: tuple[TrendFilter, ...] = ()

    @property
    def month_expression(self) -> str:
        return f"strftime('%Y-%m', {quote_identifier(self.date_column)})"

    def sql(self, dataset: Dataset | TableInfo, *, require_role: bool = True) -> str:
        if _column(dataset, self.date_column).kind != "DATE":
            raise QueryError("The monthly investigation needs an ISO date field.")
        if not _column(dataset, self.metric).numeric or (require_role and metric_role(self.metric) is None):
            raise QueryError("The monthly investigation needs a numeric revenue or units field.")
        month = self.month_expression
        predicates = [f"{month} IS NOT NULL", *(item.preview(dataset) for item in self.filters)]
        return (
            f"SELECT {month} AS month,\n"
            f"       SUM({quote_identifier(self.metric)}) AS {quote_identifier('total_' + self.metric)}\n"
            "FROM dataset\nWHERE " + " AND ".join(predicates) + f"\nGROUP BY {month}\nORDER BY month ASC;"
        )


@dataclass(frozen=True)
class InvestigationContext:
    dataset_id: str
    trend: MonthlyTrend
    months: tuple[str, ...]
    periods: tuple[str, str]

    @classmethod
    def from_result(
        cls, dataset: Dataset | SchemaSnapshot, trend: MonthlyTrend, result: QueryResult,
    ) -> InvestigationContext | None:
        months = tuple(sorted({
            month for month in result.frame.get("month", ())
            if isinstance(month, str) and re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month)
        }))
        if len(months) < 2:
            return None
        fingerprint = dataset.dataset_id if isinstance(dataset, Dataset) else dataset.fingerprint
        return cls(fingerprint, trend, months, (months[-2], months[-1]))


@dataclass(frozen=True)
class PeriodTotal:
    rows: int
    missing: int
    amount: Number | None


@dataclass(frozen=True)
class Movement:
    value: str | None
    earlier: Number
    later: Number
    change: Number
    other_count: int = 0

    @property
    def label(self) -> str:
        if self.other_count:
            return "Other"
        if self.value is None:
            return "Unassigned"
        # Distinguish reserved display labels from literal source values.
        if self.value in {"Other", "Unassigned"} or self.value.startswith("Value: "):
            return f"Value: {self.value}"
        return self.value


@dataclass(frozen=True)
class Comparison:
    earlier: PeriodTotal
    later: PeriodTotal
    movements: tuple[Movement, ...] = ()

    @property
    def change(self) -> Number | None:
        if self.earlier.missing or self.later.missing or self.earlier.amount is None or self.later.amount is None:
            return None
        return self.later.amount - self.earlier.amount

    @property
    def growth(self) -> float | None:
        change, baseline = self.change, self.earlier.amount
        return change / baseline if change is not None and baseline > 0 else None


@dataclass(frozen=True)
class PriceVolume:
    earlier_price: Fraction
    later_price: Fraction
    volume_effect: Fraction
    price_effect: Fraction


def categorical_fields(dataset: Dataset) -> tuple[str, ...]:
    return tuple(column.name for column in dataset.columns if column.kind == "TEXT")


def product_field(dataset: Dataset) -> str | None:
    fields = categorical_fields(dataset)
    return next((field for field in PRODUCT_FIELDS if field in fields), None)


def price_volume_fields(dataset: Dataset, metric: str) -> tuple[str, str] | None:
    metric_kind = metric_role(metric)
    if metric_kind is None:
        return None
    by_role = {"revenue": [], "units": []}
    for column in dataset.columns:
        role = metric_role(column.name)
        if role and (column.numeric or column.null_count == dataset.row_count):
            by_role[role].append(column.name)
    by_role[metric_kind] = [metric]
    revenue, units = by_role["revenue"], by_role["units"]
    return (revenue[0], units[0]) if len(revenue) == len(units) == 1 else None


def _scope(
    store: DataSource | DatasetStore, dataset: Dataset, context: InvestigationContext,
    filters: tuple[TrendFilter, ...],
) -> tuple[str, tuple[FilterValue, ...]]:
    if isinstance(store, DatasetStore):
        fingerprint = dataset.dataset_id
    else:
        snapshot = store.snapshot()
        fingerprint = snapshot.fingerprint if snapshot is not None else None
    if fingerprint != context.dataset_id:
        raise QueryError("The dataset changed. Run a fresh monthly trend to investigate it.")
    if _column(dataset, context.trend.date_column).kind != "DATE":
        raise QueryError("The monthly investigation needs an ISO date field.")
    predicates = [f"{context.trend.month_expression} IN (?, ?)"]
    parameters = list(context.periods)
    for item in (*context.trend.filters, *filters):
        predicate, values = item.predicate(dataset)
        predicates.append(predicate)
        parameters.extend(values)
    return " AND ".join(predicates), tuple(parameters)


def _run(
    store: DataSource | DatasetStore, sql: str, fingerprint: str, *,
    parameters: tuple, row_limit: int = RESULT_ROW_LIMIT,
) -> QueryResult:
    run = store.run_query if isinstance(store, DatasetStore) else store.run
    return run(sql, fingerprint, parameters=parameters, row_limit=row_limit)


def period_totals(
    store: DataSource | DatasetStore, dataset: Dataset, context: InvestigationContext, metrics: tuple[str, ...],
    filters: tuple[TrendFilter, ...] = (),
) -> dict[str, tuple[PeriodTotal, PeriodTotal]]:
    where, parameters = _scope(store, dataset, context, filters)
    selections = [f"{context.trend.month_expression} AS period", "COUNT(*) AS observations"]
    for index, metric in enumerate(metrics):
        field = quote_identifier(_column(dataset, metric).name)
        selections.extend((f"COUNT({field}) AS present_{index}", f"SUM({field}) AS amount_{index}"))
    sql = f"SELECT {', '.join(selections)} FROM dataset WHERE {where} GROUP BY 1"
    result = _run(store, sql, context.dataset_id, parameters=parameters, row_limit=2)
    by_period = {period: (rows, values) for period, rows, *values in result.frame.itertuples(index=False, name=None)}
    totals = {}
    for index, metric in enumerate(metrics):
        periods = []
        for period in context.periods:
            if period not in by_period:
                periods.append(PeriodTotal(0, 0, None))
                continue
            rows, values = by_period[period]
            present, amount = values[index * 2:index * 2 + 2]
            if present and (amount is None or not math.isfinite(amount)):
                raise QueryError("The selected totals are too large to compare.")
            periods.append(PeriodTotal(rows, rows - present, amount if present else None))
        totals[metric] = (periods[0], periods[1])
    return totals


def compare(
    store: DataSource | DatasetStore, dataset: Dataset, context: InvestigationContext, breakdown: str | None,
    filters: tuple[TrendFilter, ...] = (), *, observed_parent: bool = False,
) -> Comparison:
    metric = context.trend.metric
    earlier, later = period_totals(store, dataset, context, (metric,), filters)[metric]
    if not breakdown or earlier.missing or later.missing or (not observed_parent and not (earlier.rows and later.rows)):
        return Comparison(earlier, later)
    if breakdown not in categorical_fields(dataset):
        raise QueryError("Choose a categorical field for the breakdown.")

    where, parameters = _scope(store, dataset, context, filters)
    field = quote_identifier(breakdown)
    value = quote_identifier(metric)
    month = context.trend.month_expression
    sql = f"""
        WITH groups AS (
            SELECT NULLIF({field}, '') AS bucket,
                   COALESCE(SUM(CASE WHEN {month} = ? THEN {value} END), 0) AS earlier,
                   COALESCE(SUM(CASE WHEN {month} = ? THEN {value} END), 0) AS later
            FROM dataset WHERE {where}
            GROUP BY 1
        ), ranked AS (
            SELECT bucket, earlier, later, later - earlier AS movement,
                   ROW_NUMBER() OVER (ORDER BY ABS(later - earlier) DESC, bucket) AS position
            FROM groups
        )
        SELECT bucket, earlier, later, movement, 0 AS other_count, position
        FROM ranked WHERE position <= {TOP_MOVEMENTS}
        UNION ALL
        SELECT NULL, SUM(earlier), SUM(later), SUM(movement), COUNT(*), {TOP_MOVEMENTS + 1}
        FROM ranked WHERE position > {TOP_MOVEMENTS} HAVING COUNT(*) > 0
        ORDER BY position
    """
    result = _run(
        store, sql, context.dataset_id, parameters=(*context.periods, *parameters), row_limit=TOP_MOVEMENTS + 1,
    )
    movements = tuple(Movement(*row[:-1]) for row in result.frame.itertuples(index=False, name=None))
    return Comparison(earlier, later, movements)


def price_volume_effects(
    revenue: tuple[PeriodTotal, PeriodTotal], units: tuple[PeriodTotal, PeriodTotal],
) -> PriceVolume | None:
    if any(total.missing or total.amount is None for total in (*revenue, *units)):
        return None
    if any(total.amount <= 0 for total in units):
        return None
    # Exact ratios keep the interaction and the two effects reconciled until display.
    earlier_revenue, later_revenue = (Fraction(str(total.amount)) for total in revenue)
    earlier_units, later_units = (Fraction(str(total.amount)) for total in units)
    earlier_price = earlier_revenue / earlier_units
    later_price = later_revenue / later_units
    return PriceVolume(
        earlier_price, later_price,
        (later_units - earlier_units) * earlier_price,
        later_units * (later_price - earlier_price),
    )


def evidence(
    store: DataSource | DatasetStore, dataset: Dataset, context: InvestigationContext,
    filters: tuple[TrendFilter, ...] = (), *, missing: tuple[str, ...] = (),
) -> tuple[QueryResult, int]:
    where, parameters = _scope(store, dataset, context, filters)
    if missing:
        missing_checks = (f"{quote_identifier(_column(dataset, name).name)} IS NULL" for name in missing)
        where += " AND (" + " OR ".join(missing_checks) + ")"
    count = _run(
        store, f"SELECT COUNT(*) AS matching_rows FROM dataset WHERE {where}",
        context.dataset_id, parameters=parameters, row_limit=1,
    )
    preview = _run(
        store, f"SELECT * FROM dataset WHERE {where} ORDER BY {context.trend.month_expression}, "
        f"{quote_identifier(context.trend.date_column)}, _rowid_",
        context.dataset_id, parameters=parameters,
    )
    return preview, int(count.frame.iat[0, 0])


def single_regions(
    store: DataSource | DatasetStore, dataset: Dataset, context: InvestigationContext, filters: tuple[TrendFilter, ...],
) -> tuple[str, str] | None:
    if "region" not in categorical_fields(dataset):
        return None
    where, parameters = _scope(store, dataset, context, filters)
    sql = (
        f'SELECT {context.trend.month_expression} AS period, MIN("region") AS label '
        f'FROM dataset WHERE {where} GROUP BY 1 '
        'HAVING COUNT(DISTINCT "region") = 1 AND COUNT("region") = COUNT(*) ORDER BY 1'
    )
    result = _run(store, sql, context.dataset_id, parameters=parameters, row_limit=2)
    regions = result.frame["label"].tolist()
    return (regions[0], regions[1]) if len(regions) == 2 else None
