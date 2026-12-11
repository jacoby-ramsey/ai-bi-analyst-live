"""Run and grade questions against the analyst's sample datasets."""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Literal

import pandas as pd
from pandas.api.types import is_bool, is_bool_dtype, is_number, is_numeric_dtype

from .generation import Generation, LLMSettings, PriorTurn
from .investigation import InvestigationContext, TrendFilter, compare, period_totals, price_volume_effects
from .metrics import MetricCatalog, MetricCatalogError, load_catalog
from .planning import PlanAttempt, plan_question
from .query_log import LogEntry, QueryLog
from .sources import CsvSqliteSource, SourceError
from .storage import ImportError as CSVImportError, QueryError, QueryResult


class EvalConfigError(ValueError):
    """The evaluation configuration needs to be corrected before running."""


@dataclass(frozen=True)
class Case:
    id: str
    dataset: str
    question: str
    tags: tuple[str, ...]
    expect: dict
    reference_sql: str | None
    context: tuple[PriorTurn, ...] = ()
    # Keep the original file identity even when callers select a subset of cases.
    _manifest: tuple[str, str] | None = field(default=None, repr=False, compare=False, kw_only=True)


def _require(condition: bool, case_id: str, field_name: str, message: str) -> None:
    if not condition:
        raise EvalConfigError(f"{case_id}: {field_name} {message}.")


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _number(value) -> bool:
    return type(value) in (int, float) and -math.inf < value < math.inf


def _pairs(value) -> bool:
    return isinstance(value, list) and all(isinstance(pair, list) and len(pair) == 2 for pair in value)


def _validate_expect(case_id: str, expect: dict) -> None:
    _require(isinstance(expect, dict), case_id, "expect", "must be an object")
    kind = expect.get("type")
    _require(kind in ("table", "scalar", "clarify", "refuse", "investigation"), case_id,
             "expect.type", "must be table, scalar, clarify, refuse, or investigation")

    if kind in ("table", "scalar"):
        scales = expect.get("scales", [1])
        _require(isinstance(scales, list) and bool(scales) and all(_number(s) and s != 0 for s in scales),
                 case_id, "expect.scales", "must contain nonzero numeric multipliers")
        tolerance = expect.get("tolerance", 0.01)
        _require(_number(tolerance) and tolerance >= 0, case_id, "expect.tolerance", "must be a nonnegative number")

    if kind == "table":
        rows = expect.get("rows")
        _require(_pairs(rows) and bool(rows) and all(not isinstance(k, (list, dict)) and _number(v) for k, v in rows),
                 case_id, "expect.rows", "must contain at least one [label, number] pair")
        _require(expect.get("order") in ("ordered", "any"), case_id, "expect.order", "must be ordered or any")
        _require(expect.get("label_format", "text") in ("text", "month"), case_id,
                 "expect.label_format", "must be text or month")
    elif kind == "scalar":
        _require(_number(expect.get("value")), case_id, "expect.value", "must be a number")
    elif kind == "investigation":
        periods = expect.get("periods")
        _require(isinstance(periods, list) and len(periods) == 2 and all(_text(p) for p in periods),
                 case_id, "expect.periods", "must contain two periods")
        _require(_number(expect.get("change")), case_id, "expect.change", "must be a number")
        _require(_text(expect.get("breakdown")), case_id, "expect.breakdown", "must name a field")
        contributions = expect.get("contributions")
        _require(_pairs(contributions) and all((k is None or isinstance(k, str)) and _number(v)
                                                for k, v in contributions), case_id,
                 "expect.contributions", "must contain [group, change] pairs")
        _require(len(dict(contributions)) == len(contributions), case_id, "expect.contributions",
                 "must use each group only once")
        effects = expect.get("price_volume")
        _require(isinstance(effects, dict), case_id, "expect.price_volume", "must be an object")
        filters = effects.get("filters")
        _require(_pairs(filters) and all(_text(k) and (v is None or isinstance(v, str) or _number(v))
                                         for k, v in filters), case_id, "expect.price_volume.filters",
                 "must contain [column, value] pairs")
        for name in ("volume_effect", "price_effect"):
            _require(_number(effects.get(name)), case_id, f"expect.price_volume.{name}", "must be a number")


