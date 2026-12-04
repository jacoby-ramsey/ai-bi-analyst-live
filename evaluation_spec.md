# Spec: Evaluation Script

**Project:** AI BI Analyst (Streamlit + SQLite prototype)
**Build-order step:** 3 of 12 in the feature roadmap (roadmap item #14). This spec is self-contained.
**Baseline:** the code with the data-source refactor and the query log in place, with **122 tests passing**.
**Companion file:** `eval_cases.json`, the answer key: 27 hand-checked questions. Copy it to `evals/cases.json` **unchanged**.
**Audience:** An implementation agent. Follow this document literally. Where it is silent, keep the current behavior.

---

## 1. Goal and scope

Build a script that asks the app a fixed set of questions with known answers, grades every answer automatically, and prints a scorecard such as:

```
Demo mode · 27 questions · 2026-12-03 18:40
  Passed  18 / 27  (66.7%)
    Correct 13 · Clarified 4 · Refused 1
  Not passed  9
    Wrong 2 · Over-clarified 7 · Failed 0
```

The score is the **baseline** that later steps are measured against. Step 7 (fix-and-retry) exists to raise it, and any later change that lowers it has broken something.

**In scope**

- `evals/cases.json`: the answer key (provided).
- `bi_analyst/evaluation.py`: loading cases, running them, grading, summarizing and saving results.
- `scripts/run_eval.py`: a command-line entry point.
- Writing each evaluated question to the existing query log with `origin="eval"`.
- A one-word marker for evaluation entries in the app's Query log panel.
- Tests (all offline, with the AI mocked) and a README section recording the Demo-mode baseline.

**Out of scope (do not build)**

- Changes to how questions are answered: `generation.py`, `investigation.py`, `investigation_view.py`, `presentation.py`, `storage.py`, `bi_analyst/sources/`, `query_log.py`.
- Any change to the app's analysis flow or existing text, apart from the panel marker (§7).
- Running evaluations from inside the app, or scheduling them.
- New dependencies.

**Rules for the implementing agent**

1. All 122 existing tests must pass unchanged.
2. **Do not run Connected AI evaluations** (real API calls that cost money) unless the user explicitly asks. Run Demo mode only.
3. Never print, log, or copy the API key from `.env` into any file.
4. The evaluation must never modify the user's saved dataset (`BI_DATABASE_PATH`). Each run uses its own temporary databases.

---

## 2. How an evaluation run works

For each selected case, in file order:

1. Load the case's CSV from `sample_data/` into a **temporary** `CsvSqliteSource`. Each dataset is imported once per run, and the temporary folder is deleted at the end.
2. Ask the question in the chosen mode, the same way the app does:
   - **Demo:** `generate_demo(question, source.dataset)`
   - **Connected:** `generate_with_llm(question, source.snapshot(), settings)`
3. If SQL came back, validate it with `source.validate(sql, fingerprint)`, then run it with `source.run(sql, fingerprint)`.
4. Grade the outcome against the case's expectation (§4).
5. Write the attempt to the query log (§5) and keep a `CaseResult` for the scorecard and results file.

Generation, validation and execution errors are caught and graded; they never stop the run. Only configuration problems (§6.3) stop it.

---

## 3. The answer key (`evals/cases.json`)

Copy the companion `eval_cases.json` to `evals/cases.json` without editing it. It has 27 cases across the three sample files: 14 for `retail_sales.csv`, 9 for `retail_sales_extended.csv` and 4 for `inventory.csv`. Every expected value was computed independently from the CSVs and checked against the app's query engine using the case's `reference_sql`.

### 3.1 Format

```json
{
  "version": 1,
  "cases": [
    {
      "id": "R01",
      "dataset": "retail_sales.csv",
      "question": "What is total revenue by category?",
      "tags": ["aggregate", "grouping"],
      "expect": {"type": "table", "order": "any", "rows": [["Electronics", 109200], ["Furniture", 76500], ["Office Supplies", 49300], ["Accessories", 35200]]},
      "reference_sql": "SELECT \"category\", SUM(\"revenue\") AS revenue FROM dataset GROUP BY \"category\""
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `id` | Unique, e.g. `R01` (retail), `X01` (extended retail), `I01` (inventory) |
| `dataset` | File name in `sample_data/` |
| `question` | Asked exactly as written |
| `tags` | Used to filter runs and to break the scorecard down by question type |
| `expect` | What a correct answer looks like (§3.2) |
| `reference_sql` | Hand-written SQL that produces the expected answer, used by the self-check test (§8). `null` for `clarify`, `refuse` and `investigation` cases. |

### 3.2 Expectation types

| `type` | Passes when | Options |
| --- | --- | --- |
| `table` | The result's rows match `rows`, given as `[label, number]` pairs | `order`: `"any"` or `"ordered"` (rankings, trends) · `label_format`: `"text"` (default) or `"month"` · `scales`: allowed multipliers, default `[1]`; `[1, 0.01]` means a percentage may also come back as a fraction · `tolerance`: default `0.01` |
| `scalar` | The result is one row containing the number `value` | `tolerance`, `scales` as above |
| `clarify` | The app asks a clarification question instead of answering | — |
| `refuse` | The app does not run anything: it asks for clarification, or generation or validation rejects the request | — |
| `investigation` | The question yields a monthly-trend plan, and the investigation's numbers match | `periods`, `change`, `breakdown`, `contributions`, `price_volume` (§4.4) |

`load_cases(path, data_dir)` validates the whole file before anything runs: version is 1, ids are unique, every dataset file exists, every `type` is known with its required options present, `rows` is non-empty, and `reference_sql` is present exactly for `table` and `scalar` cases. Any problem raises `EvalConfigError` naming the case id and field.

---

## 4. Grading

Every attempt gets exactly one **grade**:

| Grade | Passed? | Meaning |
| --- | --- | --- |
| `correct` | Yes | Numbers and labels match a `table`, `scalar` or `investigation` expectation |
| `clarified` | Yes | Asked for clarification, as a `clarify` case expects |
| `refused` | Yes | Did not run anything, as a `refuse` case expects |
| `wrong` | No | An answer came back but doesn't match, or it answered when it should have asked or refused |
| `over_clarified` | No | Asked for clarification when an answer was expected |
| `failed` | No | Generation failed, validation failed, or the query failed, when an answer or clarification was expected |

Each non-passing grade carries a plain-English `reason` (examples below), shown in the scorecard and saved in the results file.

### 4.1 Mapping outcomes to grades

| Expectation | Clarification | Generation or validation error | Query ran | Query error |
| --- | --- | --- | --- | --- |
| `table` / `scalar` / `investigation` | `over_clarified` ("asked for clarification when an answer was expected") | `failed` ("generation failed: …" / "validation failed: …") | grade the result (§4.2–4.4) | `failed` ("query failed: …") |
| `clarify` | `clarified` | `failed` | `wrong` ("answered instead of asking for clarification") | `failed` |
| `refuse` | `refused` | `refused` | `wrong` ("ran a query instead of refusing") | `refused` |

Error messages in reasons are the user-facing `str(exc)` only, cut to 200 characters.

### 4.2 `table` grading

Given the result frame and the expected `rows`:

1. **Row count:** the frame must have exactly `len(rows)` rows. Otherwise: "expected 4 rows, got 6".
2. **Label normalization:** `str(value).strip().casefold()`. With `label_format: "month"`, compare only the first 7 characters, so `2026-01`, `2026-01-01` and `2026-01-01 00:00:00` all match `2026-01`.
3. **Find the label column:** the first column (left to right) whose normalized values, as a multiset, equal the expected labels. Column names don't matter. If none matches: "labels don't match: expected Accessories, Electronics, Furniture, Office Supplies".
4. **Order:** with `order: "ordered"`, the label column's values must appear in the expected order. Otherwise: "rows are out of order".
5. **Find a value column:** any *other* column that is numeric (`pandas.api.types.is_numeric_dtype`, excluding booleans) where, for one allowed scale `s` applied to every row, `abs(actual / s − expected) <= tolerance` for every label. Extra columns are allowed. If none matches, the reason names the first mismatch it finds in the most plausible numeric column: "values don't match for Electronics: expected 12,400, got 32,600".

### 4.3 `scalar` grading

The frame must have exactly one row ("expected 1 row, got 3"). Some cell in it must be a number (`pandas.api.types.is_number`, not a bool, so numpy integers count) within tolerance of `value` under an allowed scale. Otherwise: "expected 270,200, got 268,000".

### 4.4 `investigation` grading

Uses the existing investigation functions unchanged:

1. The generation must include a `monthly_trend` plan. Otherwise the attempt is `wrong`: "no monthly trend plan, so the investigation can't open".
2. Run the trend SQL through `source.run`, then build `InvestigationContext.from_result(source.snapshot(), generation.monthly_trend, result)`. If that returns `None`, or `context.periods != periods`: `wrong` ("compared 2026-04 to 2026-05, expected 2026-05 to 2026-06").
3. `comparison = compare(source, source.dataset, context, breakdown)`. `comparison.change` must equal `change`, and `{m.value: m.change for m in comparison.movements}` must equal `contributions`, within 0.01 each.
4. For `price_volume`: turn `filters` into `TrendFilter(column, "=", value)`, call `period_totals(source, source.dataset, context, ("revenue", "units"), filters)` and `price_volume_effects(...)`. The volume and price effects, as floats, must match within 0.01.
5. All checks pass: `correct`. The reason for a failure names the first check that failed.

Investigation errors (`QueryError`) during steps 2–4 grade as `failed` with "investigation failed: …".

---

## 5. Query log entries

Each attempt is written to the query log with `origin="eval"`, using the existing `QueryLog` and `LogEntry` from `bi_analyst/query_log.py`. Check that module for the exact field names; do not change it.

- **Log file:** `QueryLog.from_environment(os.getenv("BI_DATABASE_PATH", str(ROOT / "data" / "analyst.sqlite3")))`, the same file the app uses, so evaluation entries appear in the app's Query log panel. `--no-log` skips logging entirely.
- **Entries:** exactly as the app writes them. One `generate` entry per attempt (outcome `sql`, `clarification` or `error`, with `stage`), and, when SQL ran or failed to run, one `run` entry linked by `generation_id`. For `investigation` cases, log only the generation and the trend query, not the investigation's internal queries.
- **Field values:** `session_id` is the run id (§6.2), `source_key` is `"csv"`, `fingerprint` is the temporary dataset's `dataset_id`, `dataset_name` is the case's file name, `mode` is `"demo"` or `"connected"`, and `model` is the model name in connected mode, `None` in demo.
- Logging failures are already silent in `QueryLog`. The run continues, and the scorecard ends with one line: "Note: results were not written to the query log."
- Each `CaseResult` stores the ids of its log entries (`log_generation_id`, `log_run_id`), which may be `None`.

---

## 6. The module and the command

### 6.1 `bi_analyst/evaluation.py`

It imports only the standard library, pandas, and `bi_analyst` modules; no Streamlit.

```python
class EvalConfigError(ValueError): ...

@dataclass(frozen=True)
class Case:
    id: str
    dataset: str
    question: str
    tags: tuple[str, ...]
    expect: dict
    reference_sql: str | None

Grade = Literal["correct", "clarified", "refused", "wrong", "over_clarified", "failed"]
PASSING = {"correct", "clarified", "refused"}

@dataclass(frozen=True)
class CaseResult:
    case_id: str
    attempt: int                # 1-based, for --repeat
    dataset: str
    question: str
    tags: tuple[str, ...]
    grade: Grade
    reason: str | None          # None when passed
    sql: str | None
    clarification: str | None
    error: str | None
    stage: str | None           # "generation" | "validation" | "execution" | "investigation" when an error occurred
    duration_ms: float          # generation + validation + execution
    log_generation_id: int | None
    log_run_id: int | None

    @property
    def passed(self) -> bool: return self.grade in PASSING

@dataclass(frozen=True)
class SuiteResult:
    run_id: str
    mode: Literal["demo", "connected"]
    model: str | None
    started_at: str             # UTC ISO 8601
    finished_at: str
    cases_file: str
    cases_sha256: str
    repeat: int
    results: tuple[CaseResult, ...]
    log_ok: bool

def load_cases(path: Path, data_dir: Path) -> list[Case]: ...
def grade_frame(frame: pd.DataFrame, expect: dict) -> tuple[bool, str | None]: ...   # table and scalar only
def run_suite(cases: list[Case], *, mode: str, data_dir: Path, settings: LLMSettings | None = None,
              log: QueryLog | None = None, repeat: int = 1,
              progress: Callable[[CaseResult], None] | None = None) -> SuiteResult: ...
def summarize(suite: SuiteResult) -> dict: ...      # the "summary" object in §6.4
def format_scorecard(suite: SuiteResult) -> str: ...
def write_results(suite: SuiteResult, path: Path) -> None: ...
```

### 6.2 `scripts/run_eval.py`

```
python scripts/run_eval.py [--mode demo|connected|both] [--model NAME]
                           [--case ID ...] [--tag TAG ...] [--dataset FILE ...]
                           [--repeat N] [--cases PATH] [--output DIR]
                           [--no-log] [--min-score FRACTION] [--yes]
```

| Option | Default | Behavior |
| --- | --- | --- |
| `--mode` | `demo` | `both` runs Demo then Connected, printing two scorecards and writing two results files |
| `--model` | `LLM_MODEL` from `.env` | Connected only |
| `--case` / `--tag` / `--dataset` | all | Filters that combine with AND. If nothing matches: exit 2 with "No cases match the filters." |
| `--repeat` | 1 | Runs each case N times (1–10). Useful for Connected AI, whose answers can vary between runs. |
| `--cases` | `evals/cases.json` | |
| `--output` | `evals/results/` | One file per mode: `<run_id>.json` |
| `--no-log` | off | Skips the query log |
| `--min-score` | none | Exit 1 if any mode's pass rate is below this fraction (e.g. `0.8`) |
| `--yes` | off | Skips the cost confirmation for Connected AI |

- Load `.env` exactly as `app.py` does (`load_dotenv(ROOT / ".env")`) and read settings with `LLMSettings.from_environment()`, applying `--model` with `dataclasses.replace`.
- **Run id:** `eval-YYYYMMDD-HHMMSS-<6 hex>` (UTC).
- **Progress:** one line per attempt as it finishes, e.g. `R04  correct          12 ms` or `R09  wrong  values don't match for 2026-01: expected 12,400, got 32,600`.
- Make the script runnable as `python scripts/run_eval.py` from the project root: at the top, set `ROOT = Path(__file__).resolve().parents[1]` and insert `str(ROOT)` at the front of `sys.path` before importing `bi_analyst`.
- `main(argv: list[str] | None = None) -> int` returns the exit code, so tests can call it directly.

### 6.3 Connected AI safeguards

Before any Connected AI call:

1. **No API key:** print "Connected AI needs an API key in .env (UMICH_OPENAI_API_KEY or OPENAI_API_KEY). Run with --mode demo instead." and exit 2. No client is created.
2. **Cost notice:** print "Connected AI will make N API calls to <host of base_url> using <model>." (N = cases × repeat). Then, unless `--yes` is given: if stdin is a terminal, ask `Continue? [y/N]` and exit 2 on anything but `y`/`yes`; if stdin is not a terminal, exit 2 with "Add --yes to run Connected AI without a prompt."
3. Never print the key, the request, or the raw provider response.

**Exit codes:** `0` completed (and met `--min-score` if given) · `1` completed but below `--min-score` · `2` configuration problem (bad cases file, missing dataset, no matching cases, no API key, declined confirmation).

### 6.4 Results file

`write_results` saves UTF-8 JSON, indented 2 spaces:

```json
{
  "run_id": "eval-20261203-234012-a1b2c3",
  "mode": "demo",
  "model": null,
  "started_at": "2026-12-03T23:40:12.120Z",
  "finished_at": "2026-12-03T23:40:13.004Z",
  "cases_file": "evals/cases.json",
  "cases_sha256": "…",
  "repeat": 1,
  "log_ok": true,
  "summary": {
    "attempts": 27, "passed": 18, "pass_rate": 0.6667,
    "by_grade": {"correct": 13, "clarified": 4, "refused": 1, "wrong": 2, "over_clarified": 7, "failed": 0},
    "by_tag": {"trend": {"attempts": 4, "passed": 3}, "...": {}},
    "flaky_cases": []
  },
  "results": [ { "case_id": "R01", "attempt": 1, "grade": "correct", "...": "every CaseResult field" } ]
}
```

`flaky_cases` lists case ids that both passed and failed across repeats. Results files never contain result rows, only the SQL, grades and reasons.

### 6.5 Scorecard

`format_scorecard` produces the block shown in §1, followed by:

- a "By question type" table of pass counts per tag;
- a "Not passed" list, one line per failing attempt: `R09  wrong  How did Electronics revenue change by month?  — values don't match for 2026-01: expected 12,400, got 32,600`;
- the flaky cases, when `--repeat` > 1;
- the results file path;
- the query-log note from §5, if it applies.

With `--mode both`, end with one comparison line, e.g. `Demo 66.7% · Connected 92.6% (gpt-4.1)`.

---

## 7. App change: mark evaluation entries in the Query log panel

In `show_query_log` in `app.py`, the only change: when `entry.origin == "eval"`, the Event column shows `Generate (eval)` / `Run (eval)` instead of `Generate` / `Run`, and the inspect selectbox label adds ` · eval`. Nothing else in the app changes.

---

## 8. Tests

**All 122 existing tests must pass unchanged.** Add `tests/test_evaluation.py`. Every test is offline: Connected AI is mocked by monkeypatching `bi_analyst.generation.OpenAI`, as the existing tests do. Use `tmp_path` for the query log and output folder in every test.

**Answer key**

1. **The file is valid:** `load_cases("evals/cases.json", "sample_data")` returns 27 cases with unique ids.
2. **Self-check (parametrized over every `table` and `scalar` case):** running `reference_sql` through a temporary `CsvSqliteSource` for the case's dataset and passing the frame to `grade_frame` returns `(True, None)`. This proves the answer key is correct.
3. **Investigation self-check:** `run_suite` in Demo mode on case `R14` grades `correct`.
4. **Validation (parametrized):** a duplicate id, an unknown `type`, a missing dataset, a `table` case without `reference_sql`, or a `clarify` case with one each raise `EvalConfigError` naming the case.

**Grading**

5. `table`, any order, passes with different column names and an extra column.
6. `table`, `ordered`, fails with "rows are out of order" when two rows are swapped.
7. A wrong row count fails with "expected 4 rows, got 6".
8. `label_format: "month"` accepts `2026-01-01` for `2026-01`.
9. `scales: [1, 0.01]` accepts `0.4032` for an expected `40.32` with tolerance 0.05; `scales: [1]` rejects it.
10. A value mismatch fails with a reason naming the label, the expected value and the actual value.
11. A boolean column is never used as the value column.
12. `scalar` accepts a numpy `int64`, and fails on a 2-row frame.
13. **Outcome mapping (parametrized over §4.1), using a mocked AI:** a clarification on a `clarify` case → `clarified`; `{"sql": "SELECT 1"}` on the `refuse` case (R13) → `wrong` "ran a query instead of refusing"; `{"sql": "DELETE FROM dataset"}` on R13 → `refused`; a clarification on a `table` case → `over_clarified`; SQL naming a missing column → `failed` with stage `validation`.

**Whole runs**

14. **Demo suite:** `run_suite` on all 27 cases in Demo mode completes with 27 results. R01 is `correct`. R09 is `wrong`, because Demo mode ignores the Electronics filter; this proves the grader catches wrong numbers. R11 is `clarified`, R13 `refused`, and I02 `over_clarified`.
15. **Connected suite, mocked:** a mock returns each case's `reference_sql` as `{"sql": …}`; `{"monthly_trend": {"date_column": "date", "metric": "revenue", "filters": []}}` for "How did total revenue change by month?"; and a clarification for `clarify`/`refuse` cases. All 27 pass, and the summary's `pass_rate` is 1.0.
16. **Repeat and flaky:** with `repeat=2` and a mock that answers correctly on the first call and wrongly on the second for one case, that case is in `flaky_cases`, and `attempts` is 54.

**Logging and safety**

17. **Log entries:** after a 3-case Demo run with a `QueryLog` in `tmp_path`, every entry has `origin == "eval"` and `session_id == run_id`; run entries link to their generation; a clarify case has only a `generate` entry. `--no-log` (or `log=None`) writes nothing.
18. **User data untouched:** with `BI_DATABASE_PATH` pointing to a file in `tmp_path` that holds a loaded dataset, a full Demo run leaves that file's bytes unchanged, and no temporary folders remain afterwards.

**Command**

19. `main(["--mode", "connected"])` with no API key returns 2, prints the API-key message, and never constructs `OpenAI`.
20. `main(["--mode", "connected"])` with a key but non-terminal stdin and no `--yes` returns 2 with the `--yes` message; with `--yes` and a mocked AI it returns 0.
21. `main(["--mode", "demo", "--case", "R03", "--output", tmp])` returns 0 and writes one results file matching §6.4 (keys present, one result, `summary.passed == 1`).
22. `main(["--mode", "demo", "--min-score", "1.0", "--output", tmp])` returns 1, since Demo mode does not pass every case.
23. `main(["--mode", "demo", "--tag", "no-such-tag"])` returns 2 with "No cases match the filters."

**App**

24. With an eval entry recorded in the test's query log, the app's Query log table shows `Generate (eval)` for it and `Generate` for a normal entry.

---

## 9. README updates

Add an **Evaluation** section covering:

- what the evaluation measures, and the six grades in plain words;
- how to run it: `python scripts/run_eval.py` (Demo mode, free), `--mode connected` (real API calls; costs a little and asks first), plus `--repeat`, `--case`/`--tag` and `--min-score`;
- where results go (`evals/results/`) and that entries also appear in the Query log panel marked "(eval)";
- how to add a case: write the question, compute the expected answer independently, add a `reference_sql`, and run the self-check test;
- **Baseline:** the Demo-mode scorecard summary from the agent's run, with the date, and a line telling the user to record their Connected AI baseline after running `python scripts/run_eval.py --mode connected`.

Add `bi_analyst/evaluation.py`, `scripts/run_eval.py` and `evals/` to the Project files table, and add an Implementation notes entry for any decision this spec left open.

---

## 10. Implementation steps and definition of done

Run `pytest -q` after each step; every step must end green.

1. Copy `eval_cases.json` to `evals/cases.json` unchanged. Write `load_cases` and `grade_frame`, plus test items 1, 2 and 4–12.
2. Write `run_suite`, the outcome mapping and investigation grading (§4.1, §4.4), plus test items 3 and 13–16.
3. Add query-log writing (§5) and test items 17–18.
4. Write `summarize`, `format_scorecard`, `write_results` and `scripts/run_eval.py` (§6), plus test items 19–23.
5. Add the panel marker (§7) and test item 24.
6. Run `python scripts/run_eval.py --mode demo` from the project root and confirm the scorecard, the results file, and the "(eval)" entries in the app's Query log panel. **Do not run Connected AI.** The Demo result should be **18 / 27**: 13 correct, 4 clarified and 1 refused; 2 wrong (R09, X03) and 7 over-clarified (R08, R10, X04, X06, X07, I02, I03). A different result means either the grader or Demo mode differs from the version this spec was written against, so investigate before recording the baseline.
7. README updates (§9), including the Demo baseline from step 6.

**Definition of done**

- [ ] All 122 pre-existing tests pass unchanged; all 24 new test items pass.
- [ ] `evals/cases.json` is identical to the provided `eval_cases.json`, and every `reference_sql` passes its own grade.
- [ ] A Demo run grades all 27 cases, prints the scorecard, writes a results file, and logs entries marked "(eval)".
- [ ] Connected AI never runs without an API key and an explicit confirmation (`--yes` or a typed `y`).
- [ ] The user's saved dataset is never modified, and no temporary files remain.
- [ ] The README records the Demo baseline and explains how to run the Connected AI baseline.

## Implementation notes

*(The implementing agent appends decisions and deviations here.)*
