"""Run the analyst evaluation from the command line."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

from bi_analyst.evaluation import (
    KEY_REQUIRED,
    CaseResult,
    EvalConfigError,
    format_scorecard,
    load_cases,
    run_suite,
    summarize,
    write_results,
)
from bi_analyst.generation import LLMSettings
from bi_analyst.metrics import MetricCatalogError, catalog_path_from_environment, load_catalog
from bi_analyst.query_log import QueryLog


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Grade the analyst's answers to the evaluation questions.")
    default_dir = Path("evals") if Path.cwd() == ROOT else ROOT / "evals"
    parser.add_argument("--mode", choices=("demo", "connected", "both"), default="demo")
    parser.add_argument("--model", help="Override LLM_MODEL for Connected AI")
    parser.add_argument("--case", nargs="+", action="extend", default=[], metavar="ID")
    parser.add_argument("--tag", nargs="+", action="extend", default=[], metavar="TAG")
    parser.add_argument("--dataset", nargs="+", action="extend", default=[], metavar="FILE")
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1, metavar="N")
    parser.add_argument("--cases", type=Path, default=default_dir / "cases.json", metavar="PATH")
    parser.add_argument("--output", type=Path, default=default_dir / "results", metavar="DIR")
    parser.add_argument("--no-log", action="store_true", help="Skip the app's query log")
    parser.add_argument("--no-metrics", action="store_true", help="Run without the metrics catalog")
    parser.add_argument(
        "--no-repair", action="store_true",
        help="Turn off the automatic fix (one extra AI call for SQL that fails the check)",
    )
    parser.add_argument("--min-score", type=float, metavar="FRACTION", help="Minimum pass rate from 0 to 1")
    parser.add_argument("--yes", action="store_true", help="Confirm the cost of Connected AI without a prompt")
    return parser


def _confirm_connected(settings: LLMSettings, count: int, yes: bool, *, repair: bool = True) -> None:
    if not settings.api_key.strip():
        raise EvalConfigError(KEY_REQUIRED)
    try:
        url = urlsplit(settings.base_url)
        host = url.hostname
    except ValueError:
        raise EvalConfigError("LLM_BASE_URL must be an HTTP or HTTPS URL with a host.") from None
    if not host or url.scheme not in ("http", "https"):
        raise EvalConfigError("LLM_BASE_URL must be an HTTP or HTTPS URL with a host.")
    print(f"Connected AI will make {count} API calls to {host} using {settings.model}.")
    if repair:
        print(f"Automatic fixes can add up to {count} more calls, one per question that fails the check.")
    if yes:
        return
    if sys.stdin is None or not sys.stdin.isatty():
        raise EvalConfigError("Add --yes to run Connected AI without a prompt.")
    try:
        answer = input("Continue? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip().casefold() not in ("y", "yes"):
        raise EvalConfigError("Connected AI run cancelled.")


def _progress(result: CaseResult) -> None:
    detail = result.reason or f"{result.duration_ms:.0f} ms"
    print(f"{result.case_id}  {result.grade:<14}  {detail}", flush=True)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)

    load_dotenv(ROOT / ".env")
    try:
        if args.min_score is not None and not 0 <= args.min_score <= 1:
            raise EvalConfigError("--min-score must be a fraction from 0 to 1.")
        data_dir = ROOT / "sample_data"
        tags = set(args.tag)
        cases = [
            case for case in load_cases(args.cases, data_dir)
            if (not args.case or case.id in args.case)
            and (not tags or tags.intersection(case.tags))
            and (not args.dataset or case.dataset in args.dataset)
        ]
        if not cases:
            raise EvalConfigError("No cases match the filters.")

        if args.no_metrics:
            metric_catalog = None
        else:
            try:
                metric_catalog = load_catalog(catalog_path_from_environment())
            except MetricCatalogError as exc:
                raise EvalConfigError(str(exc)) from exc

        modes = ("demo", "connected") if args.mode == "both" else (args.mode,)
        settings = LLMSettings.from_environment()
        if "connected" in modes:
            if args.model is not None:
                settings = replace(settings, model=args.model)
            _confirm_connected(settings, len(cases) * args.repeat, args.yes, repair=not args.no_repair)

        args.output.mkdir(parents=True, exist_ok=True)
        if not os.access(args.output, os.W_OK | os.X_OK):
            raise EvalConfigError(f"Cannot write results to {args.output}.")
        log = None
        if not args.no_log:
            log = QueryLog.from_environment(os.getenv("BI_DATABASE_PATH", str(ROOT / "data" / "analyst.sqlite3")))

        rates = {}
        printed_metrics_off = False
        for mode in modes:
            suite = run_suite(cases, mode=mode, data_dir=data_dir, settings=settings, log=log,
                              repeat=args.repeat, progress=_progress, repair=not args.no_repair,
                              metric_catalog=metric_catalog)
            path = args.output / f"{suite.run_id}.json"
            write_results(suite, path)
            if args.no_metrics and not printed_metrics_off:
                print("Metrics catalog: off")
                printed_metrics_off = True
            print(format_scorecard(suite, results_path=path))
            summary = summarize(suite)
            rates[mode] = summary["passed"] / summary["attempts"]
        if args.mode == "both":
            print(f"Demo {rates['demo']:.1%} · Connected {rates['connected']:.1%} ({settings.model})")
        if args.min_score is not None and min(rates.values()) < args.min_score:
            return 1
    except (EvalConfigError, OSError) as exc:
        print(str(exc))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
