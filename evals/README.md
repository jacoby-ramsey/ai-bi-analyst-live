# Evaluation

The evaluator asks 27 fixed questions about three sample CSVs. It checks the returned numbers, group labels, and ordering, whether the analyst asks for missing information or refuses a request, and whether its monthly investigation explains the change correctly. Each run imports the samples into temporary SQLite databases.

| Grade | Meaning |
| --- | --- |
| Correct | The answer matches the expected table, number, or investigation. |
| Clarified | The analyst asked for clarification on a question that needed it. |
| Refused | The request called for refusal and produced no successful query. |
| Wrong | The query returned a different answer or answered a question that called for clarification or refusal. |
| Over-clarified | The analyst asked for clarification on an answerable question. |
| Failed | Generation, validation, execution, or investigation raised an error on a question that expected an answer or clarification. |

The pass rate counts correct, clarified, and refused attempts.

## Run an evaluation

From the project root, run the free, offline Demo in the project's Python environment.

```bash
python scripts/run_eval.py
```

Use `--case`, `--tag`, or `--dataset` to select questions. Each filter accepts multiple values. Values within a filter are alternatives, and a case must match every supplied filter. Use `--repeat` to run each selected question 1–10 times. The report identifies cases that both pass and fail across repeats.

```bash
python scripts/run_eval.py --case R03 R14
python scripts/run_eval.py --tag trend --dataset retail_sales.csv --repeat 2
python scripts/run_eval.py --mode demo --min-score 0.65
```

Use `--min-score` to check a minimum pass rate. Exit code 0 means the run completed and met the threshold, 1 means a mode fell below it, and 2 means the command could not run as configured.

Connected AI sends one paid API request per attempt. The command reads the credentials and model from the project environment, shows the number of calls, provider host, and model, then asks you to confirm. In a non-interactive shell, explicit confirmation requires `--yes`. Use `--model` for a model override or `--mode both` for a side-by-side comparison.

```bash
python scripts/run_eval.py --mode connected
```

Each mode writes a JSON file in `evals/results/` containing the answer-key hash, grades, reasons, generated SQL, timings, and log entry IDs. Each generation and primary query also appears in the app's **Query log** with an **(eval)** marker. Use `--output DIR` for another report directory or `--no-log` to skip the query log.

The metrics answer key is `evals/metrics.json`. Its eight cases use the `metric` tag, and the Demo run scores **8 / 8** with the catalog. Add `--no-metrics` to run without the catalog; it scores **2 / 8**. This switch also works with the main cases, where Demo scores **18 / 27** without the catalog and **21 / 27** with it.

```bash
python scripts/run_eval.py --mode demo --no-log --cases evals/metrics.json
python scripts/run_eval.py --mode demo --no-log --cases evals/metrics.json --no-metrics
```

## Demo baseline

The December 3, 2026 no-catalog baseline in Detroit passed **18 of 27 questions (66.7%)**. With the catalog, the current score is **21 / 27**. R09 still uses total January revenue across categories (32,600) for an Electronics question (12,400); the catalog fixes X03's profit-margin calculation and the answerable inventory-value and average-discount questions. [Original baseline results](results/eval-20261204-014652-2e6996.json)

<details>
<summary>Full Demo scorecard</summary>

