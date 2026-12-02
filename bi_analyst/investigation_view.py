"""Streamlit controls and charts for a locally calculated investigation."""

from __future__ import annotations

import json
import re
from calendar import month_name
from dataclasses import replace

import altair as alt
import pandas as pd
import streamlit as st

from .investigation import (
    Comparison,
    InvestigationContext,
    PeriodTotal,
    TrendFilter,
    categorical_fields,
    compare,
    evidence,
    period_totals,
    price_volume_effects,
    price_volume_fields,
    product_field,
    single_regions,
)
from .presentation import format_value, readable
from .sources import DataSource
from .storage import Dataset, QueryError


def clear_investigation() -> None:
    for key in list(st.session_state):
        if key.startswith("investigation_"):
            del st.session_state[key]


def _open_investigation() -> None:
    st.session_state["investigation_open"] = True


def investigation_button() -> None:
    if not st.session_state.get("investigation_open"):
        st.button("Investigate this change", key="investigation_open_button", on_click=_open_investigation)


def _month_label(month: str) -> str:
    year, number = month.split("-")
    return f"{month_name[int(number)]} {year}"


def _field_label(field: str) -> str:
    return readable(field).capitalize()


def _signed(value) -> str:
    return ("+" if value > 0 else "") + format_value(value)


def _filter_label(item: TrendFilter) -> str:
    field = _field_label(item.column)
    if item.operator == "year":
        return f"{field} year = {item.value}"
    value = "Unassigned" if item.value is None else str(item.value)
    return f"{field} {item.operator} {value}"


def _clear_product() -> None:
    for key in ("investigation_product", "investigation_price", "investigation_proposal"):
        st.session_state.pop(key, None)


def _clear_group() -> None:
    _clear_product()
    applied = st.session_state.get("investigation_region")
    if applied and applied[0] is not None:
        del st.session_state["investigation_region"]


def _clear_drill() -> None:
    st.session_state.pop("investigation_group", None)
    _clear_group()


def _back_to_group() -> None:
    _clear_product()
    st.session_state["investigation_product"] = None


def _monthly_controls(context: InvestigationContext, fields: tuple[str, ...]) -> tuple[InvestigationContext, str | None]:
    earlier_col, later_col, breakdown_col = st.columns(3)
    with earlier_col:
        earlier = st.selectbox(
            "Earlier month", context.months[:-1], index=context.months.index(context.periods[0]),
            format_func=_month_label, key="investigation_earlier", on_change=_clear_drill,
        )
    later_options = context.months[context.months.index(earlier) + 1:]
    if st.session_state.get("investigation_later") not in later_options:
        st.session_state.pop("investigation_later", None)
    default_later = context.periods[1] if context.periods[1] in later_options else later_options[-1]
    with later_col:
        later = st.selectbox(
            "Later month", later_options, index=later_options.index(default_later),
            format_func=_month_label, key="investigation_later", on_change=_clear_drill,
        )
    breakdown = None
    if fields:
        default = next((field for field in ("category", "product_category") if field in fields), fields[0])
        with breakdown_col:
            breakdown = st.selectbox(
                "Break down by", fields, index=fields.index(default), format_func=_field_label,
                key="investigation_breakdown", on_change=_clear_drill,
            )
    context = replace(context, periods=(earlier, later))
    st.session_state["investigation_context"] = context
    return context, breakdown


def _report_unavailable(total: PeriodTotal, month: str, metric: str) -> None:
    if not total.rows:
        st.info(f"{month} · No observations for this month.")
    elif total.missing:
        noun = "row" if total.missing == 1 else "rows"
        st.warning(f"{month} · {total.missing:,} {noun} with missing {readable(metric)}.")


def _period_value(total: PeriodTotal) -> str:
    if total.missing:
        return "Incomplete"
    return format_value(total.amount) if total.rows else "—"


