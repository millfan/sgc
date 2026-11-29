"""Streamlit dashboard prototype: run the pipeline, review its plan, read the agents' reasoning.

Start it with ``uv run stockassistant dashboard`` (or ``streamlit run`` on this file). It calls
``stockassistant.service`` for every action and read, and ``dashboard.views`` to shape tables,
so the same functions can later sit behind a FastAPI app with a separate web front end.
Paper trading only: the Approve button only records that you placed the trades yourself.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from stockassistant import service
from stockassistant.config import Settings
from stockassistant.dashboard import views
from stockassistant.memory.journal import Journal
from stockassistant.schemas import AnalystReport
from stockassistant.stages.data_universe import DataQualityError

PCT = st.column_config.NumberColumn(format="percent")
USD = st.column_config.NumberColumn(format="dollar")
VIEW_ICON = {"bullish": "🟢", "neutral": "⚪", "bearish": "🔴"}


def _cli_config() -> str | None:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--config")
    args, _ = p.parse_known_args(sys.argv[1:])
    return args.config


def sidebar() -> tuple[Settings, Journal]:
    st.sidebar.title("Stock assistant")
    st.sidebar.caption("Paper trading only. Nothing is sent to a broker.")
    provider = st.sidebar.selectbox(
        "Market data", ["synthetic", "yfinance"], help="synthetic needs no network; yfinance is real Yahoo data"
    )
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    llm = st.sidebar.selectbox(
        "Agents",
        ["offline", "anthropic"],
        format_func=lambda v: "Offline rules (free)" if v == "offline" else "Claude (costs API money)",
        help="Claude needs ANTHROPIC_API_KEY in the environment that started the dashboard",
    )
    if llm == "anthropic" and not has_key:
        st.sidebar.error("ANTHROPIC_API_KEY is not set, so Claude runs will fail. Using offline rules instead.")
        llm = "offline"
    s = service.load(_cli_config(), provider, llm)
    journal = service.open_journal(s)
    where = "Postgres (DATABASE_URL)" if s.database_url else str(Path(s.run.journal_dir).resolve())
    st.sidebar.caption(f"Journal: {where}")
    return s, journal


def run_controls(s: Settings, journal: Journal) -> None:
    st.sidebar.subheader("Run the pipeline")
    default = date(2024, 6, 28) if s.data.provider == "synthetic" else date.today()
    as_of = st.sidebar.date_input("As of", default, key="run_date")
    if s.llm.provider == "anthropic":
        st.sidebar.warning("A Claude run makes about 80 model calls (see docs/ARCHITECTURE.md for cost).")
    if st.sidebar.button("Run stages 1 to 9", type="primary", width="stretch"):
        with st.spinner(f"Running the pipeline for {as_of}..."):
            try:
                result = service.run_pipeline(as_of, s, journal)
            except DataQualityError as exc:
                st.sidebar.error(f"Stopped by the data-quality guardrail: {exc}")
                return
        st.session_state["selected_run"] = result.run_id
        st.sidebar.success(f"Run {result.run_id}: {result.status}. {result.message}")


def pick_run(journal: Journal) -> service.RunDetails | None:
    runs = service.list_runs(journal)
    if not runs:
        return None
    ids = [r.run_id for r in runs]
    labels = {r.run_id: f"{r.as_of} · {r.status}{' · executed' if r.approved else ''} · {r.run_id[-8:]}" for r in runs}
    chosen = st.session_state.get("selected_run")
    index = ids.index(chosen) if chosen in ids else 0
    run_id = st.sidebar.selectbox("Run", ids, index=index, format_func=labels.__getitem__)
    st.session_state["selected_run"] = run_id
    return service.load_run(journal, run_id)


# ---------------------------------------------------------------- tabs


def portfolio_tab(run: service.RunDetails, s: Settings, journal: Journal) -> None:
    if run.plan is None:
        st.error(run.result.message if run.result else "This run ended without a plan.")
        for rej in run.rejections:
            st.dataframe([b.model_dump(exclude={"schema_version"}) for b in rej.breaches], hide_index=True)
        return
    plan = run.plan
    sectors = (run.snapshot or {}).get("sectors", {})
    cols = st.columns(4)
    cols[0].metric("Portfolio value", f"${plan.portfolio_value:,.0f}")
    cols[1].metric("Orders", len(plan.orders))
    cols[2].metric("Turnover", f"{plan.turnover:.1%}")
    cols[3].metric("Estimated cost", f"${plan.est_total_cost:,.2f}")

    weights = views.weights_table(plan, sectors, run.proposal)
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Target weights")
        st.bar_chart(
            weights,
            x="ticker",
            y="target_weight",
            horizontal=True,
            sort="-target_weight",
            x_label="",
            y_label="target weight",
        )
    with right:
        st.subheader("By sector")
        st.dataframe(views.sector_table(weights), hide_index=True, column_config={"weight": PCT})
        if run.approved:
            cash = run.approved.cash_weight
            st.caption(
                f"Cash {cash:.1%}. Risk metrics: " + ", ".join(f"{k} {v:.3f}" for k, v in run.approved.metrics.items())
            )
    st.dataframe(
        weights,
        hide_index=True,
        column_config={"proposed_weight": PCT, "target_weight": PCT},
        width="stretch",
    )

    st.subheader("Trade plan")
    st.dataframe(
        views.orders_table(plan),
        hide_index=True,
        width="stretch",
        column_config={"est_price": USD, "notional": USD, "est_cost": USD, "current_weight": PCT, "target_weight": PCT},
    )
    if plan.skipped:
        with st.expander(f"{len(plan.skipped)} trades skipped"):
            st.dataframe(
                views.skipped_table(plan), hide_index=True, column_config={"current_weight": PCT, "target_weight": PCT}
            )
    if run.approved:
        with st.expander("Risk limit checks"):
            st.dataframe(views.checks_table(run.approved), hide_index=True, width="stretch")
    st.caption(plan.note)

    if run.executed:
        st.success("You recorded this plan as executed.")
    elif st.button("I placed these trades: record them", help="Same as `stockassistant approve <run-id>`"):
        try:
            holdings = service.approve_run(journal, s, run.run_id)
        except service.ApprovalError as exc:
            st.error(str(exc))
        else:
            st.success(f"Recorded. Cash ${holdings.cash:,.2f}, {len(holdings.shares)} positions.")
            st.rerun()


def signals_tab(run: service.RunDetails) -> None:
    if run.regime:
        r = run.regime
        st.subheader("Market regime")
        cols = st.columns(4)
        cols[0].metric("Trend", r.trend)
        cols[1].metric("Volatility", r.volatility)
        cols[2].metric("Risk mode", r.risk_mode.replace("_", " "))
        cols[3].metric("Confidence", f"{r.confidence:.0%}", help=f"{r.days_in_regime} days in this regime")
        with st.expander("Evidence"):
            st.dataframe([{"signal": k, "value": v} for k, v in r.evidence.items()], hide_index=True, width="stretch")
    if run.alpha:
        a = run.alpha
        st.subheader("Alpha screen")
        ic = f"{a.oos_ic:.3f}" if a.oos_ic is not None else "n/a"
        st.caption(
            f"Model {a.model_version}, {a.forecast_horizon_days}-day horizon, out-of-sample IC {ic}. "
            f"{len(run.short_list.tickers) if run.short_list else 0} stocks short-listed for the analysts."
        )
        table = views.alpha_table(a, run.short_list)
        only_short = st.toggle("Short list only", value=True)
        if only_short:
            table = table[table["short_listed"]]
        st.dataframe(table, hide_index=True, width="stretch")
    if run.universe:
        u = run.universe
        with st.expander(f"Universe: {len(u.tickers)} tradable, {len(u.dropped)} dropped"):
            st.dataframe(
                [{"ticker": t, "reason": why} for t, why in sorted(u.dropped.items())],
                hide_index=True,
                width="stretch",
            )


def _report_card(r: AnalystReport) -> None:
    title = f"{VIEW_ICON[r.view]} {r.report_id} · {r.view} · {r.confidence:.0%}"
    with st.expander(title):
        st.write(r.summary)
        if r.key_metrics:
            st.dataframe(
                [{"metric": m.name, "value": str(m.value), "source": m.source} for m in r.key_metrics],
                hide_index=True,
                width="stretch",
            )
        for risk in r.risks:
            st.markdown(f"- **{risk.type}** ({risk.severity}): {risk.description}")
        st.caption(
            f"Sources: {', '.join(r.sources) or 'none'} · {'validated' if r.validated else 'not validated'}"
            + (f" · {'; '.join(r.validation_notes)}" if r.validation_notes else "")
            + f" · {r.agent_version}"
        )


def agents_tab(run: service.RunDetails) -> None:
    st.caption("Every number the agents saw was computed by code; citations were checked in code.")
    if run.reports:
        st.subheader("Analyst team")
        macro = run.reports.macro()
        if macro:
            _report_card(macro)
        matrix = views.view_matrix(run.reports)
        if not matrix.empty:
            st.dataframe(matrix.map(lambda v: f"{VIEW_ICON.get(v, '')} {v}"), width="stretch")
        tickers = sorted({r.ticker for r in run.reports.reports if r.lens != "macro"})
        pick = st.selectbox("Read the reports for", tickers) if tickers else None
        for r in run.reports.for_ticker(pick) if pick else []:
            _report_card(r)

    if run.proposal:
        st.subheader("Portfolio manager proposal")
        st.caption(f"Method: {run.proposal.method}. Cash {run.proposal.cash_weight:.1%}.")
        st.dataframe(
            views.proposal_table(run.proposal),
            hide_index=True,
            width="stretch",
            column_config={"baseline_weight": PCT, "weight": PCT},
        )

    if run.debate:
        d = run.debate
        st.subheader("Debate")
        bull, bear = st.columns(2)
        for col, side, name in ((bull, d.bull, "Bull"), (bear, d.bear, "Bear")):
            with col:
                st.markdown(
                    f"**{name}**: {len(side.arguments)} arguments, {side.rejected_arguments} dropped for bad citations"
                )
                st.dataframe(views.arguments_table(side), hide_index=True, width="stretch")
        st.markdown(f"**Devil's advocate on the bull:** {d.bull_weakness}")
        st.markdown(f"**Devil's advocate on the bear:** {d.bear_weakness}")
        st.markdown(f"**Judge:** {d.portfolio_comment}")
        st.dataframe(views.verdicts_table(d), hide_index=True, width="stretch")

    for adj in run.adjustments:
        label = "Weight adjustment" + (" (after risk rejection)" if adj.attempt else "")
        with st.expander(f"{label}: {len(adj.changes)} changes"):
            st.dataframe([c.model_dump(exclude={"schema_version"}) for c in adj.changes], hide_index=True)

    if run.approved or run.rejections:
        st.subheader("Risk officer")
        for rej in run.rejections:
            st.warning(f"Attempt {rej.attempt}: {rej.message}")
        flags = run.approved.review_flags if run.approved else run.rejections[-1].review_flags
        if flags:
            st.dataframe([f.model_dump(exclude={"schema_version"}) for f in flags], hide_index=True, width="stretch")
        else:
            st.caption("The review cut nothing.")

    with st.expander("LLM calls and tokens"):
        st.dataframe(views.usage_table(run.llm_usage), hide_index=True, width="stretch")
    with st.expander("Raw journal entries"):
        st.caption(" → ".join(run.stages))
        st.json(run.model_dump(mode="json", exclude={"snapshot"}), expanded=False)


def _time_chart(series: pd.Series, name: str, fmt: str, area: bool) -> alt.Chart:
    """Month-end series with a y axis fitted to the data (not forced to zero) and a hover tooltip."""
    df = series.rename(name).rename_axis("date").reset_index()
    base = alt.Chart(df)
    mark = base.mark_area(opacity=0.4, line=True) if area else base.mark_line(strokeWidth=2, point=True)
    return mark.encode(
        x=alt.X("date:T", title=None, axis=alt.Axis(format="%b %Y", tickCount="month")),
        y=alt.Y(f"{name}:Q", title=None, scale=alt.Scale(zero=area), axis=alt.Axis(format=fmt)),
        tooltip=[alt.Tooltip("date:T", format="%Y-%m-%d"), alt.Tooltip(f"{name}:Q", format=fmt)],
    ).properties(height=260)


def backtest_tab(s: Settings) -> None:
    st.caption("Walk-forward replay. Quant mode makes no LLM calls; full mode runs every agent at each rebalance.")
    with st.form("backtest"):
        c1, c2, c3 = st.columns(3)
        start = c1.date_input("Start", date(2023, 1, 1))
        end = c2.date_input("End", date(2023, 6, 30))
        mode = c3.radio("Mode", ["quant", "full"], horizontal=True)
        submitted = st.form_submit_button("Run backtest", type="primary")
    if submitted:
        if mode == "full" and s.llm.provider == "anthropic":
            st.warning("Full mode with Claude costs real money per rebalance date.")
        with st.spinner("Backtesting..."):
            try:
                st.session_state["backtest_result"] = service.backtest(
                    start, end, s, "full" if mode == "full" else "quant"
                )
            except ValueError as exc:
                st.error(str(exc))
    if "backtest_result" not in st.session_state:
        return
    report, agent_eval = st.session_state["backtest_result"]
    cols = st.columns(5)
    cols[0].metric("CAGR", f"{report.cagr:.1%}", f"{report.cagr - report.benchmark_cagr:+.1%} vs benchmark")
    cols[1].metric("Sharpe", f"{report.sharpe:.2f}", f"{report.sharpe - report.benchmark_sharpe:+.2f} vs benchmark")
    cols[2].metric("Volatility", f"{report.volatility:.1%}")
    cols[3].metric("Max drawdown", f"{report.max_drawdown:.1%}")
    cols[4].metric("Avg turnover", f"{report.avg_turnover:.1%}", help=f"Total costs ${report.total_costs:,.0f}")
    equity = views.equity_series(report)
    st.subheader("Portfolio value (month end)")
    st.altair_chart(_time_chart(equity, "value", "$,.0f", area=False), width="stretch")
    st.subheader("Drawdown")
    st.altair_chart(_time_chart(views.drawdown_series(equity), "drawdown", ".1%", area=True), width="stretch")
    st.dataframe(
        [{"regime": k, "avg return per period": v} for k, v in report.per_regime_return.items()],
        hide_index=True,
        column_config={"avg return per period": PCT},
    )
    if agent_eval:
        st.subheader("Agent hit rates")
        st.caption(agent_eval.note)
        st.dataframe(
            [
                {"lens": k, "hit_rate": v, "calls": agent_eval.analyst_calls.get(k, 0)}
                for k, v in agent_eval.analyst_hit_rate.items()
            ],
            hide_index=True,
            column_config={"hit_rate": PCT},
        )
        if agent_eval.verdict_hit_rate is not None:
            st.metric("Judge verdict hit rate", f"{agent_eval.verdict_hit_rate:.0%}")
    for c in report.caveats:
        st.caption(f"⚠️ {c}")


def monitor_tab(s: Settings, journal: Journal) -> None:
    holdings = service.current_holdings(journal, s)
    st.subheader("Holdings")
    st.caption(f"Cash ${holdings.cash:,.2f}")
    if holdings.shares:
        st.dataframe([{"ticker": t, "shares": n} for t, n in sorted(holdings.shares.items())], hide_index=True)
    else:
        st.caption("No positions recorded yet. Approve a plan on the Portfolio tab first.")

    st.subheader("Mark to market")
    c1, c2 = st.columns(2)
    default = date(2024, 7, 31) if s.data.provider == "synthetic" else date.today() - timedelta(days=1)
    as_of = c1.date_input("As of", default, key="monitor_date")
    summarize = c2.checkbox("Add a plain-language summary", help="One extra LLM call")
    if st.button("Check the portfolio"):
        with st.spinner("Marking to market..."):
            report = service.monitor(as_of, s, journal, summarize)
        if report is None:
            st.info("No plan in the journal yet. Run the pipeline first.")
            return
    report = service.latest_monitoring(journal)
    if report is None:
        return
    cols = st.columns(3)
    excess = report.portfolio_return - report.benchmark_return
    st.caption(f"Since the plan of {report.plan_date}, marked to {report.as_of}.")
    cols[0].metric("Portfolio return", f"{report.portfolio_return:.2%}", f"{excess:+.2%} vs benchmark")
    cols[1].metric("Benchmark return", f"{report.benchmark_return:.2%}")
    cols[2].metric("Largest drift", f"{report.max_drift:.2%}")
    for a in report.alerts:
        st.warning(a)
    if report.summary:
        st.info(report.summary)
    st.dataframe(
        [{"ticker": t, "drift": d} for t, d in sorted(report.drift.items(), key=lambda kv: -abs(kv[1]))],
        hide_index=True,
        column_config={"drift": PCT},
    )


def main() -> None:
    st.set_page_config(page_title="Stock assistant", page_icon="📈", layout="wide")
    s, journal = sidebar()
    run_controls(s, journal)
    run = pick_run(journal)
    st.title(f"Run {run.run_id}" if run else "Stock assistant")
    tabs = st.tabs(["Portfolio", "Signals", "Agents", "Backtest", "Monitor"])
    if run is None:
        for t in tabs[:3]:
            t.info("No runs in the journal yet. Pick a date in the sidebar and run the pipeline.")
    else:
        with tabs[0]:
            portfolio_tab(run, s, journal)
        with tabs[1]:
            signals_tab(run)
        with tabs[2]:
            agents_tab(run)
    with tabs[3]:
        backtest_tab(s)
    with tabs[4]:
        monitor_tab(s, journal)


main()
