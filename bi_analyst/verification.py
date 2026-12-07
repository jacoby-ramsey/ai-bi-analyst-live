"""Hand-checked answers and user-confirmed results."""

from __future__ import annotations

import json
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pandas as pd
from pandas.api.types import is_bool, is_number

from . import evaluation
from .sources import CsvSqliteSource, SourceError
from .storage import ImportError as CSVImportError, QueryError


@dataclass(frozen=True)
class VerifiedCase:
    id: str
    question: str
    expect: dict
    reference_sql: str
    source: Literal["csv", "postgres"]
    target: str
    # The shared Postgres identity is retained with each case so cached case
    # lists remain self-contained when Streamlit serializes them.
    _identity_sql: str | None = field(default=None, repr=False, compare=False, kw_only=True)
    _identity_expect_row: tuple | None = field(default=None, repr=False, compare=False, kw_only=True)


@dataclass(frozen=True)
class AnswerCheck:
    verified_case: VerifiedCase | None
    verified: bool
    mismatch_reason: str | None
    confirmed: dict | None
    confirmed_matches: bool


def _required_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def load_verified_cases(cases_path: Path, postgres_path: Path, data_dir: Path) -> list[VerifiedCase]:
    """Load gradeable CSV and Postgres examples from the existing answer keys."""
    csv_cases = [
        VerifiedCase(
            id=case.id,
            question=case.question,
            expect=case.expect,
            reference_sql=case.reference_sql,
            source="csv",
            target=case.dataset,
        )
        for case in evaluation.load_cases(Path(cases_path), Path(data_dir))
        if case.expect["type"] in ("table", "scalar")
    ]

    path = Path(postgres_path)
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return csv_cases
    except OSError as exc:
        raise ValueError(f"Cannot read Postgres verified questions file {path}.") from exc
    try:
        document = json.loads(content)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Cannot parse Postgres verified questions file {path}.") from exc

    if not isinstance(document, dict) or type(document.get("version")) is not int or document["version"] != 1:
        raise ValueError("Postgres verified questions file version must be 1.")
    if document.get("source") != "postgres" or not _required_text(document.get("schema")):
        raise ValueError("Postgres verified questions file must name its source and schema.")
    identity = document.get("identity")
    if (
        not isinstance(identity, dict)
        or not _required_text(identity.get("sql"))
        or not isinstance(identity.get("expect_row"), list)
    ):
        raise ValueError("Postgres verified questions file must contain a valid identity query and row.")
    items = document.get("cases")
    if not isinstance(items, list):
        raise ValueError("Postgres verified questions cases must be a list.")

    cases = list(csv_cases)
    ids = {case.id for case in csv_cases}
    identity_row = tuple(identity["expect_row"])
    for index, item in enumerate(items, 1):
        case_id = item.get("id") if isinstance(item, dict) else None
        label = case_id if _required_text(case_id) else f"Postgres case #{index}"
        if not isinstance(item, dict):
            raise ValueError(f"{label}: case must be an object.")
        if not _required_text(case_id):
            raise ValueError(f"{label}: id must be a non-empty string.")
        if case_id in ids:
            raise ValueError(f"{case_id}: id is duplicated.")
        ids.add(case_id)
        if not _required_text(item.get("question")):
            raise ValueError(f"{case_id}: question must be a non-empty string.")
        tags = item.get("tags")
        if not isinstance(tags, list) or not all(_required_text(tag) for tag in tags):
            raise ValueError(f"{case_id}: tags must be a list of names.")
        expect = item.get("expect")
        try:
            evaluation._validate_expect(case_id, expect)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        if expect.get("type") not in ("table", "scalar"):
            raise ValueError(f"{case_id}: expect.type must be table or scalar for a verified answer.")
        reference_sql = item.get("reference_sql")
        if not _required_text(reference_sql):
            raise ValueError(f"{case_id}: reference_sql must contain SQL.")
        cases.append(VerifiedCase(
            id=case_id,
            question=item["question"],
            expect=expect,
            reference_sql=reference_sql,
            source="postgres",
            target=document["schema"],
            _identity_sql=identity["sql"],
            _identity_expect_row=identity_row,
        ))
    return cases