def _waterfall(comparison: Comparison, months: tuple[str, str], metric: str) -> None:
    running = comparison.earlier.amount
    steps = [(months[0], 0, running, "Month total", format_value(running))]
    for movement in comparison.movements:
        next_total = running + movement.change
        direction = "Gain" if movement.change > 0 else "Loss" if movement.change < 0 else "No change"
        steps.append((movement.label, running, next_total, direction, _signed(movement.change)))
        running = next_total
    steps.append((months[1], 0, comparison.later.amount, "Month total", format_value(comparison.later.amount)))
    plot = pd.DataFrame(steps, columns=["label", "start", "end", "kind", "amount"])
    plot["step"] = range(len(plot))
    plot["next_step"] = plot["step"] + 1
    x = alt.X(
        "step:Q", title=None, scale=alt.Scale(domain=[-0.6, len(plot) - 0.4], nice=False),
        axis=alt.Axis(
            values=list(range(len(plot))), labelExpr=f"{json.dumps(plot['label'].tolist())}[datum.value]",
            labelAngle=-25, labelLimit=150, grid=False,
        ),
    )
    y = alt.Y("end:Q", title=_field_label(metric), axis=alt.Axis(format="~s", gridColor="#E9EEF0"))
    connectors = alt.Chart(plot.iloc[:-1]).mark_rule(color="#8799A0", strokeDash=[4, 3]).encode(
        x=x, x2="next_step:Q", y=y,
    )
    bars = alt.Chart(plot).mark_bar(size=28).encode(
        x=x, y=y, y2="start:Q",
        color=alt.Color(
            "kind:N", legend=None,
            scale=alt.Scale(domain=["Month total", "Gain", "Loss", "No change"],
                            range=["#25454E", "#147D70", "#A54838", "#8799A0"]),
        ),
        tooltip=[alt.Tooltip("label:N", title="Step"), alt.Tooltip("amount:N", title="Amount")],
    )
    st.altair_chart((connectors + bars).properties(height=260).configure_view(strokeWidth=0), width="stretch", theme=None)


def _movement_table(comparison: Comparison, months: tuple[str, str], label: str, *, shares: bool) -> None:
    rows = []
    for movement in comparison.movements:
        row = {
            label: movement.label,
            months[0]: format_value(movement.earlier),
            months[1]: format_value(movement.later),
            "Change": _signed(movement.change),
        }
        if shares and comparison.change:
            row["Share of change"] = f"{movement.change / comparison.change:.1%}"
        rows.append(row)
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    other = next((movement for movement in comparison.movements if movement.other_count), None)
    if other:
        st.caption(f"Other combines {other.other_count:,} groups after the five largest movements.")


def _takeaway(comparison: Comparison, metric: str) -> None:
    if comparison.change == 0:
        if any(movement.change for movement in comparison.movements):
            st.text(f"Group gains and losses offset, leaving {readable(metric)} unchanged.")
        else:
            st.text(f"{_field_label(metric)} was unchanged.")
    elif comparison.change:
        leader = next((item for item in comparison.movements if item.change * comparison.change > 0), None)
        if leader:
            direction = "increase" if comparison.change > 0 else "decrease"
            st.text(f"{leader.label} contributed {_signed(leader.change)} ({leader.change / comparison.change:.1%} of the {direction}).")


def _show_evidence(
    source: DataSource, dataset: Dataset, context: InvestigationContext, filters: tuple[TrendFilter, ...],
    *, missing: tuple[str, ...] = (), calculation: str | None = None,
) -> None:
    label = "Show affected rows" if missing else "Show the evidence"
    with st.expander(label):
        preview, count = evidence(source, dataset, context, filters, missing=missing)
        if preview.truncated:
            st.caption(f"Showing the first {preview.row_limit:,} of {count:,} matching rows.")
        else:
            st.caption(f"{count:,} matching {'row' if count == 1 else 'rows'}.")
        st.dataframe(preview.frame, hide_index=True, width="stretch")
        if calculation:
            st.markdown(calculation)


