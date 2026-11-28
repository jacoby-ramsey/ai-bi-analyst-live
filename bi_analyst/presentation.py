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
