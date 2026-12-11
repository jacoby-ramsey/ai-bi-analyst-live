"""Run with: streamlit run app.py"""

from __future__ import annotations

import hashlib
import html
import os
import re
import time
import uuid
from dataclasses import replace
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from bi_analyst.generation import (
    LLMSettings,
    generate_demo,
    suggested_questions,
)
from bi_analyst.followups import (
    chain_question_key,
    drill_fields_csv,
    drill_fields_postgres,
    drill_literal,
    drill_question,
    extend_chain,
    selection_value,
    short_question,
    text_distinct_counts,
    trail,
)
from bi_analyst.investigation import InvestigationContext
from bi_analyst.investigation_view import clear_investigation, investigation_button, show_investigation
from bi_analyst.metrics import (
    MetricCatalog,
    MetricCatalogError,
    MissingMetric,
    ResolvedMetric,
    catalog_path_from_environment,
    join_and,
    load_catalog,
    resolve_all,
    resolve_ids,
)
from bi_analyst.planning import plan_question
from bi_analyst.presentation import build_kpis, choose_chart, readable, takeaway
from bi_analyst.query_log import LogEntry, QueryLog
from bi_analyst.sources import CsvSqliteSource, SourceError
from bi_analyst.sources.postgres_source import PostgresSource
from bi_analyst.storage import RESULT_ROW_LIMIT, ImportError as CSVImportError, QueryError
from bi_analyst.verification import (
    ConfirmedAnswers,
    applicable_cases,
    answer_identity,
    check_answer,
    load_verified_cases,
    verified_suggestions,
)

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
st.set_page_config(page_title="AI BI Analyst · Your analysis workspace", page_icon="◈", layout="wide")

@st.cache_resource(show_spinner=False)
def _postgres_source(url: str, schema: str, label: str, timeout: str) -> PostgresSource:
    return PostgresSource(url, schema, label=label or None, timeout_seconds=timeout)


@st.cache_data(show_spinner=False)
def _cached_verified_cases(cases_mtime_ns: int, postgres_mtime_ns: int):
    return load_verified_cases(
        ROOT / "evals" / "cases.json",
        ROOT / "evals" / "verified_postgres.json",
        ROOT / "sample_data",
    )


@st.cache_data(show_spinner=False)
def _cached_metric_catalog(path: str, modified_ns: int) -> MetricCatalog:
    return load_catalog(path)


metric_catalog_path = catalog_path_from_environment()
try:
    metric_catalog_mtime_ns = metric_catalog_path.stat().st_mtime_ns
except OSError:
    metric_catalog_mtime_ns = -1
try:
    metric_catalog = _cached_metric_catalog(str(metric_catalog_path), metric_catalog_mtime_ns)
    metric_catalog_error = None
except MetricCatalogError as exc:
    metric_catalog = None
    metric_catalog_error = str(exc)


class _UnavailablePostgresSource:
    key = "postgres"
    dialect = "postgresql"
    display_target = ""

    def __init__(self, label: str, error: str, timeout_seconds: float):
        self.label = label
        self.last_error = error
        self._timeout_seconds = timeout_seconds

    def snapshot(self):
        return None

    def refresh(self):
        raise SourceError(self.last_error)

    def preview(self, table: str, rows: int = 8):
        raise QueryError(self.last_error)

    def validate(self, sql: str, fingerprint: str) -> None:
        raise QueryError(self.last_error, repairable=False)

    def run(self, sql: str, fingerprint: str, **kwargs):
        raise QueryError(self.last_error)

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    @property
    def execution_label(self) -> str:
        return "Executed in PostgreSQL · read-only"


def _safe_postgres_timeout(value: str) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return 5.0
    return timeout if 1 <= timeout <= 30 else 5.0


def cleanup_session_files(directory: Path) -> None:
    """Remove session stores older than 24 hours."""
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - 24 * 60 * 60
    try:
        for database in directory.glob("*.sqlite3"):
            try:
                if database.stat().st_mtime >= cutoff:
                    continue
                database.unlink()
                for suffix in ("-wal", "-shm"):
                    database.with_name(database.name + suffix).unlink(missing_ok=True)
                confirmed = directory / f"{database.stem}_confirmed.json"
                confirmed.unlink(missing_ok=True)
            except OSError:
                continue
        for confirmed in directory.glob("*_confirmed.json"):
            try:
                if confirmed.stat().st_mtime < cutoff:
                    confirmed.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        # Keep the app usable if it cannot enumerate stale session files.
        return


def clear_analysis() -> None:
    for key in (
        "generated_sql", "generated_trend", "query_result", "clarification", "analysis_error", "query_signature",
        "generated_metrics", "generation_metrics_sent",
        "generation_log_id", "generated_explanation", "tables_used", "run_log_id", "answer_feedback",
        "confirmed_saved", "repair_first_error", "generation_context", "answer_chart", "drill_value", "drill_field",
    ):
        st.session_state.pop(key, None)
    clear_investigation()


def redact_user_api_key(value: str | None) -> str | None:
    if value is None:
        return None
    key = st.session_state.get("user_api_key", "").strip()
    return value.replace(key, "[redacted]") if key else value


def connected_ai_controls(default_settings: LLMSettings) -> tuple[str, LLMSettings]:
    model = st.text_input("Model", value=default_settings.model, key="model", on_change=clear_analysis)
    provider = st.radio(
        "Provider", ["OpenAI", "U-M GPT Toolkit"], key="user_api_provider", on_change=clear_analysis,
    )
    typed_key = st.text_input(
        "API key", type="password", key="user_api_key", on_change=clear_analysis,
    )
    st.caption("Your key is used only for this session and never stored. Use a key with a spending limit.")

    key = typed_key.strip()
    if key:
        provider_url = (
            "https://api.toolkit.umgpt.umich.edu/v1"
            if provider == "U-M GPT Toolkit"
            else "https://api.openai.com/v1"
        )
        base_url = os.getenv("LLM_BASE_URL", "").strip() or provider_url
        effective_settings = replace(default_settings, api_key=key, base_url=base_url.rstrip("/"))
        st.caption("Using the key you entered.")
    else:
        effective_settings = default_settings
        if default_settings.api_key:
            st.caption("API key found in your environment.")
        else:
            st.warning("Enter an API key above to use Connected AI.")
    return model, effective_settings


def log_entry(*, repair_of: int | None = None, **fields) -> int | None:
    return query_log.record(LogEntry(
        session_id=st.session_state["log_session_id"],
        source_key=source.key,
        fingerprint=fingerprint,
        dataset_name=redact_user_api_key(dataset.filename if dataset else source.label),
        mode="demo" if mode == "Demo mode" else "connected",
        model=None if mode == "Demo mode" else redact_user_api_key(model),
        question=redact_user_api_key(question) or "",
        **{name: redact_user_api_key(value) if isinstance(value, str) else value for name, value in fields.items()},
    ), repair_of=repair_of)