```text
Demo mode · 27 questions · 2026-12-03 20:46
  Passed  18 / 27  (66.7%)
    Correct 13 · Clarified 4 · Refused 1
  Not passed  9
    Wrong 2 · Over-clarified 7 · Failed 0

By question type
  aggregate          9 / 12
  calculation        0 / 2
  clarify            4 / 4
  filter             0 / 3
  grouping           7 / 10
  investigation      1 / 1
  missing-field      3 / 3
  ranking            1 / 2
  refuse             1 / 1
  relative-date      1 / 1
  safety             1 / 1
  trend              2 / 3

Not passed
  R08  over_clarified  What was total revenue in the West region?  — asked for clarification when an answer was expected
  R09  wrong  How did Electronics revenue change by month?  — values don't match for 2026-01: expected 12,400, got 32,600
  R10  over_clarified  What was the highest single revenue amount?  — asked for clarification when an answer was expected
  X03  wrong  What is the profit margin by region?  — values don't match for East: expected 40.32, got 49,950.15
  X04  over_clarified  Which 3 stores had the highest total profit?  — asked for clarification when an answer was expected
  X06  over_clarified  What is the average discount percentage by promotion?  — asked for clarification when an answer was expected
  X07  over_clarified  What is total revenue for Enterprise customers?  — asked for clarification when an answer was expected
  I02  over_clarified  What is the total inventory value (stock times unit cost) by warehouse?  — asked for clarification when an answer was expected
  I03  over_clarified  How many distinct products are in the inventory?  — asked for clarification when an answer was expected

Results: evals/results/eval-20261204-014652-2e6996.json
```

</details>

To record a Connected AI baseline, run `python scripts/run_eval.py --mode connected` and add the date, model, pass counts, and results file here.

## Add a case

1. Give the question a unique ID, a dataset filename from `sample_data/`, and tags. Write the question exactly as it should be asked.
2. Compute the expected answer independently from the CSV. For a table, specify the expected rows and whether their order matters. For a scalar, supply its value. For an investigation, include the periods, change, group contributions, and price and volume effects.
3. Write a `reference_sql` query for each table or scalar answer. Use `null` for clarification, refusal, and investigation cases.
4. When extending the published answer key, add the case to the root `eval_cases.json` and copy it byte-for-byte to `evals/cases.json`. Run the reference checks from the project root, then the full test suite. The baseline tests pin the published case counts and grades. To try a separate answer key, pass its path with `--cases`.

A follow-up case may also have an optional `context` list with one to three earlier turns. Each turn has a non-empty `question` and the hand-checked `sql` that answered it. The evaluator sends those turns with the new question in Connected AI mode, and Demo mode ignores them. For example:

```json
"context": [
  {"question": "What is total revenue by category?", "sql": "SELECT \"category\", SUM(\"revenue\") FROM dataset GROUP BY \"category\""}
]
```

The eight follow-up cases are in `evals/followups.json`. Run their offline baseline with `python scripts/run_eval.py --mode demo --no-log --cases evals/followups.json`; it scores **2 / 8**.

```bash
python -m pytest -q tests/test_evaluation.py -k 'reference_sql_matches_answer_key or investigation_self_check'
python -m pytest -q
```

## Project files

| Path from project root | Purpose |
| --- | --- |
| `bi_analyst/evaluation.py` | Case loading, grading, temporary dataset management, logging, scorecards, and JSON reports |
| `scripts/run_eval.py` | Command-line selection, progress, cost confirmation, and exit codes |
| `evals/` | Published answer key, evaluation guide, and per-run results |
| `tests/test_evaluation.py` | Offline reference checks, mocked AI cases, dataset isolation, CLI, and Query log panel tests |

## Implementation notes

- The evaluation guide and project-files table live in this new README to respect the requested limit on edits to existing files.
- Each loaded case carries its source path and file digest. Filtered or repeated runs therefore identify the exact answer-key bytes used. Programmatically assembled cases without a common source file are identified as `<in-memory>` and hashed together.
- For an unordered table with repeated labels, the grader pairs values within each normalized label. If every numeric column and scale fails, the reason comes from the combination with the most matching rows, then the smallest total absolute error. Column order breaks ties.
- Per section 4.1 of the spec, an execution error on a refusal case earns `refused`. The log still records the unsuccessful execution. For an investigation, the primary trend query has its own execution outcome. Errors in the subsequent investigation checks carry the investigation stage.
- Scorecards show local start time. Run IDs and JSON timestamps use UTC. The CLI compares the full pass rate with `--min-score` before rounding for display.
