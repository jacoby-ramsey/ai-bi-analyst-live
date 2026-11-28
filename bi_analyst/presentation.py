"""Choose charts and write takeaways exclusively from returned query values."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from numbers import Real

import pandas as pd

from .storage import QueryResult


@dataclass(frozen=True)
class ChartSpec:
    kind: str
    category: str
    metric: str


@dataclass(frozen=True)
class KPI:
    label: str
    value: str
    delta: str | None = None
    help_text: str | None = None


def readable(name: str) -> str:
    return name.replace("_", " ").strip()


def format_value(value) -> str:
    if value is None or pd.isna(value):
        return "missing"
    if isinstance(value, Real) and not isinstance(value, bool):
        if not math.isfinite(value):
            return str(value)
        return f"{value:,.2f}".rstrip("0").rstrip(".") if value != int(value) else f"{value:,.0f}"
    return str(value)


def choose_chart(frame: pd.DataFrame) -> ChartSpec | None:
    if len(frame) < 2 or len(frame.columns) != 2:
        return None
    numeric = [name for name in frame if pd.api.types.is_numeric_dtype(frame[name])]
    if not numeric:
        return None
    # strftime returns text; explicitly named numeric years also form a time axis.
    temporal = [name for name in frame if re.fullmatch(r"(?:[a-z]+_)?(?:date|month|year|day|week)", name.lower())]
    for category in temporal:
        metric = next((name for name in numeric if name != category), None)
        if metric and frame[category].notna().all() and frame[category].is_unique:
            values = frame[category].astype(str)
            if values.str.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?").all() and values.is_monotonic_increasing:
                return ChartSpec("line", category, metric)
    if len(numeric) != 1:
        return None
    metric = numeric[0]
    category = next(name for name in frame if name != metric)
    if frame[category].is_unique and len(frame) <= 40:
        return ChartSpec("bar", category, metric)
    return None


def _numeric_columns(frame: pd.DataFrame) -> list[str]:
    return [
        name for name in frame
        if pd.api.types.is_numeric_dtype(frame[name]) and not pd.api.types.is_bool_dtype(frame[name])
    ]


def _signed(value: Real) -> str:
    formatted = format_value(value)
    if value > 0:
        return f"+{formatted}"
    return formatted


def _additive_metric(name: str) -> bool:
    """Return whether summing grouped values is a useful displayed summary."""
    normalized = name.lower()
    non_additive_terms = (
        "average", "avg", "mean", "minimum", "min", "maximum", "max",
        "rate", "ratio", "percent", "percentage", "margin", "growth", "change",
    )
    return not any(term in normalized for term in non_additive_terms)


def _summary_metric_name(name: str) -> str:
    return re.sub(r"^(?:total|sum)\s+", "", readable(name), flags=re.IGNORECASE)


def _trend_kpis(result: QueryResult, chart: ChartSpec) -> tuple[KPI, ...]:
    frame = result.frame
    metric, category = chart.metric, chart.category
    valid = frame[frame[metric].notna()]
    if valid.empty:
        return ()

    incomplete = len(valid) != len(frame)
    scope = "Displayed " if result.truncated else ""
    availability = " available" if incomplete else ""
    first = valid.iloc[0]
    last = valid.iloc[-1]
    start_value = first[metric]
    end_value = last[metric]
    difference = float(end_value) - float(start_value)

    if start_value != 0:
        percent = abs(difference / float(start_value)) * 100
        sign = "+" if difference > 0 else "-" if difference < 0 else ""
        change_value = f"{sign}{percent:.1f}%"
        change_delta = _signed(difference)
        change_help = (
            f"{format_value(start_value)} in {format_value(first[category])} "
            f"to {format_value(end_value)} in {format_value(last[category])}."
        )
    else:
        change_value = _signed(difference)
        change_delta = None
        change_help = "Percentage change is unavailable because the first value is zero."

    peak = valid.loc[valid[metric].idxmax()]
    return (
        KPI(
            f"{scope}Latest{availability} {readable(category)}",
            format_value(end_value),
            help_text=format_value(last[category]),
        ),
        KPI(
            f"{scope}Change vs first period",
            change_value,
            delta=change_delta,
            help_text=change_help,
        ),
        KPI(
            f"{scope}Peak{availability} {readable(category)}",
            format_value(peak[metric]),
            help_text=format_value(peak[category]),
        ),
        KPI(
            f"{scope}Periods",
            format_value(len(frame)),
            help_text="Number of periods returned by the query.",
        ),
    )


def _comparison_kpis(result: QueryResult, chart: ChartSpec) -> tuple[KPI, ...]:
    frame = result.frame
    metric, category = chart.metric, chart.category
    valid = frame[frame[metric].notna()]
    if valid.empty:
        return ()

    scope = "Displayed " if result.truncated else ""
    highest = valid[metric].max()
    leaders = valid[valid[metric] == highest]
    leader_names = ", ".join(format_value(value) for value in leaders[category].tolist())
    if len(leaders) > 1:
        leader_names += " (tie)"
    metric_label = _summary_metric_name(metric)

    cards = [
        KPI(f"{scope}Top {readable(category)}", leader_names, help_text="Highest returned value."),
        KPI(f"{scope}Top {metric_label}", format_value(highest)),
        KPI(
            f"{scope}Groups",
            format_value(len(frame)),
            help_text="Number of groups returned by the query.",
        ),
    ]
    if len(valid) == len(frame) and _additive_metric(metric):
        cards.append(
            KPI(
                f"Displayed total {metric_label}",
                format_value(valid[metric].sum()),
                help_text="Sum of the values shown in the results table.",
            )
        )
    return tuple(cards)


def build_kpis(result: QueryResult, chart: ChartSpec | None = None) -> tuple[KPI, ...]:
    """Build conservative KPI cards from the values returned by a query."""
    frame = result.frame
    if frame.empty:
        return ()

    numeric = _numeric_columns(frame)
    if len(frame) == 1:
        return tuple(
            KPI(readable(name).capitalize(), format_value(frame.iloc[0][name]))
            for name in numeric
            if not pd.isna(frame.iloc[0][name])
        )

    chart = chart or choose_chart(frame)
    if chart is None:
        return ()
    if chart.kind == "line":
        return _trend_kpis(result, chart)
    if chart.kind == "bar":
        return _comparison_kpis(result, chart)
    return ()


def takeaway(result: QueryResult, chart: ChartSpec | None = None) -> str:
    frame = result.frame
    if frame.empty:
        return "No rows matched this query. Try changing or removing a filter."
    if frame.isna().all().all():
        return "The query returned only missing values. Check the selected field and filters."
    if len(frame) == 1:
        parts = [f"{readable(name)} is {format_value(frame.iloc[0][name])}" for name in frame]
        sentence = "; ".join(parts)
        return sentence[0].upper() + sentence[1:] + "."
    chart = chart or choose_chart(frame)
    if chart:
        valid = frame[frame[chart.metric].notna()]
        if valid.empty:
            return f"The returned {readable(chart.metric)} values are missing."
        if chart.kind == "line":
            start, end = valid.iloc[0], valid.iloc[-1]
            difference = float(end[chart.metric]) - float(start[chart.metric])
            direction = "increased" if difference > 0 else "decreased" if difference < 0 else "was unchanged"
            change = ""
            if start[chart.metric] != 0 and difference != 0:
                change = f" ({abs(difference / float(start[chart.metric])) * 100:.1f}%)"
            return (
                f"{readable(chart.metric).capitalize()} {direction}{change} from "
                f"{format_value(start[chart.metric])} in {start[chart.category]} to "
                f"{format_value(end[chart.metric])} in {end[chart.category]}."
            )
        leader = valid.loc[valid[chart.metric].idxmax()]
        tied = len(valid[valid[chart.metric] == leader[chart.metric]]) > 1
        return (
            f"{format_value(leader[chart.category])} {'is tied for' if tied else 'has'} the highest "
            f"{readable(chart.metric)} at {format_value(leader[chart.metric])} "
            f"among the {len(frame):,} returned groups."
        )
    return f"The query returned {len(frame):,} rows across {len(frame.columns):,} columns. Review the table to explore the results."