def set_question(question: str) -> None:
    st.session_state.pop("followup_chain", None)
    st.session_state.pop("followup_scope", None)
    st.session_state["question"] = question
    clear_analysis()


def start_fresh() -> None:
    st.session_state.pop("followup_chain", None)
    st.session_state.pop("followup_scope", None)
    clear_analysis()


def use_followup_question(question: str) -> None:
    st.session_state["question"] = question
    clear_analysis()


def apply_styles() -> None:
    st.markdown(f"<style>{(ROOT / 'assets' / 'style.css').read_text()}</style>", unsafe_allow_html=True)


def heading(eyebrow: str, title: str, description: str, anchor: str) -> None:
    st.markdown(
        f'<div class="section-heading" id="{anchor}"><span class="eyebrow">{eyebrow}</span>'
        f'<h2>{title}</h2><p>{description}</p></div>',
        unsafe_allow_html=True,
    )


def tables_used_display(tables: tuple[str, ...]) -> str:
    if not tables:
        return ""
    if source.key == "csv" and dataset:
        return dataset.filename
    return ", ".join(tables)


def draw_chart(frame: pd.DataFrame, spec) -> None:
    plot = frame.copy()
    plot[spec.category] = plot[spec.category].map(lambda value: "(missing)" if pd.isna(value) else str(value))
    category, metric = spec.category, spec.metric
    tooltips = [
        alt.Tooltip(f"{category}:N", title=readable(category).capitalize()),
        alt.Tooltip(f"{metric}:Q", title=readable(metric).capitalize(), format=",.2f"),
    ]
    base = alt.Chart(plot)
    if spec.kind == "bar":
        allowed_values = {
            str(value) for value in frame[category].tolist()
            if not pd.isna(value) and drill_literal(value) is not None
        }
        drill = alt.selection_point(name="drill", fields=[category], on="click")
        chart = base.mark_bar(cornerRadiusEnd=4, size=28).encode(
            x=alt.X(f"{metric}:Q", title=readable(metric).capitalize(), axis=alt.Axis(format="~s")),
            y=alt.Y(f"{category}:N", title=None, sort=plot[category].tolist(), axis=alt.Axis(labelLimit=160)),
            tooltip=tooltips,
            opacity=alt.condition(drill, alt.value(1), alt.value(0.45)),
        ).add_params(drill).properties(height=max(230, min(len(plot) * 42, 650)))

        def on_chart_select() -> None:
            selected = selection_value(st.session_state.get("answer_chart"), "drill", category)
            if selected is not None:
                display = str(selected)
                if display in allowed_values:
                    st.session_state["drill_value"] = display
    else:
        chart = base.mark_line(strokeWidth=3, point=alt.OverlayMarkDef(filled=True, size=60)).encode(
            x=alt.X(f"{category}:O", title=None, sort=plot[category].tolist(), axis=alt.Axis(labelAngle=-35, labelOverlap=True)),
            y=alt.Y(f"{metric}:Q", title=readable(metric).capitalize(), axis=alt.Axis(format="~s")),
            tooltip=tooltips,
        ).properties(height=280)
    chart = chart.configure_view(strokeWidth=0).configure_axis(
        labelFontSize=13, titleFontSize=13, domain=False, ticks=False,
    )
    if spec.kind == "bar":
        st.altair_chart(
            chart, width="stretch", theme=None, key="answer_chart",
            on_select=on_chart_select, selection_mode="drill",
        )
    else:
        st.altair_chart(chart, width="stretch", theme=None)


def show_drilldown(source, dataset, snapshot, chart, frame: pd.DataFrame) -> None:
    if chart.kind != "bar":
        return

    values: dict[str, object] = {}
    for raw_value in frame[chart.category].tolist():
        if pd.isna(raw_value) or drill_literal(raw_value) is None:
            continue
        values.setdefault(str(raw_value), raw_value)
    if not values:
        return

    excluded = {chart.category}
    if source.key == "csv" and dataset is not None:
        counts_key = f"drill_text_distinct_counts:{fingerprint}"
        if counts_key not in st.session_state:
            st.session_state[counts_key] = text_distinct_counts(source, dataset)
        fields = drill_fields_csv(source, dataset, st.session_state[counts_key], excluded)
    elif snapshot is not None:
        fields = drill_fields_postgres(snapshot, excluded)
    else:
        fields = []
    if not fields:
        return

    with st.container(horizontal=True, vertical_alignment="bottom"):
        value = st.selectbox(
            "Drill into", list(values), index=None, key="drill_value",
            placeholder="Click a bar or pick a value",
        )
        field = st.pills("Break down by", fields, key="drill_field", selection_mode="single")
    if value is not None and field is not None:
        question = drill_question(chart.metric, field, chart.category, values[value])
        if question is not None:
            st.caption(question)
            st.button(
                "Use this question", key="drill_use", on_click=use_followup_question, args=(question,),
            )


def draw_kpis(kpis) -> None:
    for start in range(0, len(kpis), 4):
        row = kpis[start:start + 4]
        columns = st.columns(len(row))
        for column, kpi in zip(columns, row):
            with column:
                with st.container(border=True):
                    st.metric(kpi.label, kpi.value, delta=kpi.delta, help=kpi.help_text)


def request_query_log_clear() -> None:
    st.session_state["query_log_clear_confirm"] = False
    st.session_state["query_log_clear_requested"] = True