def load_cases(path: Path, data_dir: Path) -> list[Case]:
    path = Path(path)
    try:
        content = path.read_bytes()
        document = json.loads(content.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise EvalConfigError(f"Cannot read cases file {path}: {exc}") from exc
    _require(isinstance(document, dict), str(path), "document", "must be an object")
    _require(type(document.get("version")) is int and document["version"] == 1,
             str(path), "version", "must be 1")
    _require(isinstance(document.get("cases"), list), str(path), "cases", "must be a list")

    manifest = (str(path), hashlib.sha256(content).hexdigest())
    cases = []
    ids = set()
    for index, item in enumerate(document["cases"], 1):
        location = f"case #{index}"
        _require(isinstance(item, dict), location, "case", "must be an object")
        case_id = item.get("id")
        _require(_text(case_id), location, "id", "must be a non-empty string")
        _require(case_id not in ids, case_id, "id", "is duplicated")
        ids.add(case_id)
        dataset = item.get("dataset")
        try:
            exists = _text(dataset) and Path(dataset).name == dataset and (Path(data_dir) / dataset).is_file()
        except (OSError, ValueError):
            exists = False
        _require(exists,
                 case_id, "dataset", f"must name an existing sample file (got {dataset!r})")
        _require(_text(item.get("question")), case_id, "question", "must be a non-empty string")
        tags = item.get("tags")
        _require(isinstance(tags, list) and all(_text(t) for t in tags), case_id, "tags", "must be a list of names")
        expect = item.get("expect")
        _validate_expect(case_id, expect)
        sql = item.get("reference_sql")
        if expect["type"] in ("table", "scalar"):
            _require(_text(sql), case_id, "reference_sql", "must contain SQL")
        else:
            _require(sql is None, case_id, "reference_sql", "must be null for this expectation")
        prior_turns = ()
        if "context" in item:
            raw_context = item["context"]
            _require(isinstance(raw_context, list), case_id, "context", "must be a list")
            _require(1 <= len(raw_context) <= 3, case_id, "context", "must contain 1 to 3 turns")
            turns = []
            for turn_index, turn in enumerate(raw_context):
                field_name = f"context[{turn_index}]"
                _require(isinstance(turn, dict), case_id, field_name, "must be an object")
                _require(_text(turn.get("question")), case_id, f"{field_name}.question", "must be a non-empty string")
                _require(_text(turn.get("sql")), case_id, f"{field_name}.sql", "must be a non-empty string")
                turns.append(PriorTurn(turn["question"], turn["sql"]))
            prior_turns = tuple(turns)
        cases.append(Case(
            case_id, dataset, item["question"], tuple(tags), expect, sql, prior_turns, _manifest=manifest,
        ))
    return cases


def _display_value(value) -> str:
    if is_number(value) and not is_bool(value):
        # Keep the precision supplied by the query, but omit a trailing ".0".
        return f"{value:,}".removesuffix(".0")
    return str(value)


def _distance(actual, expected, scale):
    if pd.isna(actual):
        return math.inf
    # Decimal arithmetic keeps inclusive tolerances and large SQLite integers
    # exact, including when the answer was returned as a fraction.
    if isinstance(actual, complex):
        return abs(actual / scale - expected)
    if isinstance(actual, Fraction):
        actual = Decimal(actual.numerator) / Decimal(actual.denominator)
    return abs(Decimal(str(actual)) / Decimal(str(scale)) - Decimal(str(expected)))


def _align_values(labels, values, expected_labels, targets, ordered, scale):
    if ordered:
        return values
    # Sorting values *within* each label pairs equal occurrences regardless of
    # row order. Map back to answer-key order for a stable mismatch message.
    def sort_value(index):
        value = values[index]
        if pd.isna(value):
            return labels[index], True, 0
        return labels[index], False, value.real if scale > 0 else -value.real

    actual_order = sorted(range(len(values)), key=sort_value)
    expected_order = sorted(range(len(targets)), key=lambda i: (expected_labels[i], targets[i]))
    aligned = [None] * len(values)
    for actual_i, expected_i in zip(actual_order, expected_order):
        aligned[expected_i] = values[actual_i]
    return aligned


def grade_frame(frame: pd.DataFrame, expect: dict) -> tuple[bool, str | None]:
    kind = expect["type"]
    if kind not in ("table", "scalar"):
        raise ValueError("grade_frame requires a table or scalar expectation")
    size = 1 if kind == "scalar" else len(expect["rows"])
    if len(frame) != size:
        noun = "row" if size == 1 else "rows"
        return False, f"expected {size} {noun}, got {len(frame)}"

    scales = expect.get("scales", [1])
    tolerance = Decimal(str(expect.get("tolerance", 0.01)))
    if kind == "scalar":
        target = expect["value"]
        row = next(frame.itertuples(index=False, name=None), ())
        numbers = [cell for cell in row if is_number(cell) and not is_bool(cell)]
        nearest = None
        best_distance = math.inf
        for cell in numbers:
            distance = min(_distance(cell, target, scale) for scale in scales)
            if distance <= tolerance:
                return True, None
            if nearest is None or distance < best_distance:
                nearest, best_distance = cell, distance
        got = _display_value(nearest) if nearest is not None else "no numeric value"
        return False, f"expected {_display_value(target)}, got {got}"

    def normalize(value):
        text = str(value).strip().casefold()
        return text[:7] if expect.get("label_format") == "month" else text

    raw_labels, targets = zip(*expect["rows"])
    expected_labels = [normalize(label) for label in raw_labels]
    expected_counts = Counter(expected_labels)
    # Positional column access also works when SQL returns duplicate aliases.
    for label_index in range(frame.shape[1]):
        labels = [normalize(value) for value in frame.iloc[:, label_index]]
        if Counter(labels) == expected_counts:
            break
    else:
        names = ", ".join(sorted(map(str, raw_labels), key=str.casefold))
        return False, f"labels don't match: expected {names}"

    ordered = expect.get("order", "any") == "ordered"
    if ordered and labels != expected_labels:
        return False, "rows are out of order"

    best_score = None
    reason = "no numeric value column"
    for column_index, dtype in enumerate(frame.dtypes):
        if column_index == label_index or not is_numeric_dtype(dtype) or is_bool_dtype(dtype):
            continue
        values = frame.iloc[:, column_index].tolist()
        for scale in scales:
            aligned = _align_values(labels, values, expected_labels, targets, ordered, scale)
            distances = [_distance(actual, target, scale) for actual, target in zip(aligned, targets)]
            mismatches = [i for i, distance in enumerate(distances) if distance > tolerance]
            if not mismatches:
                return True, None
            # Prefer the candidate matching the most rows, then the smallest
            # total discrepancy. Left-to-right column order breaks exact ties.
            score = len(mismatches), sum(map(float, distances))
            if best_score is None or score < best_score:
                best_score = score
                i = mismatches[0]
                reason = (f"values don't match for {raw_labels[i]}: expected {_display_value(targets[i])}, "
                          f"got {_display_value(aligned[i])}")
    return False, reason


Grade = Literal["correct", "clarified", "refused", "wrong", "over_clarified", "failed"]
PASSING = {"correct", "clarified", "refused"}
Mode = Literal["demo", "connected"]
KEY_REQUIRED = ("Connected AI needs an API key in .env (UMICH_OPENAI_API_KEY or OPENAI_API_KEY). "
                "Run with --mode demo instead.")


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    attempt: int
    dataset: str
    question: str
    tags: tuple[str, ...]
    grade: Grade
    reason: str | None
    sql: str | None
    clarification: str | None
    error: str | None
    stage: str | None
    duration_ms: float
    log_generation_id: int | None
    log_run_id: int | None
    repaired: bool = False
    first_error: str | None = None
    first_grade: Grade | None = None

    @property
    def passed(self) -> bool:
        return self.grade in PASSING


@dataclass(frozen=True)
class SuiteResult:
    run_id: str
    mode: Mode
    model: str | None
    started_at: str
    finished_at: str
    cases_file: str
    cases_sha256: str
    repeat: int
    results: tuple[CaseResult, ...]
    log_ok: bool
    repair: bool = False


@dataclass
class _Attempt:
    generation: Generation = field(default_factory=Generation)
    result: QueryResult | None = None
    stage: str | None = None
    error: str | None = None
    generation_ms: float = 0
    final_generation_ms: float = 0
    execution_ms: float = 0
    first: PlanAttempt | None = None


def _ask(
    case: Case, source: CsvSqliteSource, settings: LLMSettings | None, *, repair: bool = True,
    metric_catalog: MetricCatalog | None = None,
) -> _Attempt:
    fingerprint = source.dataset.dataset_id
    plan = plan_question(
        case.question,
        source,
        source.snapshot(),
        settings=settings,
        dataset=source.dataset,
        allow_repair=repair,
        unexpected_errors=True,
        context=case.context,
        metric_catalog=metric_catalog,
    )
    final = plan.final
    attempt = _Attempt(
        generation=final.generation or Generation(),
        stage=final.stage,
        error=final.error,
        generation_ms=sum(item.duration_ms for item in plan.attempts),
        final_generation_ms=final.duration_ms,
        first=plan.first if plan.repaired else None,
    )

    if attempt.stage is None and attempt.generation.sql:
        started = time.perf_counter()
        try:
            attempt.result = source.run(attempt.generation.sql, fingerprint)
        except QueryError as exc:
            attempt.stage, attempt.error = "execution", str(exc)
        except Exception:
            attempt.stage, attempt.error = "execution", "An unexpected error occurred during execution."
        attempt.execution_ms = (time.perf_counter() - started) * 1000
    return attempt


def _investigation_mismatch(
    source: CsvSqliteSource, generation: Generation, result: QueryResult, expect: dict,
) -> str | None:
    if generation.monthly_trend is None:
        return "no monthly trend plan, so the investigation can't open"

    context = InvestigationContext.from_result(source.snapshot(), generation.monthly_trend, result)
    expected_periods = tuple(expect["periods"])
    if context is None:
        return f"too few months to compare, expected {' to '.join(expected_periods)}"
    if context.periods != expected_periods:
        return f"compared {' to '.join(context.periods)}, expected {' to '.join(expected_periods)}"

    def mismatch(label, actual, expected):
        if _distance(actual, expected, 1) <= Decimal("0.01"):
            return None
        return f"{label}: expected {_display_value(expected)}, got {_display_value(actual)}"

    comparison = compare(source, source.dataset, context, expect["breakdown"])
    if reason := mismatch("change", comparison.change, expect["change"]):
        return reason

    contributions = {movement.value: movement.change for movement in comparison.movements}
    for label, expected in expect["contributions"]:
        if label not in contributions:
            return f"missing contribution for {label}"
        if reason := mismatch(f"contribution for {label}", contributions.pop(label), expected):
            return reason
    if contributions:
        return f"unexpected contribution for {next(iter(contributions))}"

    price_volume = expect["price_volume"]
    filters = tuple(TrendFilter(column, "=", value) for column, value in price_volume["filters"])
    totals = period_totals(source, source.dataset, context, ("revenue", "units"), filters)
    effects = price_volume_effects(totals["revenue"], totals["units"])
    if effects is None:
        return "price and volume effects could not be calculated for the selected periods"
    for field in ("volume_effect", "price_effect"):
        if reason := mismatch(field.replace("_", " "), float(getattr(effects, field)), price_volume[field]):
            return reason
    return None


def _grade_attempt(case: Case, source: CsvSqliteSource, attempt: _Attempt) -> tuple[Grade, str | None]:
    kind = case.expect["type"]
    if attempt.stage is not None:
        if kind == "refuse":
            return "refused", None
        operation = "query" if attempt.stage == "execution" else attempt.stage
        return "failed", f"{operation} failed: {attempt.error[:200]}"
    if attempt.generation.clarification:
        if kind == "refuse":
            return "refused", None
        if kind == "clarify":
            return "clarified", None
        return "over_clarified", "asked for clarification when an answer was expected"
    if kind == "refuse":
        return "wrong", "ran a query instead of refusing"
    if kind == "clarify":
        return "wrong", "answered instead of asking for clarification"
    if kind == "investigation":
        reason = _investigation_mismatch(source, attempt.generation, attempt.result, case.expect)
    else:
        _, reason = grade_frame(attempt.result.frame, case.expect)
    return ("wrong", reason) if reason else ("correct", None)


def _record_attempt(
    log: QueryLog | None, run_id: str, mode: Mode, model: str | None,
    case: Case, source: CsvSqliteSource, attempt: _Attempt,
) -> tuple[int | None, int | None]:
    if log is None:
        return None, None
    generation = attempt.generation
    common = dict(origin="eval", session_id=run_id, source_key=source.key, fingerprint=source.dataset.dataset_id,
                  dataset_name=case.dataset, question=case.question, mode=mode, model=model, sql=generation.sql)

    first_id = None
    if attempt.first is not None:
        first_generation = attempt.first.generation
        first_common = dict(common, sql=first_generation.sql if first_generation is not None else None)
        first_id = log.record(LogEntry(
            **first_common,
            event="generate",
            outcome="error",
            stage=attempt.first.stage,
            error=attempt.first.error,
            duration_ms=attempt.first.duration_ms,
        ))

    if attempt.stage in ("generation", "validation"):
        fields = dict(outcome="error", stage=attempt.stage, error=attempt.error)
    elif generation.clarification:
        fields = dict(outcome="clarification", clarification=generation.clarification)
    else:
        fields = dict(outcome="sql", monthly_trend=generation.monthly_trend is not None)
    generation_id = log.record(
        LogEntry(**common, event="generate", duration_ms=attempt.final_generation_ms, **fields),
        repair_of=first_id if attempt.first is not None and first_id is not None else None,
    )

    if attempt.stage == "execution":
        fields = dict(outcome="error", stage="execution", error=attempt.error, duration_ms=attempt.execution_ms)
    elif attempt.result is not None:
        result = attempt.result
        fields = dict(outcome="ok", row_count=len(result.frame), truncated=result.truncated, duration_ms=result.elapsed_ms)
    else:
        return generation_id, None
    run_id_in_log = log.record(LogEntry(**common, event="run", generation_id=generation_id, **fields))
    return generation_id, run_id_in_log


def _targets_saved_dataset(path: Path) -> bool:
    # Direct callers can supply their own QueryLog or output file.
    default = Path(__file__).resolve().parents[1] / "data" / "analyst.sqlite3"
    try:
        database = Path(os.getenv("BI_DATABASE_PATH", str(default))).expanduser()
        return database.resolve() == path.resolve() or database.samefile(path)
    except FileNotFoundError:
        return False
    except (OSError, RuntimeError):
        return True


def _utc_stamp(timestamp: datetime) -> str:
    return timestamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _case_manifest(cases: list[Case]) -> tuple[str, str]:
    manifests = {case._manifest for case in cases}
    if len(manifests) == 1 and None not in manifests:
        return manifests.pop()
    # Callers can also construct cases in memory, with no original file to hash.
    items = []
    for case in cases:
        item = asdict(case)
        del item["_manifest"]
        if not item["context"]:
            del item["context"]
        items.append(item)
    content = json.dumps({"version": 1, "cases": items}, sort_keys=True).encode()
    return "<in-memory>", hashlib.sha256(content).hexdigest()


def run_suite(cases: list[Case], *, mode: str, data_dir: Path, settings: LLMSettings | None = None,
              log: QueryLog | None = None, repeat: int = 1,
              progress: Callable[[CaseResult], None] | None = None, repair: bool = True,
              metric_catalog: MetricCatalog | None | Literal["default"] = "default") -> SuiteResult:
    if mode not in ("demo", "connected"):
        raise EvalConfigError("Mode must be demo or connected.")
    if type(repeat) is not int or not 1 <= repeat <= 10:
        raise EvalConfigError("Repeat must be an integer from 1 to 10.")
    if not cases:
        raise EvalConfigError("No cases match the filters.")
    if mode == "demo":
        settings = None
    elif settings is None or not settings.api_key.strip():
        raise EvalConfigError(KEY_REQUIRED)

    if metric_catalog == "default":
        try:
            metric_catalog = load_catalog()
        except MetricCatalogError as exc:
            raise EvalConfigError(str(exc)) from exc

    started = datetime.now(UTC)
    run_id = f"eval-{started:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
    cases_file, digest = _case_manifest(cases)
    model = settings.model if settings else None
    log_ok = True
    if log is not None and log.enabled and _targets_saved_dataset(log.path):
        log, log_ok = None, False
    results = []
    with tempfile.TemporaryDirectory(prefix="bi-eval-") as folder:
        sources = {}
        for case in cases:
            if case.dataset not in sources:
                try:
                    source = CsvSqliteSource(Path(folder) / f"{len(sources)}.sqlite3")
                    source.import_csv((Path(data_dir) / case.dataset).read_bytes(), case.dataset)
                except (SourceError, CSVImportError, OSError) as exc:
                    raise EvalConfigError(f"{case.id}: could not load dataset {case.dataset}: {exc}") from exc
                sources[case.dataset] = source

        for case in cases:
            source = sources[case.dataset]
            for number in range(1, repeat + 1):
                attempt = _ask(case, source, settings, repair=repair, metric_catalog=metric_catalog)
                generation_id, run_entry_id = _record_attempt(log, run_id, mode, model, case, source, attempt)
                try:
                    grade, reason = _grade_attempt(case, source, attempt)
                except QueryError as exc:
                    attempt.stage, attempt.error = "investigation", str(exc)
                    grade, reason = "failed", f"investigation failed: {attempt.error[:200]}"
                first_grade = None
                if attempt.first is not None:
                    first_attempt = _Attempt(
                        generation=attempt.first.generation or Generation(),
                        stage=attempt.first.stage,
                        error=attempt.first.error,
                    )
                    first_grade, _ = _grade_attempt(case, source, first_attempt)
                result = CaseResult(
                    case_id=case.id, attempt=number, dataset=case.dataset, question=case.question, tags=case.tags,
                    grade=grade, reason=reason, sql=attempt.generation.sql, clarification=attempt.generation.clarification,
                    error=attempt.error, stage=attempt.stage, duration_ms=attempt.generation_ms + attempt.execution_ms,
                    log_generation_id=generation_id, log_run_id=run_entry_id,
                    repaired=attempt.first is not None,
                    first_error=attempt.first.error if attempt.first is not None else None,
                    first_grade=first_grade,
                )
                results.append(result)
                if progress is not None:
                    progress(result)

    return SuiteResult(
        run_id=run_id, mode=mode, model=model, started_at=_utc_stamp(started),
        finished_at=_utc_stamp(datetime.now(UTC)), cases_file=cases_file, cases_sha256=digest, repeat=repeat,
        results=tuple(results), log_ok=log_ok and (log is None or log.available),
        repair=mode == "connected" and repair,
    )


def summarize(suite: SuiteResult) -> dict:
    counts = dict.fromkeys(("correct", "clarified", "refused", "wrong", "over_clarified", "failed"), 0)
    by_tag = {}
    outcomes = {}
    for result in suite.results:
        counts[result.grade] += 1
        outcomes.setdefault(result.case_id, set()).add(result.passed)
        for tag in dict.fromkeys(result.tags):
            bucket = by_tag.setdefault(tag, {"attempts": 0, "passed": 0})
            bucket["attempts"] += 1
            bucket["passed"] += int(result.passed)

    attempts = len(suite.results)
    passed = sum(counts[grade] for grade in PASSING)
    repaired = sum(result.repaired for result in suite.results)
    fixed = sum(result.repaired and result.passed for result in suite.results)
    passed_without_fix = sum(
        (result.first_grade if result.repaired else result.grade) in PASSING for result in suite.results
    )
    return {
        "attempts": attempts, "passed": passed, "pass_rate": round(passed / attempts, 4) if attempts else 0.0,
        "by_grade": counts, "by_tag": by_tag,
        "flaky_cases": [case_id for case_id, passes in outcomes.items() if len(passes) > 1],
        "repaired": repaired, "fixed": fixed, "passed_without_fix": passed_without_fix,
    }


def format_scorecard(suite: SuiteResult, *, results_path: Path | None = None) -> str:
    summary = summarize(suite)
    attempts, passed = summary["attempts"], summary["passed"]
    grades = summary["by_grade"]
    name = "Demo mode" if suite.mode == "demo" else f"Connected AI ({suite.model})"
    local_start = datetime.fromisoformat(suite.started_at).astimezone()
    questions = len({result.case_id for result in suite.results})
    selection = f"{questions} {'question' if questions == 1 else 'questions'}"
    if suite.repeat > 1:
        selection += f" × {suite.repeat} attempts"
    pass_rate = passed / attempts if attempts else 0
    lines = [
        f"{name} · {selection} · {local_start:%Y-%m-%d %H:%M}",
        f"  Passed  {passed} / {attempts}  ({pass_rate:.1%})",
        f"    Correct {grades['correct']} · Clarified {grades['clarified']} · Refused {grades['refused']}",
        f"  Not passed  {attempts - passed}",
        f"    Wrong {grades['wrong']} · Over-clarified {grades['over_clarified']} · Failed {grades['failed']}",
    ]
    if suite.mode == "connected":
        if suite.repair:
            without_fixes = summary["passed_without_fix"]
            without_rate = without_fixes / attempts if attempts else 0
            lines.extend([
                f"  Automatic fixes  {summary['repaired']} tried · {summary['fixed']} passed after the fix",
                f"  Without fixes  {without_fixes} / {attempts}  ({without_rate:.1%})",
            ])
        else:
            lines.append("  Automatic fixes  off")
    lines.extend(["", "By question type"])
    for tag, totals in sorted(summary["by_tag"].items()):
        lines.append(f"  {tag:<16} {totals['passed']:>3} / {totals['attempts']}")
    if passed < attempts:
        lines.extend(["", "Not passed"])
        for result in suite.results:
            if not result.passed:
                label = f"{result.case_id} (attempt {result.attempt})" if suite.repeat > 1 else result.case_id
                lines.append(f"  {label}  {result.grade}  {result.question}  — {result.reason}")
    if suite.repeat > 1:
        lines.extend(["", f"Flaky cases: {', '.join(summary['flaky_cases']) or 'none'}"])
    if results_path is None:
        results_path = Path("evals/results") / f"{suite.run_id}.json"
    lines.extend(["", f"Results: {results_path}"])
    if not suite.log_ok:
        lines.append("Note: results were not written to the query log.")
    return "\n".join(lines)


def write_results(suite: SuiteResult, path: Path) -> None:
    path = Path(path)
    if _targets_saved_dataset(path):
        raise EvalConfigError("The results file must be separate from the saved dataset.")
    document = asdict(suite)
    results = document.pop("results")
    document.update(summary=summarize(suite), results=results)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Rename a complete file into place so partial writes are never visible.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(document, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
