"""Loading, matching, and resolving the application's fixed metrics catalog."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .storage import quote_identifier


DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent.parent / "metrics.json"
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]*$")
_ALLOWED_SQL_CHARACTERS = re.compile(r"^[A-Za-z0-9_ .+*/(),-]*$")
_SQL_WORDS = {"SUM", "AVG", "COUNT", "DISTINCT", "NULLIF", "ROUND", "MIN", "MAX"}
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True)
class MetricVariant:
    requires: tuple[str, ...]
    sql: str
    formula: str


@dataclass(frozen=True)
class MetricDefinition:
    id: str
    name: str
    description: str
    synonyms: tuple[str, ...]
    alias: str
    unit: str
    variants: tuple[MetricVariant, ...]


@dataclass(frozen=True)
class ResolvedMetric:
    id: str
    name: str
    description: str
    alias: str
    unit: str
    formula: str
    sql: str


@dataclass(frozen=True)
class MissingMetric:
    id: str
    name: str
    needs: tuple[tuple[str, ...], ...]
    missing: tuple[str, ...]


@dataclass(frozen=True)
class MetricCatalog:
    metrics: tuple[MetricDefinition, ...]
    path: str


class MetricCatalogError(ValueError):
    """The fixed metrics catalog is missing or invalid."""


def catalog_path_from_environment() -> Path:
    value = os.getenv("BI_METRICS_PATH")
    return Path(value) if value else DEFAULT_CATALOG_PATH


def _location(item: dict, index: int) -> str:
    metric_id = item.get("id")
    return f"metric {metric_id!r}" if isinstance(metric_id, str) and metric_id else f"metric #{index}"


def _invalid(location: str, field: str, message: str) -> MetricCatalogError:
    return MetricCatalogError(f"{location}: {field} {message}")


def _required_string(item: dict, field: str, location: str, maximum: int) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        raise _invalid(location, field, "must be a non-empty string")
    if len(value) > maximum:
        raise _invalid(location, field, f"must be at most {maximum} characters")
    return value


def load_catalog(path: Path | str | None = None) -> MetricCatalog:
    catalog_file = Path(path) if path is not None else DEFAULT_CATALOG_PATH
    try:
        document = json.loads(catalog_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise MetricCatalogError(f"Cannot read metrics catalog {catalog_file}: {exc}") from exc

    if not isinstance(document, dict):
        raise MetricCatalogError("metrics catalog: top level must be an object")
    if type(document.get("version")) is not int or document["version"] != 1:
        raise MetricCatalogError("metrics catalog: version must be 1")
    raw_metrics = document.get("metrics")
    if not isinstance(raw_metrics, list) or not 1 <= len(raw_metrics) <= 50:
        raise MetricCatalogError("metrics catalog: metrics must be a list of 1 to 50 items")

    metrics: list[MetricDefinition] = []
    ids: set[str] = set()
    synonyms_seen: dict[str, str] = {}
    for index, raw_metric in enumerate(raw_metrics, 1):
        if not isinstance(raw_metric, dict):
            raise MetricCatalogError(f"metric #{index}: must be an object")
        location = _location(raw_metric, index)

        metric_id = raw_metric.get("id")
        if not isinstance(metric_id, str) or not _IDENTIFIER.fullmatch(metric_id):
            raise _invalid(location, "id", "must match ^[a-z][a-z0-9_]{0,39}$")
        if metric_id in ids:
            raise _invalid(location, "id", "is repeated")
        ids.add(metric_id)

        name = _required_string(raw_metric, "name", location, 60)
        description = _required_string(raw_metric, "description", location, 200)

        alias = raw_metric.get("alias")
        if not isinstance(alias, str) or not _IDENTIFIER.fullmatch(alias):
            raise _invalid(location, "alias", "must match ^[a-z][a-z0-9_]{0,39}$")

        raw_synonyms = raw_metric.get("synonyms")
        if not isinstance(raw_synonyms, list) or not 1 <= len(raw_synonyms) <= 12:
            raise _invalid(location, "synonyms", "must be a list of 1 to 12 non-empty strings")
        synonyms: list[str] = []
        for synonym in raw_synonyms:
            if not isinstance(synonym, str) or not synonym.strip():
                raise _invalid(location, "synonyms", "must be a list of 1 to 12 non-empty strings")
            normalized = normalize_words(synonym)
            if not normalized:
                raise _invalid(location, "synonyms", "must not normalize to an empty string")
            owner = synonyms_seen.get(normalized)
            if owner is not None and owner != metric_id:
                raise _invalid(location, "synonyms", f"duplicates normalized synonym {normalized!r} from metric {owner!r}")
            synonyms_seen[normalized] = metric_id
            synonyms.append(synonym)

        unit = raw_metric.get("unit")
        if unit not in ("number", "percent"):
            raise _invalid(location, "unit", 'must be "number" or "percent"')

        raw_variants = raw_metric.get("variants")
        if not isinstance(raw_variants, list) or not 1 <= len(raw_variants) <= 4:
            raise _invalid(location, "variants", "must be a list of 1 to 4 objects")
        variants: list[MetricVariant] = []
        for variant_index, raw_variant in enumerate(raw_variants, 1):
            variant_location = f"{location}, variant #{variant_index}"
            if not isinstance(raw_variant, dict):
                raise MetricCatalogError(f"{variant_location}: must be an object")
            requires = raw_variant.get("requires")
            if (
                not isinstance(requires, list) or not 1 <= len(requires) <= 5
                or any(not isinstance(field, str) or not _FIELD.fullmatch(field) for field in requires)
                or len(set(requires)) != len(requires)
            ):
                raise _invalid(variant_location, "requires", "must contain 1 to 5 distinct SQL field names")
            formula = _required_string(raw_variant, "formula", variant_location, 120)
            sql = _required_string(raw_variant, "sql", variant_location, 300)

            placeholders = _PLACEHOLDER.findall(sql)
            if set(placeholders) != set(requires):
                raise _invalid(variant_location, "sql", "placeholders must match the requires fields")
            without_placeholders = _PLACEHOLDER.sub("", sql)
            if not _ALLOWED_SQL_CHARACTERS.fullmatch(without_placeholders):
                raise _invalid(variant_location, "sql", "contains a forbidden character")
            words = re.findall(r"[A-Za-z]+", without_placeholders)
            forbidden_words = [word for word in words if word.upper() not in _SQL_WORDS]
            if forbidden_words:
                raise _invalid(variant_location, "sql", f"contains a forbidden word {forbidden_words[0]!r}")
            variants.append(MetricVariant(tuple(requires), sql, formula))

        metrics.append(MetricDefinition(
            metric_id, name, description, tuple(synonyms), alias, unit, tuple(variants),
        ))

    return MetricCatalog(tuple(metrics), catalog_file.name)


def normalize_words(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def match_metrics(texts: Sequence[str], catalog: MetricCatalog) -> tuple[MetricDefinition, ...]:
    matched: list[MetricDefinition] = []
    seen: set[str] = set()
    for text in texts:
        normalized_text = normalize_words(text)
        candidates: list[tuple[int, int, int, MetricDefinition]] = []
        for metric_order, metric in enumerate(catalog.metrics):
            for synonym in metric.synonyms:
                words = normalize_words(synonym).split()
                if not words:
                    continue
                pattern = re.compile(r"\b" + r"\s+".join(map(re.escape, words)) + r"s?\b")
                for found in pattern.finditer(normalized_text):
                    candidates.append((found.start(), found.end(), metric_order, metric))
        # Prefer longer spans; for equal spans, keep the match that starts first.
        candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2]))
        kept: list[tuple[int, int, int, MetricDefinition]] = []
        for candidate in candidates:
            start, end, _, _ = candidate
            if any(start < prior_end and prior_start < end for prior_start, prior_end, _, _ in kept):
                continue
            kept.append(candidate)
        for _, _, _, metric in sorted(kept, key=lambda item: (item[0], item[2])):
            if metric.id not in seen:
                seen.add(metric.id)
                matched.append(metric)
    return tuple(matched)


def resolve(metric: MetricDefinition, columns: Iterable[str]) -> ResolvedMetric | MissingMetric:
    available = set(columns)
    for variant in metric.variants:
        if all(field in available for field in variant.requires):
            sql = variant.sql
            for field in variant.requires:
                sql = sql.replace("{" + field + "}", quote_identifier(field))
            return ResolvedMetric(metric.id, metric.name, metric.description, metric.alias,
                                  metric.unit, variant.formula, sql)
    needs = tuple(variant.requires for variant in metric.variants)
    missing = tuple(sorted({field for variant in metric.variants for field in variant.requires if field not in available}))
    return MissingMetric(metric.id, metric.name, needs, missing)


def resolve_all(catalog: MetricCatalog, columns: Iterable[str]) -> list[ResolvedMetric | MissingMetric]:
    fields = tuple(columns)
    return [resolve(metric, fields) for metric in catalog.metrics]


def resolve_ids(catalog: MetricCatalog, columns: Iterable[str], ids: Sequence[str]) -> list[ResolvedMetric]:
    by_id = {metric.id: metric for metric in catalog.metrics}
    fields = tuple(columns)
    resolved = []
    for metric_id in ids:
        metric = by_id.get(metric_id)
        if metric is None:
            continue
        result = resolve(metric, fields)
        if isinstance(result, ResolvedMetric):
            resolved.append(result)
    return resolved


def join_and(items: Sequence[str]) -> str:
    if len(items) <= 1:
        return items[0] if items else ""
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])} and {items[-1]}"


def needs_phrase(metric: MissingMetric) -> str:
    alternatives = []
    for needs in metric.needs:
        plural = "fields" if len(needs) != 1 else "field"
        alternatives.append(f"the {join_and(needs)} {plural}")
    return ", or ".join(alternatives)


def missing_message(metric: MissingMetric) -> str:
    return (
        f"{metric.name} needs {needs_phrase(metric)}. Missing from this data: {', '.join(metric.missing)}. "
        "Ask about a metric this data has, or add those fields to your file."
    )