def show_query_log(log: QueryLog) -> None:
    cleared = log.clear() if st.session_state.pop("query_log_clear_requested", False) else None
    count = log.count()
    label = f"Query log · {count} {'entry' if count == 1 else 'entries'}"
    # Streamlit can change the expander's widget identity when its label changes.
    if st.session_state.get("query_log_panel_label") != label:
        if "query_log_panel" in st.session_state:
            st.session_state["query_log_panel"] = st.session_state["query_log_panel"]
        st.session_state["query_log_panel_label"] = label
    panel = st.expander(label, key="query_log_panel", on_change="rerun")
    if not panel.open:
        return

    entries = log.recent(50) if count else []
    csv_bytes = log.to_csv_bytes() if entries else b""
    feedback = log.feedback_for([entry.id for entry in entries if entry.event == "run"])
    links = log.repair_links([entry.id for entry in entries])
    repair_by_id = {repair_id: failed_id for failed_id, repair_id in links}
    fixed_by_id = {failed_id: repair_id for failed_id, repair_id in links}
    with panel:
        if not log.available:
            st.warning(log.last_error)
            return
        if cleared is not None:
            st.success(f"Cleared {cleared} entries.")
        if not entries:
            st.caption("No queries logged yet. Generate SQL to start the log.")
            return

        rows = []
        outcomes = {"sql": "SQL ready", "clarification": "Clarification", "ok": "OK"}
        for entry in entries:
            question = entry.question
            mode_label = "Demo" if entry.mode == "demo" else "Connected"
            if entry.mode == "connected" and entry.model:
                mode_label += f" · {entry.model}"
            row_count = "" if entry.row_count is None else str(entry.row_count)
            if entry.truncated:
                row_count += " (truncated)"
            if entry.id in repair_by_id:
                event_label = "Generate (fix, eval)" if entry.origin == "eval" else "Generate (fix)"
            else:
                event_label = entry.event.capitalize() + (" (eval)" if entry.origin == "eval" else "")
            rows.append({
                "Time": pd.Timestamp(entry.created_at).to_pydatetime().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "Event": event_label,
                "Question": question[:80] + "…" if len(question) > 80 else question,
                "Mode": mode_label,
                "Outcome": f"Error ({entry.stage})" if entry.outcome == "error" else outcomes[entry.outcome],
                "Rows": row_count,
                "ms": round(entry.duration_ms, 1),
            })
        st.dataframe(pd.DataFrame(rows), hide_index=True, column_config={"ms": st.column_config.NumberColumn(format="%.1f")})

        by_id = {entry.id: entry for entry in entries}

        def inspect_label(entry_id: int) -> str:
            entry = by_id[entry_id]
            label = f"#{entry.id} · {entry.event.capitalize()} · {entry.question[:50]}"
            return label + (" · eval" if entry.origin == "eval" else "")

        selected = st.selectbox("Inspect an entry", list(by_id), format_func=inspect_label, key="query_log_inspect")
        entry = by_id[selected]
        st.text(entry.question)
        if entry.id in repair_by_id:
            st.caption(f"Automatic fix of generation #{repair_by_id[entry.id]}")
        if entry.id in fixed_by_id:
            st.caption(f"Fixed automatically in generation #{fixed_by_id[entry.id]}")
        if entry.sql:
            st.code(entry.sql, language="sql")
        if entry.clarification:
            st.text(entry.clarification)
        if entry.error:
            st.text(entry.error)
        if entry.event == "run" and entry.id in feedback:
            rating = "Helpful" if feedback[entry.id] == "up" else "Not right"
            st.caption(f"Feedback: {rating}")
        if entry.event == "run" and entry.generation_id is not None:
            st.caption(f"From generation #{entry.generation_id}")

        st.download_button(
            "Download log (CSV)", data=csv_bytes, file_name="query_log.csv", mime="text/csv", key="query_log_download",
        )
        confirmed = st.checkbox(
            f"I understand this permanently deletes all {count} entries", key="query_log_clear_confirm",
        )
        st.button("Clear log", key="query_log_clear", disabled=not confirmed, on_click=request_query_log_clear)


apply_styles()
settings = LLMSettings.from_environment()
st.session_state.setdefault("log_session_id", uuid.uuid4().hex)
per_session_data = os.getenv("BI_PER_SESSION_DATA", "").strip().lower() == "on"
shared_database_path = os.getenv("BI_DATABASE_PATH", str(ROOT / "data" / "analyst.sqlite3"))
session_directory = None
session_confirmed_path = None
if per_session_data:
    session_directory = Path(shared_database_path).expanduser().parent / "sessions"
    session_database_path = session_directory / f"{st.session_state['log_session_id']}.sqlite3"
    session_confirmed_path = session_directory / f"{st.session_state['log_session_id']}_confirmed.json"
    cleanup_session_files(session_directory)
    database_path = session_database_path
else:
    database_path = shared_database_path
try:
    # Keep this source session-local; it must not be put in st.cache_resource.
    csv_source = CsvSqliteSource(database_path)
except SourceError as exc:
    st.error(str(exc))
    st.stop()
query_log = QueryLog.from_environment(database_path)
confirmed = (
    ConfirmedAnswers(session_confirmed_path)
    if session_confirmed_path is not None
    else ConfirmedAnswers.from_environment(database_path)
)
cases_path = ROOT / "evals" / "cases.json"
postgres_cases_path = ROOT / "evals" / "verified_postgres.json"
try:
    verified_case_files_key = (
        cases_path.stat().st_mtime_ns,
        postgres_cases_path.stat().st_mtime_ns,
    )
    verified_cases = _cached_verified_cases(
        *verified_case_files_key,
    )
    verified_cases_load_failed = False
except Exception:
    verified_cases = []
    verified_case_files_key = None
    verified_cases_load_failed = True
st.session_state.setdefault("question", "")
st.session_state.setdefault("upload_epoch", 0)
st.session_state.setdefault("mode", "Demo mode")
st.session_state.setdefault("data_source", "Uploaded CSV")

postgres_url = os.getenv("BI_POSTGRES_URL", "").strip()
postgres_configured = bool(postgres_url)
postgres_schema = os.getenv("BI_POSTGRES_SCHEMA", "public")
postgres_label_override = os.getenv("BI_POSTGRES_LABEL", "")
postgres_label = postgres_label_override.strip() or f"Postgres ({postgres_schema})"
postgres_timeout = os.getenv("BI_POSTGRES_TIMEOUT", "5")
postgres_config_error = None
postgres_source = None
if postgres_configured:
    try:
        postgres_source = _postgres_source(
            postgres_url, postgres_schema, postgres_label_override, postgres_timeout,
        )
        postgres_label = postgres_source.label
    except SourceError as exc:
        postgres_config_error = str(exc)

is_postgres_source = postgres_configured and st.session_state.get("data_source") == postgres_label
if is_postgres_source:
    if postgres_source is None:
        source = _UnavailablePostgresSource(
            postgres_label, postgres_config_error or "The PostgreSQL source could not be configured.",
            _safe_postgres_timeout(postgres_timeout),
        )
    else:
        source = postgres_source
        if source.snapshot() is None and not source.last_error:
            try:
                source.refresh()
            except SourceError:
                pass
else:
    source = csv_source

dataset = source.dataset if source.key == "csv" else None
snapshot = source.snapshot()
fingerprint = snapshot.fingerprint if snapshot else None

verified_cases_key = (source.key, fingerprint)
case_files_changed = st.session_state.get("verified_cases_files_key") != verified_case_files_key
if verified_cases_load_failed or case_files_changed or st.session_state.get("verified_cases_key") != verified_cases_key:
    try:
        st.session_state["verified_cases"] = [] if verified_cases_load_failed else applicable_cases(
            verified_cases, source, dataset, snapshot, ROOT / "sample_data",
        )
    except Exception:
        st.session_state["verified_cases"] = []
    st.session_state["verified_cases_key"] = verified_cases_key
    st.session_state["verified_cases_files_key"] = verified_case_files_key
applicable = st.session_state.get("verified_cases", [])

