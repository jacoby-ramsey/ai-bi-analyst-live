"""Generate, validate, and optionally repair one SQL plan."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from .generation import (
    Generation,
    GenerationError,
    LLMSettings,
    PriorTurn,
    generate_demo,
    generate_demo_with_metrics,
    generate_with_llm,
    repair_with_llm,
)
from .metrics import MetricCatalog, MissingMetric, ResolvedMetric, match_metrics, resolve
from .sources import SchemaSnapshot
from .storage import Dataset, QueryError

Stage = Literal["generation", "validation"]


@dataclass(frozen=True)
class PlanAttempt:
    generation: Generation | None
    tables: tuple[str, ...] = ()
    stage: Stage | None = None
    error: str | None = None
    duration_ms: float = 0.0

    @property
    def failed(self) -> bool:
        return self.error is not None


@dataclass(frozen=True)
class Plan:
    attempts: tuple[PlanAttempt, ...]
    metrics_sent: tuple[str, ...] = ()

    @property
    def first(self) -> PlanAttempt:
        return self.attempts[0]

    @property
    def final(self) -> PlanAttempt:
        return self.attempts[-1]

    @property
    def repaired(self) -> bool:
        return len(self.attempts) == 2


def repair_error_text(exc: QueryError) -> str:
    text = str(exc)
    if exc.detail:
        text += " Details: " + exc.detail
    return text[:500]


def _attempt(
    question: str,
    source,
    snapshot: SchemaSnapshot,
    *,
    settings: LLMSettings | None,
    dataset: Dataset | None,
    context: Sequence[PriorTurn],
    failed_sql: str | None = None,
    error: str | None = None,
    metrics: Sequence[ResolvedMetric | MissingMetric] = (),
    unexpected_errors: bool,
) -> tuple[PlanAttempt, QueryError | None]:
    started = time.perf_counter()
    stage: Stage = "generation"
    try:
        if failed_sql is None:
            if settings is None:
                generation = generate_demo_with_metrics(question, dataset, metrics) if metrics else generate_demo(question, dataset)
            elif metrics:
                generation = generate_with_llm(question, snapshot, settings, context=context, metrics=metrics)
            else:
                generation = generate_with_llm(question, snapshot, settings, context=context)
        else:
            assert settings is not None and error is not None
            if metrics:
                generation = repair_with_llm(
                    question, snapshot, settings, failed_sql=failed_sql, error=error,
                    context=context, metrics=metrics,
                )
            else:
                generation = repair_with_llm(
                    question, snapshot, settings, failed_sql=failed_sql, error=error, context=context,
                )
    except GenerationError as exc:
        return PlanAttempt(
            generation=None, stage="generation", error=str(exc),
            duration_ms=(time.perf_counter() - started) * 1000,
        ), None
    except Exception:
        if not unexpected_errors:
            raise
        return PlanAttempt(
            generation=None, stage="generation", error="An unexpected error occurred during generation.",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), None

    if generation.sql is None:
        return PlanAttempt(generation=generation, duration_ms=(time.perf_counter() - started) * 1000), None

    stage = "validation"
    try:
        tables = source.validate(generation.sql, snapshot.fingerprint) or ()
        return PlanAttempt(
            generation=generation, tables=tuple(tables),
            duration_ms=(time.perf_counter() - started) * 1000,
        ), None
    except GenerationError as exc:
        return PlanAttempt(
            generation=generation, stage="validation", error=str(exc),
            duration_ms=(time.perf_counter() - started) * 1000,
        ), None
    except QueryError as exc:
        return PlanAttempt(
            generation=generation, stage="validation", error=str(exc),
            duration_ms=(time.perf_counter() - started) * 1000,
        ), exc
    except Exception:
        if not unexpected_errors:
            raise
        return PlanAttempt(
            generation=generation, stage="validation", error="An unexpected error occurred during validation.",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), None


def plan_question(
    question: str,
    source,
    snapshot: SchemaSnapshot,
    *,
    settings: LLMSettings | None,
    dataset: Dataset | None = None,
    allow_repair: bool = True,
    on_repair: Callable[[], None] | None = None,
    unexpected_errors: bool = False,
    context: Sequence[PriorTurn] = (),
    metric_catalog: MetricCatalog | None = None,
) -> Plan:
    metrics: tuple[ResolvedMetric | MissingMetric, ...] = ()
    if metric_catalog is not None and snapshot.dialect == "sqlite":
        table_columns = snapshot.tables[0].columns if snapshot.tables else ()
        texts = [question] if settings is None else [question, *(turn.question for turn in context)]
        matched = match_metrics(texts, metric_catalog)
        metrics = tuple(resolve(metric, (column.name for column in table_columns)) for metric in matched)
    metrics_sent = tuple(metric.id for metric in metrics) if settings is not None else ()
    first, error = _attempt(
        question, source, snapshot, settings=settings, dataset=dataset, context=context,
        metrics=metrics, unexpected_errors=unexpected_errors,
    )
    if (
        error is None or not error.repairable or not allow_repair or settings is None
        or first.generation is None or first.generation.sql is None
    ):
        return Plan((first,), metrics_sent)

    if on_repair is not None:
        on_repair()
    final, _ = _attempt(
        question,
        source,
        snapshot,
        settings=settings,
        dataset=dataset,
        context=context,
        failed_sql=first.generation.sql,
        error=repair_error_text(error),
        metrics=metrics,
        unexpected_errors=unexpected_errors,
    )
    return Plan((first, final), metrics_sent)
