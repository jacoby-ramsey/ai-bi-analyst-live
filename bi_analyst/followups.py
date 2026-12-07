"""Helpers for answer follow-up context and chart drill-down questions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .generation import PriorTurn
from .presentation import readable
from .sources import SchemaSnapshot
from .storage import Dataset, QueryError, quote_identifier

MAX_TURNS = 3


def short_question(text: str, limit: int = 40) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)].rstrip() + "…"


def trail(questions: Sequence[str]) -> str:
    return " › ".join(short_question(question) for question in questions)


def extend_chain(context: Sequence[PriorTurn], question: str, sql: str) -> list[PriorTurn]:
    return [*context, PriorTurn(question.strip(), sql)][-MAX_TURNS:]


def chain_question_key(context: Sequence[PriorTurn], question: str) -> str:
    question = question.strip()
    if not context:
        return question
    return " › ".join([*(turn.question for turn in context), question])


def metric_phrase(metric: str) -> str:
    phrase = readable(metric)
    prefixes = ("total", "average", "avg", "sum", "count", "number", "min", "max", "mean")
    normalized = phrase.casefold()
    if not any(normalized == prefix or normalized.startswith(prefix + " ") for prefix in prefixes):
        phrase = "total " + phrase
    return phrase


def drill_literal(value) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        text = str(value)
        return text[:-2] if text.endswith(".0") else text
    if not isinstance(value, str):
        return None
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    return None


def drill_question(metric: str, field: str, category: str, value) -> str | None:
    literal = drill_literal(value)
    if literal is None:
        return None
    return f"What is {metric_phrase(metric)} by {readable(field)} where {readable(category)} = {literal}?"


def drill_fields_csv(source, dataset: Dataset, distinct_counts: dict[str, int], exclude: set[str]) -> list[str]:
    fields = ["month"] if any(column.kind == "DATE" for column in dataset.columns) else []
    candidates = [
        (distinct_counts.get(column.name, 0), index, column.name)
        for index, column in enumerate(dataset.columns)
        if column.kind == "TEXT" and column.name not in exclude
        and 2 <= distinct_counts.get(column.name, 0) <= 50
        and distinct_counts.get(column.name, 0) < dataset.row_count
    ]
    candidates.sort(key=lambda item: (item[0], item[1]))
    for _, _, name in candidates:
        if name not in fields:
            fields.append(name)
        if len(fields) == 5:
            break
    return fields[:5]


def text_distinct_counts(source, dataset: Dataset) -> dict[str, int]:
    columns = [column for column in dataset.columns if column.kind == "TEXT"]
    if not columns:
        return {}
    expressions = ", ".join(
        f"COUNT(DISTINCT {quote_identifier(column.name)}) AS {quote_identifier(column.name)}"
        for column in columns
    )
    try:
        result = source.run(f"SELECT {expressions} FROM dataset", dataset.dataset_id)
    except QueryError:
        return {}
    if result.frame.empty:
        return {}
    row = result.frame.iloc[0]
    return {column.name: int(row[column.name] or 0) for column in columns}


def drill_fields_postgres(snapshot: SchemaSnapshot, exclude: set[str]) -> list[str]:
    fields = [
        "month"
    ] if any(
        table.schema == snapshot.default_schema
        and any(column.kind == "DATE" for column in table.columns)
        for table in snapshot.tables
    ) else []
    seen = set(fields)
    for table in snapshot.tables:
        if table.schema != snapshot.default_schema:
            continue
        if not any(column.kind == "TEXT" and not column.primary_key for column in table.columns):
            continue
        name = _singular(table.name)
        if name in exclude or name in seen:
            continue
        fields.append(name)
        seen.add(name)
        if len(fields) == 5:
            break
    return fields[:5]


def _singular(name: str) -> str:
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith("s") and not name.endswith("ss"):
        return name[:-1]
    return name


def selection_value(event, param: str, category: str):
    if isinstance(event, Mapping):
        selection = event.get("selection", {})
    else:
        selection = getattr(event, "selection", {})
    if not isinstance(selection, Mapping):
        return None
    points = selection.get(param)
    if not isinstance(points, list) or not points or not isinstance(points[0], Mapping):
        return None
    return points[0].get(category)