active_source_fingerprint = (source.key, fingerprint)
if st.session_state.get("active_source_fingerprint") != active_source_fingerprint:
    clear_analysis()
    st.session_state["active_source_fingerprint"] = active_source_fingerprint

effective_settings = settings
with st.sidebar:
    st.markdown(
        '<div class="brand"><span class="brand-symbol"><i></i><i></i><i></i></span>'
        '<div>AI BI<span>ANALYST</span></div></div>', unsafe_allow_html=True,
    )
    st.markdown('<div class="sidebar-label">YOUR WORKSPACE</div>', unsafe_allow_html=True)
    st.markdown(
        '<a class="nav-item active" href="#workspace" target="_self">◈ &nbsp; Analysis workspace</a>'
        '<a class="nav-item" href="#dataset" target="_self">▤ &nbsp; Dataset</a>'
        '<a class="nav-item" href="#analysis" target="_self">⌘ &nbsp; Ask a question</a>',
        unsafe_allow_html=True,
    )
    if postgres_configured:
        st.markdown('<div class="sidebar-label mode-label">DATA SOURCE</div>', unsafe_allow_html=True)
        st.radio(
            "Data source", ["Uploaded CSV", postgres_label], key="data_source",
            label_visibility="collapsed", on_change=clear_analysis,
        )
    st.markdown('<div class="sidebar-label mode-label">QUERY GENERATION</div>', unsafe_allow_html=True)
    if is_postgres_source:
        st.session_state["mode"] = "Connected AI"
        mode = st.radio(
            "Generation mode", ["Demo mode", "Connected AI"], key="mode",
            label_visibility="collapsed", disabled=True,
        )
        st.caption("Database connections use Connected AI.")
        model, effective_settings = connected_ai_controls(settings)
        st.caption(
            "Only your question and the database schema (table and column names, types, comments and relationships) "
            "go to the AI provider. Data rows stay in your database."
        )
    else:
        mode = st.radio("Generation mode", ["Demo mode", "Connected AI"], key="mode", label_visibility="collapsed", on_change=clear_analysis)
    if not is_postgres_source and mode == "Demo mode":
        st.caption("Rules-based examples. No API calls. Try totals, averages, rankings, and monthly trends.")
        model = settings.model
    elif not is_postgres_source:
        model, effective_settings = connected_ai_controls(settings)
        st.caption("Only your question and column schema go to the AI provider. Data rows stay local.")
    followup_scope = (source.key, fingerprint, mode)
    if mode == "Demo mode" or (
        st.session_state.get("followup_scope") is not None
        and st.session_state.get("followup_scope") != followup_scope
    ):
        st.session_state.pop("followup_chain", None)
        st.session_state.pop("followup_scope", None)
    if is_postgres_source:
        st.markdown('<div class="sidebar-label mode-label">ACTIVE SOURCE</div>', unsafe_allow_html=True)
        if snapshot:
            st.markdown(f'<div class="sidebar-file">▤ &nbsp; {html.escape(source.label)}</div>', unsafe_allow_html=True)
            st.caption(
                f"{len(snapshot.tables)} tables · PostgreSQL {html.escape(snapshot.server_version or '')}"
                f"\n\n{html.escape(source.display_target)}"
            )
        else:
            st.markdown(f'<div class="sidebar-file">▤ &nbsp; {html.escape(source.label)}</div>', unsafe_allow_html=True)
            st.caption("Not connected")
    else:
        st.markdown('<div class="sidebar-label mode-label">ACTIVE DATASET</div>', unsafe_allow_html=True)
    if not is_postgres_source and dataset:
        st.markdown(f'<div class="sidebar-file">▤ &nbsp; {html.escape(dataset.filename)}</div>', unsafe_allow_html=True)
        st.caption(f"{dataset.row_count:,} rows · {len(dataset.columns)} fields\n\nSaved locally in SQLite")
    elif not is_postgres_source:
        st.caption("No dataset yet. Upload a CSV or load the sample to get started.")
    if query_log.enabled:
        st.caption("Questions and generated SQL are logged on this computer. See Query log at the bottom of the page.")
    st.markdown(
        '<div class="sidebar-note"><span>BUILT FOR A CLEARER PICTURE</span>'
        '<p>A question. A query.<br>An answer you can inspect.</p></div>', unsafe_allow_html=True,
    )
settings = effective_settings

st.markdown(
    '<div class="workspace-topline" id="workspace"><span>WORKSPACE <b>/</b> ANALYSIS</span>'
    '<span class="local-badge">LOCAL PROTOTYPE</span></div>'
    '<div class="hero"><h1>Your data.<br><span class="hero-accent">Clear answers.</span></h1>'
    '<p>Turn your spreadsheet into a conversation.<br>Ask in plain English. See the SQL. Trust the numbers.</p></div>',
    unsafe_allow_html=True,
)

if is_postgres_source:
    heading("YOUR DATA", "Database", "Ask questions across the tables in your database.", "dataset")
    with st.container(border=True, key="dataset_panel"):
        st.caption("Switch to Uploaded CSV in the sidebar to upload a file.")
        if source.last_error:
            st.error(source.last_error)
            if st.button("Retry connection", key="postgres_retry"):
                try:
                    source.refresh()
                except SourceError:
                    pass
                st.rerun()
        elif snapshot is not None:
            st.markdown(
                f'<div class="dataset-filename">{html.escape(source.label)} <span>ACTIVE SOURCE</span></div>',
                unsafe_allow_html=True,
            )
            st.caption(
                f"PostgreSQL {html.escape(snapshot.server_version or '')} · schema {html.escape(snapshot.default_schema)}"
                f" · {html.escape(source.display_target)} · read-only"
            )
            metrics = st.columns(3)
            with metrics[0]:
                st.metric("Tables", len(snapshot.tables))
            with metrics[1]:
                st.metric("Columns", sum(len(table.columns) for table in snapshot.tables))
            with metrics[2]:
                st.metric("Relationships", len(snapshot.relationships))
            if st.button("Refresh schema", key="postgres_refresh"):
                try:
                    source.refresh()
                except SourceError:
                    pass
                st.rerun()

            tables_tab, relationships_tab, preview_tab = st.tabs(["Tables & fields", "Relationships", "Data preview"])
            foreign_keys = {}
            for relationship in snapshot.relationships:
                for from_column, to_column in zip(relationship.from_columns, relationship.to_columns):
                    foreign_keys[(relationship.from_table, from_column)] = f"FK → {relationship.to_table}.{to_column}"
            with tables_tab:
                for table in snapshot.tables:
                    row_label = "view" if table.is_view else f"≈{table.approx_rows if table.approx_rows is not None else '?'} rows"
                    with st.expander(f"{table.name} · {row_label}"):
                        st.dataframe(pd.DataFrame([
                            {
                                "Column": column.name,
                                "Type": column.db_type,
                                "Key": "PK" if column.primary_key else foreign_keys.get((table.name, column.name), ""),
                                "Nullable": column.nullable,
                                "Comment": column.comment,
                            }
                            for column in table.columns
                        ]), hide_index=True, width="stretch")
                        if table.comment:
                            st.caption(table.comment)
            with relationships_tab:
                relationship_rows = [
                    {"From": f"{relationship.from_table}.{from_column}",
                     "To": f"{relationship.to_table}.{to_column}"}
                    for relationship in snapshot.relationships
                    for from_column, to_column in zip(relationship.from_columns, relationship.to_columns)
                ]
                st.dataframe(pd.DataFrame(relationship_rows, columns=["From", "To"]), hide_index=True, width="stretch")
            with preview_tab:
                table_name = st.selectbox(
                    "Table", [table.name for table in snapshot.tables], key="postgres_preview_table",
                )
                try:
                    st.dataframe(source.preview(table_name), hide_index=True, width="stretch")
                except QueryError as exc:
                    st.warning(str(exc))
                st.caption("Preview runs in your database. It is never sent to the AI.")
        else:
            st.error("The PostgreSQL schema is not available. Retry the connection.")