def applicable_cases(cases, source, dataset, snapshot, data_dir) -> list[VerifiedCase]:
    """Return verified questions whose sample data or database identity matches."""
    if snapshot is None:
        return []

    if source.key == "csv" and dataset is not None:
        if dataset.row_count > 1000:
            return []
        targets = list(dict.fromkeys(
            case.target for case in cases
            if case.source == "csv" and dataset.filename == case.target
        ))
        if not targets:
            return []
        try:
            active_frame = source.run(
                "SELECT * FROM dataset", snapshot.fingerprint,
                row_limit=dataset.row_count + 1,
            ).frame
            if len(active_frame) != dataset.row_count:
                return []
            matching_targets = set()
            with tempfile.TemporaryDirectory(prefix="bi-verified-") as folder:
                for target in targets:
                    sample_path = Path(data_dir) / target
                    sample_source = CsvSqliteSource(Path(folder) / f"{len(matching_targets)}.sqlite3")
                    sample_dataset = sample_source.import_csv(sample_path.read_bytes(), target)
                    if sample_dataset.row_count > 1000:
                        continue
                    sample_frame = sample_source.run(
                        "SELECT * FROM dataset", sample_dataset.dataset_id,
                        row_limit=sample_dataset.row_count + 1,
                    ).frame
                    if active_frame.equals(sample_frame):
                        matching_targets.add(target)
            return [
                case for case in cases
                if case.source == "csv" and case.target in matching_targets
            ]
        except (CSVImportError, OSError, QueryError, SourceError, ValueError):
            return []

    if source.key == "postgres":
        postgres_cases = [case for case in cases if case.source == "postgres"]
        if not postgres_cases:
            return []
        eligible = [case for case in postgres_cases if snapshot.default_schema == case.target]
        if not eligible:
            return []
        identity_sql = eligible[0]._identity_sql
        expected_row = eligible[0]._identity_expect_row
        if not identity_sql or expected_row is None:
            return []
        try:
            result = source.run(identity_sql, snapshot.fingerprint)
        except (QueryError, SourceError):
            return []
        if len(result.frame) != 1:
            return []
        actual_row = tuple(result.frame.iloc[0].tolist())
        if len(actual_row) != len(expected_row) or actual_row != expected_row:
            return []
        return eligible

    return []


def normalize_question(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text.casefold()).strip()
    return normalized.rstrip("?.! ")


def find_case(question: str, cases: list[VerifiedCase]) -> VerifiedCase | None:
    key = normalize_question(question)
    return next((case for case in cases if normalize_question(case.question) == key), None)


def check_verified(case: VerifiedCase, frame: pd.DataFrame) -> tuple[bool, str | None]:
    return evaluation.grade_frame(frame, case.expect)


def verified_suggestions(cases: list[VerifiedCase], limit: int = 4) -> list[str]:
    if limit <= 0:
        return []
    questions = []
    seen = set()
    for case in cases:
        key = normalize_question(case.question)
        if key in seen:
            continue
        seen.add(key)
        questions.append(case.question)
        if len(questions) == limit:
            break
    return questions


def check_answer(
    question, frame, cases, confirmed_store, identity, source_key, *, confirmed_question: str | None = None,
) -> AnswerCheck:
    case = find_case(question, cases)
    verified, reason = check_verified(case, frame) if case is not None else (False, None)
    confirmed_key = question if confirmed_question is None else confirmed_question
    confirmed = (
        confirmed_store.find(confirmed_key, source_key, identity)
        if confirmed_store is not None else None
    )
    confirmed_matches = bool(confirmed and matches_confirmed(confirmed, frame))
    return AnswerCheck(case, verified, reason, confirmed, confirmed_matches)


_CONFIRMED_ERROR = "Confirmed answers could not be saved. Check BI_CONFIRMED_ANSWERS_PATH."
_ANSWER_FIELDS = {
    "id", "saved_at", "question", "question_key", "source_key", "identity",
    "sql", "row_count", "rows",
}


def _cell_string(value) -> str:
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if is_bool(value):
        return "true" if value else "false"
    if is_number(value):
        rendered = f"{float(value):.2f}"
        return "0.00" if rendered == "-0.00" else rendered
    return str(value).strip()


def canonical_rows(frame: pd.DataFrame) -> list[list[str]]:
    rows = [[_cell_string(value) for value in row] for row in frame.itertuples(index=False, name=None)]
    return sorted(rows)