def _price_chart(volume: float, price: float) -> None:
    plot = pd.DataFrame({"driver": ["Volume", "Price"], "effect": [volume, price], "label": [_signed(volume), _signed(price)]})
    chart = alt.Chart(plot).mark_bar(size=24, color="#147D70").encode(
        x=alt.X("effect:Q", title="Effect on revenue", axis=alt.Axis(format="~s", gridColor="#E9EEF0")),
        y=alt.Y("driver:N", title=None, sort=["Volume", "Price"]),
        tooltip=[alt.Tooltip("driver:N", title="Driver"), alt.Tooltip("label:N", title="Revenue effect")],
    ).properties(height=96).configure_view(strokeWidth=0)
    st.altair_chart(chart, width="stretch", theme=None)


def _show_product(
    source: DataSource, dataset: Dataset, context: InvestigationContext, months: tuple[str, str],
    filters: tuple[TrendFilter, ...], *, observed_parent: bool,
) -> None:
    fields = price_volume_fields(dataset, context.trend.metric)
    if fields is None:
        st.info("The price and volume comparison needs one revenue field and one units field.")
        _show_evidence(source, dataset, context, filters)
        return
    totals = period_totals(source, dataset, context, fields, filters)
    revenue, units = (totals[field] for field in fields)
    missing = tuple(field for field in fields if any(total.missing for total in totals[field]))
    for field in missing:
        for total, month in zip(totals[field], months):
            if total.missing:
                _report_unavailable(total, month, field)
    if fields[0] != context.trend.metric and not any(total.missing for total in revenue):
        if observed_parent or all(total.rows for total in revenue):
            change = (revenue[1].amount or 0) - (revenue[0].amount or 0)
            st.text(f"Revenue contribution · {_signed(change)}")

    effects = price_volume_effects(revenue, units)
    show_calculation = effects is not None and st.session_state.get("investigation_price", False)
    calculation = None
    if effects is None:
        st.info("Price and volume need valid revenue and positive total units in both months.")
    elif not show_calculation:
        st.button(
            "Was it price or volume?", key="investigation_price_button",
            on_click=lambda: st.session_state.update(investigation_price=True),
        )
    else:
        volume, price = float(effects.volume_effect), float(effects.price_effect)
        more = "Volume" if abs(volume) > abs(price) else "Price"
        lead = "Their effects were equal in size." if abs(volume) == abs(price) else f"{more} had the larger effect."
        earlier_units, later_units = (total.amount for total in units)
        earlier_revenue, later_revenue = (total.amount for total in revenue)
        st.text(
            f"{lead} The change of {_signed(later_units - earlier_units)} units contributed "
            f"{_signed(volume)} to revenue. The price change contributed {_signed(price)}."
        )
        calculation = (
            "Average selling price = revenue ÷ units.\n\n"
            "Volume effect = (later units − earlier units) × earlier price. "
            f"({later_units:,} − {earlier_units:,}) × ({earlier_revenue:,} ÷ {earlier_units:,}) "
            f"≈ {_signed(volume)}.\n\n"
            "Price effect = later units × (later price − earlier price). "
            f"{later_units:,} × (({later_revenue:,} ÷ {later_units:,}) − ({earlier_revenue:,} ÷ {earlier_units:,})) "
            f"≈ {_signed(price)}. This assigns the price–volume interaction to price."
        )
        _price_chart(volume, price)
    if effects is None or show_calculation:
        details = {
            "Month": months,
            _field_label(fields[1]): [_period_value(total) for total in units],
            _field_label(fields[0]): [_period_value(total) for total in revenue],
        }
        if show_calculation:
            details["Average selling price"] = [
                format_value(float(effects.earlier_price)), format_value(float(effects.later_price)),
            ]
        st.table(pd.DataFrame(details))
    if show_calculation:
        regions = single_regions(source, dataset, context, filters)
        if regions and regions[0] != regions[1]:
            st.text(
                f"The records show {regions[0]} in {months[0]} and {regions[1]} in {months[1]}. "
                "The price and volume comparison pools these regions. Explaining the regional shift requires additional evidence."
            )
    _show_evidence(source, dataset, context, filters, calculation=calculation)
    if missing:
        _show_evidence(source, dataset, context, filters, missing=missing)