else:
    heading("YOUR DATA", "Dataset", "Start with a CSV. Every answer begins with the data you choose.", "dataset")
    with st.container(border=True, key="dataset_panel"):
        upload_column, sample_column = st.columns([1.6, 1], gap="large")
        with upload_column:
            uploaded = st.file_uploader(
                "Upload or replace your CSV", type=["csv"], key=f"csv_upload_{st.session_state.upload_epoch}",
                help="UTF-8 CSV with a header. Up to 10 MB, 100,000 rows, and 100 columns. A failed upload keeps your active data.",
            )
            if uploaded is not None:
                content = uploaded.getvalue()
                upload_fingerprint = hashlib.sha256(uploaded.name.encode() + content).hexdigest()
                if upload_fingerprint != st.session_state.get("upload_fingerprint"):
                    st.session_state["upload_fingerprint"] = upload_fingerprint
                    try:
                        source.import_csv(content, uploaded.name)
                    except (CSVImportError, OSError) as exc:
                        st.session_state["upload_error"] = str(exc) if isinstance(exc, CSVImportError) else "The file could not be saved. Check your data directory permissions."
                    else:
                        st.session_state.pop("upload_error", None)
                        clear_analysis()
                        st.session_state["upload_notice"] = "Dataset saved. You’re ready to ask a question."
                        st.rerun()
            if st.session_state.get("upload_error"):
                st.error(st.session_state["upload_error"])
                if dataset:
                    st.caption(f"Your previous dataset, {dataset.filename}, is still active.")
        with sample_column:
            st.markdown(
                '<div class="sample-callout"><span class="eyebrow">A QUICK TEST DRIVE</span>'
                '<h3>Meet your next insight.</h3><p>Explore six months of sample retail sales, '
                'from category leaders to monthly trends.</p></div>', unsafe_allow_html=True,
            )
            if st.button("Load sample sales", key="load_sample", width="stretch"):
                try:
                    source.import_csv((ROOT / "sample_data" / "retail_sales.csv").read_bytes(), "retail_sales.csv")
                except (CSVImportError, OSError) as exc:
                    st.error(f"The sample could not be loaded: {exc}")
                else:
                    st.session_state.pop("upload_error", None)
                    st.session_state.pop("upload_fingerprint", None)
                    st.session_state["upload_epoch"] += 1
                    clear_analysis()
                    st.session_state["upload_notice"] = "Sample sales loaded. Try a suggested question below."
                    st.rerun()
            st.caption("24 rows · 6 fields · January–June 2026")

        if st.session_state.get("upload_notice"):
            st.success(st.session_state.pop("upload_notice"))
        if dataset:
            st.markdown(f'<div class="dataset-filename">{html.escape(dataset.filename)} <span>ACTIVE DATASET</span></div>', unsafe_allow_html=True)
            stats = st.columns(3)
            with stats[0]:
                st.metric("Rows", f"{dataset.row_count:,}")
            with stats[1]:
                st.metric("Fields", len(dataset.columns))
            with stats[2]:
                st.metric("Numeric fields", sum(c.numeric for c in dataset.columns))
            preview_tab, fields_tab, metrics_tab = st.tabs(["Data preview", "Available fields", "Metrics"])
            with preview_tab:
                try:
                    st.dataframe(source.preview("main.dataset"), hide_index=True, width="stretch")
                except QueryError as exc:
                    st.warning(str(exc))
                st.caption(f"First {min(dataset.row_count, 8)} of {dataset.row_count:,} rows · Saved between app restarts")
            with fields_tab:
                st.dataframe(pd.DataFrame([
                    {"Original header": c.original_name, "SQL field": c.name, "Type": c.kind, "Missing values": c.null_count}
                    for c in dataset.columns
                ]), hide_index=True, width="stretch")
                st.caption('Queries use the table "dataset" and the SQL field names above. Dates are stored as ISO text.')
            with metrics_tab:
                if metric_catalog is None:
                    st.warning(
                        f"The metrics catalog couldn't be loaded: {metric_catalog_error} "
                        "Questions are answered without it."
                    )
                else:
                    resolved_metrics = resolve_all(metric_catalog, (column.name for column in dataset.columns))
                    metric_rows = []
                    for definition, resolution in zip(metric_catalog.metrics, resolved_metrics):
                        if isinstance(resolution, MissingMetric):
                            needed = resolution.missing
                            if definition.id == "inventory_value" and "stock" in needed:
                                needed = definition.variants[0].requires
                            status = "Needs: " + ", ".join(needed)
                            formula = definition.variants[0].formula
                        else:
                            status = "Available"
                            formula = resolution.formula
                        metric_rows.append({
                            "Metric": definition.name,
                            "Status": status,
                            "Formula": formula,
                            "Also called": ", ".join(definition.synonyms),
                        })
                    st.dataframe(pd.DataFrame(metric_rows), hide_index=True, width="stretch")
                    st.caption(
                        f"Fixed definitions from {metric_catalog.path}. "
                        "Connected AI and Demo rules use them whenever a question names one."
                    )
        else:
            st.markdown(
                '<div class="empty-dataset"><span>▤</span><div><strong>A little data goes a long way.</strong>'
                '<p>Your preview and available fields will appear here.</p></div></div>', unsafe_allow_html=True,
            )

