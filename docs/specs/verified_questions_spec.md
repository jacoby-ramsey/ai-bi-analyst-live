# Spec: Verified Questions and Feedback

**Project:** AI BI Analyst (Streamlit prototype), at `/Users/coby/Projects/AI-BI-analyst`
**Build-order step:** 6 of 12 in the feature roadmap (roadmap item #16, plus a small version of #29). This spec is self-contained.
**Baseline:** the code after step 5 (answer card), with **290 tests passing and 18 skipped** (the Postgres integration tests), and a Demo evaluation score of **18 / 27**.
**Companion file:** `verified_postgres.json`, the hand-checked questions for the Postgres demo database. Copy it to `evals/verified_postgres.json` **unchanged**.
**Audience:** An implementation agent. Follow this document literally. Where it is silent, keep the current behavior.

---

## 1. Goal and scope

Give users a reason to trust an answer at a glance, and a way to tell the app when an answer is right:

- **"Verified" label:** when the user asks a question that has a hand-checked answer, and **the numbers on screen match that answer**, the result gets a green **Verified** badge. If the numbers *don't* match, the app warns instead. That catches wrong AI answers.
- **Verified suggestions:** the suggestion buttons above the question box show hand-checked questions for the active data. The current automatic suggestions remain the fallback for data with no verified questions (the user's own CSV).
- **Feedback:** 👍 / 👎 buttons on every answer, recorded in the query log. After a 👍, the user can **save the answer as confirmed**. The next time the same question is asked about the same data, a matching result gets a **Confirmed by you** badge, and a different result gets a warning.

The decisions behind this spec:

| Decision | Choice |
| --- | --- |
| When "Verified" shows | Only when the result **matches the hand-checked answer**, re-graded every time with the existing grader. |
| Feedback | Thumbs up/down recorded in the query log, plus **Save as confirmed answer** after a thumbs-up. |
| Suggestions | **Verified questions first** (up to 4), falling back to today's automatic suggestions. |
| Postgres | **Yes**: 6 hand-checked questions for the demo database (companion file). |

**In scope**

- A new module, `bi_analyst/verification.py` (§3–§5).
- `evals/verified_postgres.json` (companion file).
- A feedback table and methods in `bi_analyst/query_log.py` (§6).
- `app.py`: verified suggestions, badges, warnings, feedback buttons and confirmed answers (§7).
- Tests and README updates.

**Out of scope (do not build)**

- Changes to `evals/cases.json`, `eval_cases.json`, `evaluation.py`, the evaluation script or its tests. Verification *reads* the answer key and *uses* `grade_frame`; it changes neither.
- Changes to how SQL is generated or run, to the investigation, to KPIs, or to the answer card layout beyond what §7 adds.
- Editing or adding hand-checked questions from inside the app, free-text feedback comments, or a page listing all confirmed answers.
- New dependencies.

**Rules for the implementing agent**

1. All existing tests must pass. You may update an existing assertion only where it checks wording or element position that this spec explicitly changes; record each one in `docs/development.md`. Never weaken assertions about numbers, safety, logging or SQL.
2. `python scripts/run_eval.py --mode demo --no-log` must still score 18 / 27.
3. Do not make real AI API calls. Tests mock the AI.
4. Never print, log, or copy the API key or any password into a file.
5. Do not run git commands.

---

## 2. What the user sees

**Suggestions** (sample `retail_sales.csv` loaded):

```
VERIFIED QUESTIONS
[What is total revenue by category?] [Rank categories by total revenue] [What is the total revenue?] [How did total revenue change by month?]
```

**Answer card badges,** added after the existing badges:

```
[🔒 Read-only] [Demo rules] [CSV · retail_sales.csv] [✓ Verified]               ← numbers match the checked answer
[🔒 Read-only] [AI · gpt-4.1] [CSV · my_sales.csv] [👍 Confirmed by you]       ← matches the user's saved answer
```

**Mismatch warning** (e.g. "How did Electronics revenue change by month?" in Demo mode, which ignores the Electronics filter):

```
⚠ This question has a hand-checked answer, and this result doesn't match it: values don't match for 2026-01:
  expected 12,400, got 32,600. Check the steps and SQL under How this was answered.
```

**Feedback** (below Download CSV):

```
Was this answer right?  [👍 Helpful] [👎 Not right]
→ after 👍:  Thanks, recorded.  [Save as confirmed answer]
→ after saving:  Saved. Next time you ask this about this data, a matching result is marked "Confirmed by you".
```

---

## 3. Verified questions (`bi_analyst/verification.py`)

### 3.1 Sources of verified questions

1. **CSV:** the `table` and `scalar` cases in `evals/cases.json`, loaded with the existing `evaluation.load_cases(path, data_dir)`. Each applies to the sample file named in its `dataset` field. `clarify`, `refuse` and `investigation` cases are **not** verified questions.
2. **Postgres:** `evals/verified_postgres.json` (companion file):
   ```json
   {
     "version": 1, "source": "postgres", "schema": "sales",
     "identity": {"sql": "SELECT (SELECT count(*) FROM sales.orders) AS orders, (SELECT SUM(revenue) FROM sales.order_items) AS revenue",
                  "expect_row": [24, 270200]},
     "cases": [ {"id": "P01", "question": "...", "tags": [...], "expect": {...}, "reference_sql": "..."}, ... ]
   }
   ```
   Six cases, P01–P06: revenue by category, by month and by region, profit by category (through a join), units by product, and total revenue. The `expect` objects use the same format as the answer key. All six `reference_sql` queries and the identity query were checked against the seeded demo database, and every one passes `grade_frame`.

```python
@dataclass(frozen=True)
class VerifiedCase:
    id: str                       # "R01", "P04", ...
    question: str
    expect: dict                  # same format as evals/cases.json
    reference_sql: str
    source: Literal["csv", "postgres"]
    target: str                   # CSV file name, or Postgres schema name

def load_verified_cases(cases_path: Path, postgres_path: Path, data_dir: Path) -> list[VerifiedCase]: ...
```

`load_verified_cases` validates the Postgres file: version 1, unique ids, `expect` valid (reuse the answer-key validation in `evaluation.py` if it can be called without changes; otherwise mirror its rules), and `reference_sql` present. A problem raises `ValueError` naming the case id. A missing Postgres file means no Postgres cases, not an error.

### 3.2 Which questions apply to the active data

```python
def applicable_cases(cases, source, dataset, snapshot, data_dir) -> list[VerifiedCase]: ...
```

- **CSV:** a case applies only if `dataset.filename == case.target` **and the loaded data is the same as the sample file.** To check: import `data_dir / case.target` into a temporary `CsvSqliteSource` (a temporary folder, deleted afterwards). Read every row from both with `run("SELECT * FROM dataset", fingerprint, row_limit=row_count + 1)`, and compare the two frames with `DataFrame.equals`. Treat datasets with more than 1,000 rows as not matching, without reading them. This was tested: the real sample matches, and a copy with one edited value and the same file name doesn't. That prevents false warnings on modified files.
- **Postgres:** cases apply only if `source.key == "postgres"`, `snapshot.default_schema == case.target`, and running the file's identity query through `source.run` returns exactly `expect_row`. Any `QueryError` or `SourceError` means not applicable.
- **Cache** the result in `st.session_state` (in `app.py`) under `verified_cases_key = (source.key, fingerprint)`, so the comparison runs once per dataset or schema, not on every rerun. Clear the cache when the key changes.

### 3.3 Matching a question and checking the result

```python
def normalize_question(text: str) -> str:
    # casefold, collapse runs of whitespace to one space, strip, then strip trailing "?", ".", "!" and spaces
def find_case(question: str, cases: list[VerifiedCase]) -> VerifiedCase | None:  # first case whose normalized question matches
def check_verified(case: VerifiedCase, frame: pd.DataFrame) -> tuple[bool, str | None]:
    return evaluation.grade_frame(frame, case.expect)
def verified_suggestions(cases: list[VerifiedCase], limit: int = 4) -> list[str]:  # case questions in file order, unique, up to limit
```

### 3.4 Expected behavior on the sample data (Demo mode)

| Question | Case | Result |
| --- | --- | --- |
| What is total revenue by category? | R01 | **Verified** |
| How did total revenue change by month? | R04 | **Verified** |
| How did Electronics revenue change by month? | R09 | **Mismatch warning**: values don't match for 2026-01, expected 12,400, got 32,600 |
| What is the profit margin by region? (`retail_sales_extended.csv`) | X03 | **Mismatch warning** (Demo mode sums profit instead of computing a margin) |
| Which five product categories generated the most revenue? | none | No badge, no warning |

Suggestions per dataset: `retail_sales.csv` → R01, R02, R03, R04; `retail_sales_extended.csv` → X01, X02, X03, X04; `inventory.csv` → I01, I02, I03; Postgres demo → P01, P02, P03, P04; any other CSV → today's `suggested_questions(dataset)`.

---

## 4. Confirmed answers (`bi_analyst/verification.py`)

### 4.1 Storage

A JSON file, at `BI_CONFIRMED_ANSWERS_PATH` if set, otherwise `confirmed_answers.json` in the same folder as `BI_DATABASE_PATH` (default `data/`, already gitignored).

```json
{"version": 1, "answers": [
  {"id": "3f2a…", "saved_at": "2026-12-05T22:10:03Z", "question": "What is total revenue by region?",
   "question_key": "what is total revenue by region", "source_key": "csv", "identity": "9c41…",
   "sql": "SELECT …", "row_count": 3, "rows": [["Central", "95300.00"], ["East", "83100.00"], ["West", "91800.00"]]}
]}
```

```python
class ConfirmedAnswers:
    def __init__(self, path: Path | str): ...
    @classmethod
    def from_environment(cls, database_path: Path | str) -> "ConfirmedAnswers": ...
    available: bool
    last_error: str | None
    def find(self, question: str, source_key: str, identity: str) -> dict | None: ...
    def save(self, question: str, source_key: str, identity: str, sql: str, frame: pd.DataFrame) -> dict | None: ...
    def remove(self, answer_id: str) -> bool: ...
```

- `save` replaces any existing answer with the same (`question_key`, `source_key`, `identity`). It stores at most 500 canonical rows; a result with more rows can't be saved and `save` returns `None`.
- Writes go to a temporary file in the same folder, then `os.replace`, so a crash never leaves a half-written file.
- Like `QueryLog`, any `OSError`, `ValueError` or JSON error sets `available = False` and `last_error = "Confirmed answers could not be saved. Check BI_CONFIRMED_ANSWERS_PATH."`. Methods then return `None` or `False`, and **never raise into the app**. A missing file just means no answers yet.
- Keep at most 500 saved answers; when saving would exceed that, drop the oldest.

### 4.2 Identity and comparison

```python
def answer_identity(source, dataset, snapshot) -> str:
    # CSV: sha256 hex of json.dumps([dataset.filename, dataset.row_count, [[c.name, c.kind] for c in dataset.columns]])
    # Postgres: "postgres:" + snapshot.fingerprint
def canonical_rows(frame: pd.DataFrame) -> list[list[str]]:
    # each cell: missing -> ""; bool -> "true"/"false"; other numbers -> f"{float(v):.2f}" (with "-0.00" -> "0.00");
    # everything else -> str(v).strip(). Rows sorted. Column names ignored.
def matches_confirmed(answer: dict, frame: pd.DataFrame) -> bool:
    return answer["rows"] == canonical_rows(frame)
```

The identity deliberately uses only the file name and shape. If the data changes but keeps its shape, the saved answer still applies, and a changed result produces the "differs from the answer you confirmed" warning, which correctly tells the user something changed.

---

## 5. Putting it together

```python
@dataclass(frozen=True)
class AnswerCheck:
    verified_case: VerifiedCase | None   # the matching hand-checked question, if any
    verified: bool                       # numbers match that case
    mismatch_reason: str | None          # from grade_frame, when they don't
    confirmed: dict | None               # the user's saved answer for this question and data, if any
    confirmed_matches: bool

def check_answer(question, frame, cases, confirmed_store, identity, source_key) -> AnswerCheck: ...
```

---

## 6. Feedback in the query log (`bi_analyst/query_log.py`)

Add a second table to the same log file. **Do not** change the `query_log` table, its columns, or `PRAGMA user_version` (still 1; an existing test checks it).

```sql
CREATE TABLE IF NOT EXISTS query_feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT    NOT NULL,                          -- UTC ISO 8601 with milliseconds, like query_log
    run_id      INTEGER NOT NULL,                          -- the query_log id of the run entry
    rating      TEXT    NOT NULL CHECK (rating IN ('up', 'down')),
    session_id  TEXT    NOT NULL
);
```

- Run this `CREATE TABLE IF NOT EXISTS` on every connection, not only when the database is new, so existing log files gain the table.
- New methods, failing silently exactly like the existing ones:
  - `record_feedback(run_id: int, rating: str, session_id: str) -> int | None`: invalid ratings raise `ValueError`.
  - `feedback_for(run_ids: list[int]) -> dict[int, str]`: the latest rating per run id.
- `clear()` also deletes all feedback. Pruning (the 5,000-entry limit) also deletes feedback whose `run_id` was pruned.
- Disabled logging (`BI_QUERY_LOG=off`) records nothing and creates no file.
- **Query log panel:** in the "Inspect an entry" details for a `run` entry, add `Feedback: Helpful` or `Feedback: Not right` when there is feedback. Don't change the panel's table columns, because an existing test pins them.

---

## 7. App changes (`app.py`)

Line numbers refer to `app.py` at the baseline.

1. **Load once per run of the script:** `verified_cases = load_verified_cases(ROOT / "evals" / "cases.json", ROOT / "evals" / "verified_postgres.json", ROOT / "sample_data")`, cached with `st.cache_data` keyed by the files' modification times. If loading fails, show nothing verified (log nothing, show no error) and continue. Also `confirmed = ConfirmedAnswers.from_environment(<BI_DATABASE_PATH>)`.
2. **Applicable cases:** compute `applicable_cases(...)` once per `(source.key, fingerprint)` (§3.2), store it in `st.session_state["verified_cases"]`, and store the key alongside it.
3. **Suggestions (L538–547):**
   - If there are applicable cases: label `VERIFIED QUESTIONS` (same CSS class as the current label) and buttons from `verified_suggestions(...)`, keeping the existing button keys `suggestion_{index}`, layout and `set_question` callback.
   - Else, for CSV: the existing `NEED A STARTING POINT?` + `suggested_questions(dataset)`, unchanged.
   - Else, for Postgres: nothing (as today).
4. **Run:** store the run entry's id from `log_entry(event="run", outcome="ok", …)` in `st.session_state["run_log_id"]`. Add `run_log_id`, `answer_feedback` and `confirmed_saved` to the keys `clear_analysis()` pops.
5. **Answer check:** after a result exists, compute `check = check_answer(question_text, result.frame, applicable, confirmed, answer_identity(...), source.key)`.
6. **Badges (L677–689):** after the existing badges, add:
   - `st.badge("Verified", icon=":material/verified:", color="green")` when `check.verified`;
   - `st.badge("Confirmed by you", icon=":material/thumb_up:", color="blue")` when `check.confirmed_matches`.
7. **Warnings,** directly below the badges row:
   - verified case but not verified: `st.warning(f"This question has a hand-checked answer, and this result doesn't match it: {reason}. Check the steps and SQL under How this was answered.")`;
   - confirmed answer exists but doesn't match: `st.warning(f"This answer differs from the one you confirmed on {date}. Check the steps and SQL under How this was answered.")`, where `{date}` is `YYYY-MM-DD` from `saved_at`.
8. **Feedback,** after the Download CSV caption:
   - A horizontal row: `st.caption("Was this answer right?")`, then `st.button("Helpful", icon=":material/thumb_up:", key="feedback_up")` and `st.button("Not right", icon=":material/thumb_down:", key="feedback_down")`.
   - A click records `query_log.record_feedback(run_log_id, "up" or "down", session_id)` when `run_log_id` exists, and stores the rating in `st.session_state["answer_feedback"]`. Then show `st.caption("Thanks, recorded.")`, or, when there's no run id (logging off), `st.caption("Thanks. Feedback isn't recorded because the query log is off.")`.
   - After **Helpful**, when the result has at most 500 rows and `confirmed.available`: `st.button("Save as confirmed answer", key="save_confirmed")`. Saving calls `confirmed.save(...)` with the question, source key, identity, the SQL that ran and `result.frame`; sets `confirmed_saved`; and shows `st.success('Saved. Next time you ask this about this data, a matching result is marked "Confirmed by you".')`. If the result is too large, show `st.caption("Results over 500 rows can't be saved as a confirmed answer.")` instead.
   - When `check.confirmed` exists (matching or not), also show `st.button("Remove confirmed answer", key="remove_confirmed")`, which calls `confirmed.remove(id)` and reruns.
   - If `confirmed.available` is False, show its `last_error` as a caption instead of the save button.
9. **How this was answered (L723–738):** add a `**Checked against**` line when relevant:
   - `Hand-checked answer {case.id} ✓` (verified);
   - `Hand-checked answer {case.id}: doesn't match` (mismatch);
   - `Your confirmed answer from {date} ✓` or `…: differs`.

   No dataframes in this expander (existing tests rely on that).
10. Everything else in the answer card, including the order of the takeaway, KPIs, tabs, Investigate button, download and investigation panel, is unchanged.

---

## 8. Tests

**All existing tests must pass** (with only §1-allowed updates).

### 8.1 `tests/test_verification.py` (no Streamlit)

1. **Loading:** `load_verified_cases` returns the CSV table/scalar cases from `evals/cases.json` (none of type clarify, refuse or investigation) plus P01–P06. Ids are unique. A malformed Postgres file (duplicate id, bad `expect`, missing `reference_sql`) raises `ValueError` naming the case. A missing Postgres file gives CSV cases only.
2. **Normalization (parametrized):** `"  What is the TOTAL revenue?? "` → `"what is the total revenue"`; internal whitespace collapses; trailing `.`, `!` and `?` are stripped.
3. **Applicability, CSV:** with the real `retail_sales.csv` loaded, cases R01–R10 apply (table/scalar only). With a copy saved under the same file name but one revenue value changed, **no** cases apply. With `inventory.csv`, only I01–I03 apply.
4. **Verified check:** each `retail_sales.csv` table/scalar case's `reference_sql`, run through the source, passes `check_verified`. Demo mode's answer to R09 fails with a reason containing `2026-01`, `12,400` and `32,600`.
5. **Suggestions:** match the §3.4 lists for each sample file.
6. **Confirmed store:** save then find round-trips; saving the same key again replaces the entry; `remove` deletes it; with 501 saves the oldest is dropped; a result of more than 500 rows returns `None`; a path that's a directory sets `available = False` and nothing raises; the file is valid JSON after every write.
7. **Canonical rows:** column names and row order are ignored; `95300` and `95300.0` compare equal; `-0.0` equals `0`; booleans and missing values are handled.
8. **Identity:** the same CSV loaded twice gives the same identity; a different file name or column set gives a different one; Postgres uses the snapshot fingerprint.

### 8.2 `tests/test_query_log.py` additions

9. `record_feedback` and `feedback_for` round-trip, with the latest rating winning; an invalid rating raises `ValueError`; `clear()` removes feedback; pruning removes feedback for pruned runs; an existing log file without the table gains it; `PRAGMA user_version` is still 1; disabled logging writes nothing; a directory path fails silently.

### 8.3 `tests/test_app_verified.py` (Streamlit `AppTest`, `start_app` as in `tests/test_app.py`)

10. **Verified suggestions:** after loading the sample, the label `VERIFIED QUESTIONS` and four buttons with the R01–R04 questions. Clicking `suggestion_0`, then Generate and Run, gives a `Verified` badge (`st.badge` renders as markdown like `:green-badge[:material/verified: Verified]`), and "How this was answered" contains `Hand-checked answer R01 ✓`.
11. **Mismatch:** "How did Electronics revenue change by month?" in Demo mode, then Generate and Run: no Verified badge, and a warning containing `doesn't match` and `12,400`.
12. **No verified question:** "Which five product categories generated the most revenue?" gives no Verified badge and no warning.
13. **Fallback suggestions:** uploading a CSV that isn't one of the samples (e.g. a 3-row CSV built in the test) shows `NEED A STARTING POINT?` and the existing automatic suggestions.
14. **Feedback and confirmation flow:** with an uploaded non-sample CSV, ask a question, Generate, Run, click `feedback_up`. The log has an `up` rating for the run id. Click `save_confirmed`: the success message shows and `confirmed_answers.json` exists in `tmp_path`. Ask the same question again, Generate and Run: a `Confirmed by you` badge shows. Click `remove_confirmed`: the badge is gone after the next run.
15. **Confirmed mismatch:** save a confirmed answer, then edit the stored rows in the JSON file to different values. Re-asking shows the "differs from the one you confirmed on" warning.
16. **Not right:** clicking `feedback_down` records `down` and shows no save button.
17. **Logging off:** with `BI_QUERY_LOG=off`, the feedback buttons still show, and clicking one shows the "isn't recorded" caption without error.
18. **Postgres (fake source, as in `tests/test_app_postgres.py`):** a fake whose `run` returns `[[24, 270200]]` for the identity query, and the P01 rows for a revenue-by-category query, shows `VERIFIED QUESTIONS` with P01–P04 and a `Verified` badge after running P01 (mocked AI returning any SQL). A fake whose identity query returns different numbers shows no verified suggestions.

### 8.4 Integration (`tests/test_postgres_integration.py`, still skipped without a database)

19. With the demo database, the identity query returns `[24, 270200]`, and each P01–P06 `reference_sql`, run through `PostgresSource.run`, passes `check_verified`.

---

## 9. README updates

Add a short **Verified answers and feedback** section: what the Verified badge means (the numbers match a hand-checked answer); what the mismatch warning means; that suggestions show verified questions; how 👍 / 👎 and **Save as confirmed answer** work; where confirmed answers are stored (`data/confirmed_answers.json`, or `BI_CONFIRMED_ANSWERS_PATH`); and that adding a verified question means adding a case with a `reference_sql` to `evals/cases.json` (CSV, through the evaluation process) or `evals/verified_postgres.json` (Postgres). Add `BI_CONFIRMED_ANSWERS_PATH` to `.env.example` as a commented line.

---

## 10. Implementation steps and definition of done

Run `pytest -q` after each step; every step must end green.

1. Copy `verified_postgres.json` to `evals/verified_postgres.json` unchanged. Write `verification.py` §3 and §5 (verified parts), plus tests 1–5.
2. Confirmed answers (§4), plus tests 6–8.
3. Feedback in `query_log.py` (§6), plus test 9.
4. App changes (§7), plus tests 10–18.
5. Add integration test 19 (skipped without a database). If the demo database is running (`docker compose up -d`), run it with the README's integration-test command.
6. Confirm `python scripts/run_eval.py --mode demo --no-log` still scores 18 / 27.
7. Manual check: load the sample; click a verified suggestion, then Generate and Run (Verified); ask the Electronics trend question (mismatch warning); upload any small CSV of your own, then ask, run, 👍, save, and re-ask (Confirmed by you).
8. README and `.env.example` updates (§9).

**Definition of done**

- [ ] All existing tests pass; all new tests pass; the Demo evaluation is still 18 / 27.
- [ ] "Verified" shows only when the numbers match the hand-checked answer, and a mismatch shows a warning with the reason.
- [ ] Verified suggestions appear for the three sample files and the Postgres demo database; other data falls back to automatic suggestions.
- [ ] 👍 / 👎 are recorded in the query log; a 👍 answer can be saved, and is later marked "Confirmed by you" or flagged as different.
- [ ] Nothing in this feature can stop the app: unreadable files or a disabled log just hide the related parts.

## Implementation notes

*(The implementing agent appends decisions and deviations here, or in `docs/development.md`.)*