def matches_confirmed(answer: dict, frame: pd.DataFrame) -> bool:
    return answer["rows"] == canonical_rows(frame)


def answer_identity(source, dataset, snapshot) -> str:
    source_key = getattr(source, "key", source)
    if source_key == "postgres":
        return "postgres:" + snapshot.fingerprint
    shape = [
        dataset.filename,
        dataset.row_count,
        [[column.name, column.kind] for column in dataset.columns],
    ]
    return hashlib.sha256(json.dumps(shape).encode("utf-8")).hexdigest()


class ConfirmedAnswers:
    """Atomic JSON storage for result rows a user chose to confirm."""

    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser()
        self.available = True
        self.last_error: str | None = None

    @classmethod
    def from_environment(cls, database_path: Path | str) -> ConfirmedAnswers:
        override = os.getenv("BI_CONFIRMED_ANSWERS_PATH", "").strip()
        if override:
            path = Path(override).expanduser()
        else:
            path = Path(database_path).expanduser().parent / "confirmed_answers.json"
        return cls(path)

    def _mark_unavailable(self) -> None:
        self.available = False
        self.last_error = _CONFIRMED_ERROR

    @staticmethod
    def _valid_answer(answer) -> bool:
        if not isinstance(answer, dict) or not _ANSWER_FIELDS.issubset(answer):
            return False
        if not all(isinstance(answer.get(field), str) for field in (
            "id", "saved_at", "question", "question_key", "source_key", "identity", "sql",
        )):
            return False
        if type(answer.get("row_count")) is not int or answer["row_count"] < 0:
            return False
        rows = answer.get("rows")
        return (
            isinstance(rows, list)
            and len(rows) <= 500
            and all(isinstance(row, list) and all(isinstance(value, str) for value in row) for row in rows)
        )

    def _read_answers(self) -> list[dict] | None:
        if not self.available:
            return None
        try:
            content = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError:
            self._mark_unavailable()
            return None
        try:
            document = json.loads(content)
            if not isinstance(document, dict):
                raise ValueError("Invalid confirmed answer file.")
            answers = document.get("answers")
            valid = (
                type(document.get("version")) is int
                and document["version"] == 1
                and isinstance(answers, list)
                and all(self._valid_answer(answer) for answer in answers)
            )
            if not valid:
                raise ValueError("Invalid confirmed answer file.")
        except (ValueError, TypeError, KeyError):
            self._mark_unavailable()
            return None
        return answers

    def _write_answers(self, answers: list[dict]) -> bool:
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump({"version": 1, "answers": answers}, output, ensure_ascii=False, indent=2, allow_nan=False)
                output.write("\n")
            os.replace(temporary, self.path)
            return True
        except (OSError, ValueError, TypeError):
            self._mark_unavailable()
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def find(self, question: str, source_key: str, identity: str) -> dict | None:
        answers = self._read_answers()
        if answers is None:
            return None
        question_key = normalize_question(question)
        return next((
            answer for answer in reversed(answers)
            if (answer["question_key"], answer["source_key"], answer["identity"])
            == (question_key, source_key, identity)
        ), None)

    def save(
        self, question: str, source_key: str, identity: str, sql: str, frame: pd.DataFrame,
    ) -> dict | None:
        if not self.available or len(frame) > 500:
            return None
        answers = self._read_answers()
        if answers is None:
            return None
        question_key = normalize_question(question)
        answer = {
            "id": uuid4().hex,
            "saved_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "question": question,
            "question_key": question_key,
            "source_key": source_key,
            "identity": identity,
            "sql": sql,
            "row_count": len(frame),
            "rows": canonical_rows(frame),
        }
        answers = [item for item in answers if (
            item["question_key"], item["source_key"], item["identity"]
        ) != (question_key, source_key, identity)]
        answers.append(answer)
        if len(answers) > 500:
            answers.sort(key=lambda item: item["saved_at"])
            answers = answers[-500:]
        return answer if self._write_answers(answers) else None

    def remove(self, answer_id: str) -> bool:
        answers = self._read_answers()
        if answers is None:
            return False
        remaining = [answer for answer in answers if answer["id"] != answer_id]
        if len(remaining) == len(answers):
            return False
        return self._write_answers(remaining)