heading("ASK & EXPLORE", "Analysis", "A plain-English question, with the query behind every answer.", "analysis")
with st.container(border=True, key="analysis_panel"):
    if applicable:
        suggestions = verified_suggestions(applicable)
        st.markdown('<div class="suggestion-label">VERIFIED QUESTIONS</div>', unsafe_allow_html=True)
    elif dataset:
        suggestions = suggested_questions(dataset)
        st.markdown('<div class="suggestion-label">NEED A STARTING POINT?</div>', unsafe_allow_html=True)
    else:
        suggestions = []
    if suggestions:
        with st.container(key="question_suggestions"):
            suggestion_columns = st.columns(len(suggestions))
            for index, (column, question) in enumerate(zip(suggestion_columns, suggestions)):
                with column:
                    st.button(question, key=f"suggestion_{index}", on_click=set_question, args=(question,), width="stretch")

    followup_chain = list(st.session_state.get("followup_chain", []))
    if mode == "Connected AI" and followup_chain:
        with st.container(horizontal=True, vertical_alignment="center"):
            st.caption("Building on")
            st.button(
                short_question(followup_chain[-1].question), icon=":material/close:", key="followup_clear",
                type="tertiary", help="Start fresh: the next question won't use earlier answers.",
                on_click=start_fresh,
            )
    question = st.text_area(
        "What would you like to know?", key="question", height=100,
        placeholder="Which five product categories generated the most revenue?",
        disabled=snapshot is None, on_change=clear_analysis, max_chars=2000,
    )
    if mode == "Demo mode" and st.session_state.get("query_result") is not None:
        st.caption('Demo mode answers each question on its own. Switch to Connected AI to ask follow-ups like "now only for the West region".')
    generate_column, help_column = st.columns([1, 3])
    with generate_column:
        generate = st.button("Generate SQL", key="generate", type="primary", width="stretch", disabled=snapshot is None or (mode == "Connected AI" and not settings.api_key))
    with help_column:
        st.markdown('<div class="generation-hint">Review first. Run when you’re ready.</div>', unsafe_allow_html=True)

    signature = (source.key, fingerprint, question, mode, model)
    if st.session_state.get("query_signature") and st.session_state.query_signature != signature:
        clear_analysis()

    if generate and snapshot is not None:
        clear_analysis()
        settings_for_plan = None if mode == "Demo mode" else replace(settings, model=model)
        generation_context = list(st.session_state.get("followup_chain", [])) if mode == "Connected AI" else []
        with st.spinner("Preparing your SQL preview…"):
            repair_status = st.empty()
            plan = plan_question(
                question, source, snapshot,
                settings=settings_for_plan,
                dataset=dataset,
                context=generation_context,
                metric_catalog=metric_catalog,
                on_repair=lambda: repair_status.caption(
                    "The first draft didn't pass the check. Asking the AI to fix it…",
                ),
                unexpected_errors=mode == "Connected AI",
            )
            repair_status.empty()
        final = plan.final
        generated = final.generation
        if plan.repaired:
            st.session_state["repair_first_error"] = redact_user_api_key(plan.first.error)
        if generated is not None and generated.sql:
            st.session_state["generation_context"] = generation_context
        if final.error is not None:
            st.session_state["analysis_error"] = redact_user_api_key(final.error)
        elif generated is not None and generated.sql:
            st.session_state["generated_sql"] = redact_user_api_key(generated.sql)
            st.session_state["generated_trend"] = generated.monthly_trend
            st.session_state["generated_explanation"] = tuple(
                redact_user_api_key(step) for step in generated.explanation
            )
            st.session_state["generated_metrics"] = generated.metrics
            st.session_state["generation_metrics_sent"] = plan.metrics_sent
            st.session_state["tables_used"] = final.tables
            st.session_state["query_signature"] = signature
        elif generated is not None:
            st.session_state["clarification"] = redact_user_api_key(generated.clarification)

        first_log_id = None
        final_log_id = None
        for index, attempt in enumerate(plan.attempts):
            attempt_generation = attempt.generation
            if attempt.error is not None:
                entry_id = log_entry(
                    event="generate", outcome="error", stage=attempt.stage,
                    error=redact_user_api_key(attempt.error),
                    sql=redact_user_api_key(attempt_generation.sql) if attempt_generation is not None else None,
                    duration_ms=attempt.duration_ms,
                    repair_of=first_log_id if index == 1 else None,
                )
            elif attempt_generation is not None and attempt_generation.sql:
                entry_id = log_entry(
                    event="generate", outcome="sql", sql=redact_user_api_key(attempt_generation.sql),
                    monthly_trend=attempt_generation.monthly_trend is not None,
                    duration_ms=attempt.duration_ms,
                    repair_of=first_log_id if index == 1 else None,
                )
            else:
                entry_id = log_entry(
                    event="generate", outcome="clarification",
                    clarification=redact_user_api_key(attempt_generation.clarification)
                    if attempt_generation is not None else None,
                    duration_ms=attempt.duration_ms,
                    repair_of=first_log_id if index == 1 else None,
                )
            if index == 0:
                first_log_id = entry_id
            if index == len(plan.attempts) - 1:
                final_log_id = entry_id
        if generated is not None and generated.sql:
            st.session_state["generation_log_id"] = final_log_id

    if st.session_state.get("clarification"):
        st.info(st.session_state.clarification, icon="💬")
        if first_error := st.session_state.get("repair_first_error"):
            st.caption(f"The first draft didn't pass the check ({first_error}), so the AI asked this instead.")
    if st.session_state.get("analysis_error"):
        st.error(st.session_state.analysis_error)
        if first_error := st.session_state.get("repair_first_error"):
            st.caption(f"The AI tried one automatic fix. The first draft failed with: {first_error}")

    sql = st.session_state.get("generated_sql")
    if not sql:
        st.markdown(
            '<div class="sql-placeholder"><span>SQL PREVIEW</span>'
            '<p>Your query will appear here before anything runs.</p></div>', unsafe_allow_html=True,
        )
    plan_placeholder = st.container() if sql else None
    run_column, limit_column = st.columns([1, 3])
    with run_column:
        run = st.button("Run Query", key="run_query", type="primary" if sql else "secondary", disabled=not sql, width="stretch")
    with limit_column:
        st.markdown(
            f'<div class="generation-hint">Read-only access · Up to {RESULT_ROW_LIMIT} rows · '
            f'{source.timeout_seconds:g}-second runtime limit</div>', unsafe_allow_html=True,
        )
    if run and sql and snapshot is not None:
        st.session_state.pop("query_result", None)
        st.session_state.pop("analysis_error", None)
        st.session_state.pop("run_log_id", None)
        st.session_state.pop("answer_feedback", None)
        st.session_state.pop("confirmed_saved", None)
        clear_investigation()
        generation_id = st.session_state.get("generation_log_id")
        started = time.perf_counter()
        try:
            with st.spinner("Running your query locally…"):
                result = source.run(sql, snapshot.fingerprint)
                st.session_state["query_result"] = result
                if trend := st.session_state.get("generated_trend"):
                    context = InvestigationContext.from_result(snapshot, trend, result)
                    if context:
                        st.session_state["investigation_context"] = context
        except QueryError as exc:
            st.session_state["analysis_error"] = str(exc)
            st.error(str(exc))
            log_entry(
                event="run", outcome="error", stage="execution", error=str(exc), sql=sql,
                duration_ms=(time.perf_counter() - started) * 1000, generation_id=generation_id,
            )
        else:
            st.session_state["run_log_id"] = log_entry(
                event="run", outcome="ok", sql=sql, row_count=len(result.frame), truncated=result.truncated,
                duration_ms=result.elapsed_ms, generation_id=generation_id,
            )
            if mode == "Connected AI":
                st.session_state["followup_chain"] = extend_chain(
                    st.session_state.get("generation_context", []), question, sql,
                )
                st.session_state["followup_scope"] = (source.key, fingerprint, mode)
            st.rerun()
    if plan_placeholder is not None:
        with plan_placeholder:
            if st.session_state.get("query_result") is not None:
                st.caption("✓ This plan ran. Its steps and SQL are under How this was answered, in the results below.")
            else:
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.markdown("#### Review the plan")
                    st.badge("Ready for review", color="blue")
                    if st.session_state.get("repair_first_error"):
                        st.badge("Fixed automatically", icon=":material/build:", color="orange")
                if st.session_state.get("repair_first_error"):
                    st.caption("The first draft didn't pass the check, so the AI corrected it once. You're reviewing the corrected SQL.")
                explanation = st.session_state.get("generated_explanation") or ()
                if explanation:
                    st.markdown("\n".join(f"{index}. {step}" for index, step in enumerate(explanation, start=1)))
                else:
                    st.caption("No plain-English steps were provided for this query.")
                display = tables_used_display(st.session_state.get("tables_used") or ())
                if display:
                    st.caption(f"Tables used: {display}")
                st.code(sql, language="sql")
                if mode == "Demo mode":
                    st.caption("Generated with demo rules")
                elif st.session_state.get("generation_metrics_sent"):
                    sent_count = len(st.session_state["generation_metrics_sent"])
                    definitions = "1 metric definition" if sent_count == 1 else f"{sent_count} metric definitions"
                    parts = ["Schema", "question"]
                    generation_context = st.session_state.get("generation_context", [])
                    if generation_context:
                        earlier = "1 earlier question" if len(generation_context) == 1 else f"{len(generation_context)} earlier questions"
                        parts.append(earlier)
                    parts.append(definitions)
                    if st.session_state.get("repair_first_error"):
                        parts.append("one automatic fix")
                    st.caption(f"Generated with {model} · {join_and(parts)}")
                elif st.session_state.get("repair_first_error"):
                    generation_context = st.session_state.get("generation_context", [])
                    if generation_context:
                        earlier = "1 earlier question" if len(generation_context) == 1 else f"{len(generation_context)} earlier questions"
                        st.caption(f"Generated with {model} · Schema, question, {earlier} and one automatic fix")
                    else:
                        st.caption(f"Generated with {model} · Schema, question and one automatic fix")
                else:
                    generation_context = st.session_state.get("generation_context", [])
                    if generation_context:
                        earlier = "1 earlier question" if len(generation_context) == 1 else f"{len(generation_context)} earlier questions"
                        st.caption(f"Generated with {model} · Schema, question and {earlier}")
                    else:
                        st.caption(f"Generated with {model} · Schema and question only")
                review_metric_definitions = (
                    resolve_ids(
                        metric_catalog, (column.name for column in dataset.columns),
                        st.session_state.get("generated_metrics", ()),
                    )
                    if metric_catalog is not None and dataset is not None else []
                )
                if review_metric_definitions:
                    names = [metric.name for metric in review_metric_definitions]
                    st.caption(f"Uses the catalog definition of {join_and(names)}")