def _ask(source: DataSource, dataset: Dataset, context: InvestigationContext, question: str) -> None:
    normalized = question.strip().rstrip("?.!")
    st.session_state["investigation_question"] = question
    st.session_state.pop("investigation_reply", None)
    st.session_state.pop("investigation_proposal", None)
    if re.search(r"\bprice\b", normalized, re.I) and re.search(r"\b(volume|units)\b", normalized, re.I):
        _open_investigation()
        st.session_state["investigation_price"] = True
        return
    if re.search(r"\b(investigate|explain|what drove|what caused|what changed|why did|dig into)\b", normalized, re.I):
        _open_investigation()
        return
    request = re.fullmatch(
        r"(?:what about|how about|show(?: me)?|filter(?: to)?)\s+"
        r"(?:(?:just|only|in)\s+)*(?:the\s+)?(?:region\s*[=:]?\s+)?(.+)",
        normalized, re.I,
    )
    if request and "region" in categorical_fields(dataset):
        value = request[1].strip().strip("'\"")
        if value and "\x00" not in value:
            result = source.run(
                'SELECT DISTINCT "region" FROM dataset WHERE "region" = ? COLLATE NOCASE ORDER BY 1',
                context.dataset_id, parameters=(value,), row_limit=2,
            )
            matches = result.frame["region"].tolist()
            if len(matches) == 1 or value in matches:
                _open_investigation()
                st.session_state["investigation_proposal"] = TrendFilter(
                    "region", "=", matches[0] if len(matches) == 1 else value,
                )
                return
    st.session_state["investigation_reply"] = (
        "Ask me to investigate this change, compare price and volume for a selected product, "
        "or filter to a region from the dataset."
    )


def _apply_filter(group: TrendFilter | None, proposed: TrendFilter) -> None:
    st.session_state["investigation_region"] = (group, proposed)
    st.session_state.pop("investigation_proposal", None)
    st.session_state.pop("investigation_price", None)


def _remove_filter() -> None:
    group, _ = st.session_state.pop("investigation_region")
    st.session_state.pop("investigation_proposal", None)
    st.session_state.pop("investigation_price", None)
    if group is None:
        _clear_drill()


def _review_filter(group: TrendFilter | None, scope: str, months: tuple[str, str]) -> None:
    proposed = st.session_state.get("investigation_proposal")
    if proposed:
        st.text(f"Proposed scope · {scope} · {proposed.value} · {' vs '.join(months)}")
        st.button("Apply filter", key="investigation_apply_filter", on_click=_apply_filter, args=(group, proposed))


def _show_drill(
    source: DataSource, dataset: Dataset, context: InvestigationContext, months: tuple[str, str],
    root_name: str, group: TrendFilter, movement_label: str, root_filters: tuple[TrendFilter, ...],
) -> None:
    product = product_field(dataset)
    scope = (group, *root_filters)
    applied = st.session_state.get("investigation_region")
    scoped_region = applied is not None and applied[0] == group
    if scoped_region:
        scope = (*scope, applied[1])
    products = product if product != group.column else None
    detail = compare(source, dataset, context, products, scope, observed_parent=not scoped_region)
    st.subheader(movement_label)
    st.text("Filters · " + " · ".join(_filter_label(item) for item in (*context.trend.filters, *scope)))
    for total, month in zip((detail.earlier, detail.later), months):
        _report_unavailable(total, month, context.trend.metric)
    delta = f" · {_signed(detail.change)}" if detail.change is not None else ""
    st.text(
        f"{_field_label(context.trend.metric)} · {months[0]} {_period_value(detail.earlier)} · "
        f"{months[1]} {_period_value(detail.later)}{delta}"
    )

    selected_product = None
    product_filter = group if group.column == product else None
    if products and detail.movements:
        st.markdown("**Product contributions**")
        _movement_table(detail, months, _field_label(products), shares=False)
        choices = {movement.label: movement for movement in detail.movements if not movement.other_count}
        selection = st.session_state.get("investigation_product")
        if selection is not None and selection not in choices:
            st.session_state.pop("investigation_product", None)
        if len(choices) == 1 and "investigation_product" not in st.session_state:
            st.session_state["investigation_product"] = next(iter(choices))
        selected_product = st.selectbox(
            "Product", list(choices), index=None, key="investigation_product",
            on_change=lambda: st.session_state.pop("investigation_price", None),
        )
        if selected_product:
            product_filter = TrendFilter(products, "=", choices[selected_product].value)
            scope = (*scope, product_filter)

    breadcrumbs = [root_name, movement_label]
    if selected_product:
        breadcrumbs.append(selected_product)
    st.text(" › ".join(breadcrumbs))
    if selected_product:
        st.button(f"Back to {movement_label}", key="investigation_back", on_click=_back_to_group)
    else:
        st.button(f"Back to {root_name}", key="investigation_back", on_click=_clear_drill)
    _review_filter(group, movement_label, months)

    if product_filter and product_filter.value is not None:
        _show_product(
            source, dataset, context, months, scope, observed_parent=not scoped_region or detail.change is not None,
        )
    else:
        if st.session_state.pop("investigation_price", False):
            st.info("Select a product to compare price and volume.")
        _show_evidence(source, dataset, context, scope)