result = st.session_state.get("query_result")
if result is not None:
    context = st.session_state.get("investigation_context")
    question_text = st.session_state.get("question", "").strip()
    generation_context = list(st.session_state.get("generation_context", []))
    confirmed_question = chain_question_key(generation_context, question_text)
    identity = answer_identity(source, dataset, snapshot)
    answer_metric_definitions = (
        resolve_ids(
            metric_catalog, (column.name for column in dataset.columns),
            st.session_state.get("generated_metrics", ()),
        )
        if metric_catalog is not None and dataset is not None else []
    )
    check = check_answer(
        question_text, result.frame, applicable, confirmed, identity, source.key,
        confirmed_question=confirmed_question,
    )
    heading("THE ANSWER", "Results", "The answer first, with how it was found underneath.", "results")
    with st.container(border=True, key="results_panel"):
        st.subheader(question_text, anchor=False)
        if generation_context:
            st.caption(trail([*(turn.question for turn in generation_context), question_text]))
        with st.container(horizontal=True, vertical_alignment="center"):
            st.badge("Read-only", icon=":material/lock:", color="green")
            if mode == "Demo mode":
                st.badge("Demo rules", color="gray")
            else:
                st.badge(f"AI · {model}", icon=":material/auto_awesome:", color="blue")
            if source.key == "csv":
                st.badge(f"CSV · {dataset.filename}", color="gray")
                for metric_definition in answer_metric_definitions:
                    st.badge(
                        f"Metric · {metric_definition.name}",
                        icon=":material/function:", color="violet",
                    )
            else:
                st.badge(f"PostgreSQL · {snapshot.default_schema}", color="gray")
            if result.truncated:
                st.badge(f"First {result.row_limit} rows", icon=":material/warning:", color="orange")
            if check.verified:
                st.badge("Verified", icon=":material/verified:", color="green")
            if check.confirmed_matches:
                st.badge("Confirmed by you", icon=":material/thumb_up:", color="blue")

        if check.verified_case is not None and not check.verified:
            reason = check.mismatch_reason or "the returned values differ"
            st.warning(
                f"This question has a hand-checked answer, and this result doesn't match it: {reason}. "
                "Check the steps and SQL under How this was answered."
            )
        if check.confirmed is not None and not check.confirmed_matches:
            saved_date = check.confirmed.get("saved_at", "")[:10]
            st.warning(
                f"This answer differs from the one you confirmed on {saved_date}. "
                "Check the steps and SQL under How this was answered."
            )

        chart = choose_chart(result.frame)
        kpis = build_kpis(result, chart)
        st.markdown(
            f'<div class="takeaway"><span class="eyebrow">KEY TAKEAWAY</span>'
            f'<p>{html.escape(takeaway(result, chart))}</p></div>', unsafe_allow_html=True,
        )
        if result.truncated:
            st.warning(f"Showing the first {result.row_limit} rows. KPI cards, the chart, and takeaway describe only these displayed rows. Add a filter or a LIMIT to narrow your question.")
        if kpis:
            st.markdown('<div class="kpi-heading">AT A GLANCE</div>', unsafe_allow_html=True)
            draw_kpis(kpis)
        if result.frame.empty:
            st.info("No matching rows. Change your question or filters and generate a new query.")
        elif chart:
            chart_tab, table_tab = st.tabs(["Chart", "Table"])
            with chart_tab:
                st.markdown(f"**{readable(chart.metric).capitalize()} by {readable(chart.category)}**")
                draw_chart(result.frame, chart)
                show_drilldown(source, dataset, snapshot, chart, result.frame)
            with table_tab:
                st.dataframe(result.frame, hide_index=True, width="stretch")
        else:
            st.dataframe(result.frame, hide_index=True, width="stretch")
        if context:
            investigation_button()

        slug = re.sub(r"[^a-z0-9]+", "-", question_text.lower()).strip("-")[:60] or "results"
        st.download_button(
            "Download CSV", data=result.frame.to_csv(index=False).encode("utf-8"),
            file_name=f"{slug}.csv", mime="text/csv", key="results_download",
            icon=":material/download:",
        )
        st.caption("Downloads the rows shown above.")

        with st.container(horizontal=True, vertical_alignment="center"):
            st.caption("Was this answer right?")
            if st.button("Helpful", icon=":material/thumb_up:", key="feedback_up"):
                st.session_state["answer_feedback"] = "up"
                run_log_id = st.session_state.get("run_log_id")
                if run_log_id is not None:
                    query_log.record_feedback(run_log_id, "up", st.session_state["log_session_id"])
            if st.button("Not right", icon=":material/thumb_down:", key="feedback_down"):
                st.session_state["answer_feedback"] = "down"
                run_log_id = st.session_state.get("run_log_id")
                if run_log_id is not None:
                    query_log.record_feedback(run_log_id, "down", st.session_state["log_session_id"])

        if st.session_state.get("answer_feedback"):
            if st.session_state.get("run_log_id") is not None:
                st.caption("Thanks, recorded.")
            else:
                st.caption("Thanks. Feedback isn't recorded because the query log is off.")

        if st.session_state.get("answer_feedback") == "up":
            if confirmed.available and len(result.frame) > 500:
                st.caption("Results over 500 rows can't be saved as a confirmed answer.")
            elif confirmed.available and st.button("Save as confirmed answer", key="save_confirmed"):
                saved = confirmed.save(
                    confirmed_question, source.key, identity,
                    st.session_state.get("generated_sql", ""), result.frame,
                )
                if saved is not None:
                    st.session_state["confirmed_saved"] = saved
            if st.session_state.get("confirmed_saved"):
                st.success(
                    'Saved. Next time you ask this about this data, a matching result is marked "Confirmed by you".'
                )
            if not confirmed.available:
                st.caption(confirmed.last_error)

        confirmed_to_remove = st.session_state.get("confirmed_saved") or check.confirmed
        if confirmed_to_remove is not None and st.button("Remove confirmed answer", key="remove_confirmed"):
            confirmed.remove(confirmed_to_remove["id"])
            st.session_state.pop("confirmed_saved", None)
            st.rerun()

        with st.expander("How this was answered", expanded=False):
            if generation_context:
                st.markdown("**Follow-up to**")
                for turn in generation_context:
                    st.caption(turn.question)
                st.caption("The AI also received the earlier questions and their SQL, no data rows.")
            st.markdown("**Steps**")
            explanation = st.session_state.get("generated_explanation") or ()
            if explanation:
                st.markdown("\n".join(f"{index}. {step}" for index, step in enumerate(explanation, start=1)))
            else:
                st.caption("No plain-English steps were provided for this query.")
            if answer_metric_definitions:
                st.markdown("**Metric definitions**")
                for metric_definition in answer_metric_definitions:
                    st.caption(f"{metric_definition.name}: {metric_definition.formula}. {metric_definition.description}")
                st.caption(
                    f"From the metrics catalog ({metric_catalog.path}). The same definition is used every time."
                )
            checked_against = []
            if check.verified_case is not None:
                status = " ✓" if check.verified else ": doesn't match"
                checked_against.append(f"Hand-checked answer {check.verified_case.id}{status}")
            if check.confirmed is not None:
                saved_date = check.confirmed.get("saved_at", "")[:10]
                status = " ✓" if check.confirmed_matches else ": differs"
                checked_against.append(f"Your confirmed answer from {saved_date}{status}")
            if checked_against:
                st.markdown("**Checked against**")
                for item in checked_against:
                    st.caption(item)
            if first_error := st.session_state.get("repair_first_error"):
                st.markdown("**Automatic fix**")
                st.caption(
                    f"The first draft didn't pass the check: {first_error} The AI corrected it once. "
                    "Only the draft SQL and this message were sent back, no data rows."
                )
            display = tables_used_display(st.session_state.get("tables_used") or ())
            if display:
                st.markdown("**Tables used**")
                st.caption(display)
            st.markdown("**Generated by**")
            if mode == "Demo mode":
                generated_by = "Demo rules (no API calls)"
            elif st.session_state.get("generation_metrics_sent"):
                sent_count = len(st.session_state["generation_metrics_sent"])
                definitions = "1 metric definition" if sent_count == 1 else f"{sent_count} metric definitions"
                parts = ["the question", "schema"]
                if generation_context:
                    earlier = "1 earlier question" if len(generation_context) == 1 else f"{len(generation_context)} earlier questions"
                    parts.append(f"{earlier} with their SQL")
                parts.append(definitions)
                if st.session_state.get("repair_first_error"):
                    parts.append("one automatic fix")
                generated_by = f"{model} · only {join_and(parts)} were sent"
            elif st.session_state.get("repair_first_error"):
                if generation_context:
                    earlier = "1 earlier question" if len(generation_context) == 1 else f"{len(generation_context)} earlier questions"
                    generated_by = f"{model} · only the question, schema, {earlier} with their SQL and one automatic fix were sent"
                else:
                    generated_by = f"{model} · only the question, schema and one automatic fix were sent"
            else:
                if generation_context:
                    earlier = "1 earlier question" if len(generation_context) == 1 else f"{len(generation_context)} earlier questions"
                    generated_by = f"{model} · only the question, schema and {earlier} with their SQL were sent"
                else:
                    generated_by = f"{model} · only the question and schema were sent"
            st.caption(generated_by)
            st.code(st.session_state.get("generated_sql", ""), language="sql")
            st.caption(
                f"{len(result.frame):,} {'rows' if len(result.frame) != 1 else 'row'} returned · "
                f"{result.elapsed_ms:,.1f} ms · {source.execution_label}"
            )
    if context and dataset:
        show_investigation(source, dataset, context)

if query_log.enabled:
    show_query_log(query_log)

st.markdown(
    '<div class="workspace-footer"><span>AI BI ANALYST</span>'
    '<span>From spreadsheet to insight, with the SQL in sight.</span></div>', unsafe_allow_html=True,
)