def _show_panel(source: DataSource, dataset: Dataset, context: InvestigationContext) -> None:
    st.subheader("Change investigation")
    context, breakdown = _monthly_controls(context, categorical_fields(dataset))
    months = tuple(map(_month_label, context.periods))
    metric = context.trend.metric
    root_name = f"All {readable(metric)}"
    applied = st.session_state.get("investigation_region")
    root_filters = (applied[1],) if applied and applied[0] is None else ()
    active_filters = (*context.trend.filters, *root_filters)
    if active_filters:
        st.text("Filters · " + " · ".join(_filter_label(item) for item in active_filters))
    else:
        st.caption(root_name)
    if applied:
        st.button(
            f"Remove {applied[1].value} filter", key="investigation_remove_filter",
            on_click=_remove_filter,
        )
    comparison = compare(source, dataset, context, breakdown, root_filters)
    earlier_col, later_col, change_col = st.columns(3)
    for column, month, total in zip((earlier_col, later_col), months, (comparison.earlier, comparison.later)):
        with column:
            st.metric(f"{_field_label(metric)} · {month}", _period_value(total))
            _report_unavailable(total, month, metric)
    if comparison.change is not None:
        growth = f"{comparison.growth:+.1%}" if comparison.growth is not None else None
        change_col.metric(f"{_field_label(metric)} change", _signed(comparison.change), delta=growth)
        if comparison.movements:
            _waterfall(comparison, months, metric)
        _takeaway(comparison, metric)
    if comparison.earlier.missing or comparison.later.missing:
        _show_evidence(source, dataset, context, root_filters, missing=(metric,))
    if comparison.movements:
        choices = {movement.label: movement for movement in comparison.movements if not movement.other_count}
        group = st.radio(
            f"Explore {readable(breakdown)}", list(choices), index=None, key="investigation_group",
            on_change=_clear_group, horizontal=True,
        )
        _movement_table(comparison, months, _field_label(breakdown), shares=True)
        if group:
            group_filter = TrendFilter(breakdown, "=", choices[group].value)
            _show_drill(source, dataset, context, months, root_name, group_filter, group, root_filters)
            return
    if st.session_state.pop("investigation_price", False):
        st.info("Select a product to compare price and volume.")
    _review_filter(None, root_name, months)


def show_investigation(source: DataSource, dataset: Dataset, context: InvestigationContext) -> None:
    question = st.chat_input("Ask about this change", key="investigation_chat", max_chars=400)
    try:
        if question:
            _ask(source, dataset, context, question)
        if last_question := st.session_state.get("investigation_question"):
            with st.chat_message("user"):
                st.text(last_question)
        if reply := st.session_state.get("investigation_reply"):
            with st.chat_message("assistant"):
                st.write(reply)
        if st.session_state.get("investigation_open"):
            _show_panel(source, dataset, context)
    except QueryError as exc:
        st.warning(str(exc))
