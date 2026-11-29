"""Pure functions that turn stage contracts into tables for display.

They hold no Streamlit code, so they are unit-tested directly and can back JSON endpoints or a
web front end later. No number is computed here that a stage did not already compute; these only
reshape (and, for display, join) what the journal holds.
"""

from __future__ import annotations

import pandas as pd

from stockassistant.schemas import (
    AlphaScores,
    AnalystReports,
    ApprovedPortfolio,
    BacktestReport,
    DebateRecord,
    DebateSide,
    PortfolioProposal,
    RebalancePlan,
    ShortList,
)


def weights_table(
    plan: RebalancePlan,
    sectors: dict[str, str] | None = None,
    proposal: PortfolioProposal | None = None,
) -> pd.DataFrame:
    """Target weights, sorted largest first, with the sector and the proposal's weight for comparison."""
    sectors = sectors or {}
    proposed = proposal.weights() if proposal else {}
    rows = [
        {
            "ticker": t,
            "sector": sectors.get(t, ""),
            "proposed_weight": proposed.get(t),
            "target_weight": w,
        }
        for t, w in plan.target_weights.items()
        if w > 0
    ]
    df = pd.DataFrame(rows, columns=["ticker", "sector", "proposed_weight", "target_weight"])
    return df.sort_values("target_weight", ascending=False, ignore_index=True)


def sector_table(weights: pd.DataFrame) -> pd.DataFrame:
    if weights.empty:
        return pd.DataFrame(columns=["sector", "weight"])
    grouped = weights.assign(sector=weights["sector"].replace("", "Unknown")).groupby("sector")["target_weight"].sum()
    return grouped.sort_values(ascending=False).reset_index(name="weight")


def orders_table(plan: RebalancePlan) -> pd.DataFrame:
    cols = ["side", "ticker", "shares", "est_price", "notional", "est_cost", "current_weight", "target_weight"]
    return pd.DataFrame([o.model_dump(include=set(cols)) for o in plan.orders], columns=cols)


def skipped_table(plan: RebalancePlan) -> pd.DataFrame:
    cols = ["ticker", "reason", "current_weight", "target_weight"]
    return pd.DataFrame([s.model_dump(include=set(cols)) for s in plan.skipped], columns=cols)


def checks_table(approved: ApprovedPortfolio) -> pd.DataFrame:
    cols = ["name", "value", "limit", "passed", "action"]
    return pd.DataFrame([c.model_dump(include=set(cols)) for c in approved.checks], columns=cols)


def alpha_table(scores: AlphaScores, short_list: ShortList | None = None, top_features: int = 3) -> pd.DataFrame:
    """One row per scored stock, with the features that pushed its score most."""
    short = set(short_list.tickers) if short_list else set()
    held = set(short_list.from_holdings) if short_list else set()
    rows = []
    for s in sorted(scores.scores, key=lambda x: x.rank):
        drivers = sorted(s.contributions.items(), key=lambda kv: abs(kv[1]), reverse=True)[:top_features]
        rows.append(
            {
                "rank": s.rank,
                "ticker": s.ticker,
                "score": s.score,
                "short_listed": s.ticker in short,
                "held": s.ticker in held,
                "top_drivers": ", ".join(f"{k} {v:+.3f}" for k, v in drivers),
            }
        )
    return pd.DataFrame(rows, columns=["rank", "ticker", "score", "short_listed", "held", "top_drivers"])


def reports_table(reports: AnalystReports) -> pd.DataFrame:
    rows = [
        {
            "report_id": r.report_id,
            "ticker": r.ticker,
            "lens": r.lens,
            "view": r.view,
            "confidence": r.confidence,
            "risks": len(r.risks),
            "validated": r.validated,
        }
        for r in reports.reports
    ]
    return pd.DataFrame(rows, columns=["report_id", "ticker", "lens", "view", "confidence", "risks", "validated"])


def view_matrix(reports: AnalystReports) -> pd.DataFrame:
    """Ticker by lens grid of views (the macro report is market-wide and left out)."""
    df = reports_table(reports)
    df = df[df["lens"] != "macro"]
    if df.empty:
        return pd.DataFrame()
    return df.pivot_table(index="ticker", columns="lens", values="view", aggfunc="first").fillna("")


def proposal_table(proposal: PortfolioProposal) -> pd.DataFrame:
    cols = ["ticker", "baseline_weight", "tilt_units", "weight", "thesis", "cited_reports"]
    rows = [p.model_dump(include=set(cols)) | {"cited_reports": ", ".join(p.cited_reports)} for p in proposal.positions]
    return pd.DataFrame(rows, columns=cols).sort_values("weight", ascending=False, ignore_index=True)


def arguments_table(side: DebateSide) -> pd.DataFrame:
    rows = [{"target": a.target, "claim": a.claim, "cited_reports": ", ".join(a.cited_reports)} for a in side.arguments]
    return pd.DataFrame(rows, columns=["target", "claim", "cited_reports"])


def verdicts_table(debate: DebateRecord) -> pd.DataFrame:
    cols = ["ticker", "action", "confidence", "rationale"]
    return pd.DataFrame([v.model_dump(include=set(cols)) for v in debate.verdicts], columns=cols)


def usage_table(usage: dict | None) -> pd.DataFrame:
    if not usage:
        return pd.DataFrame(columns=["role", "calls", "input_tokens", "output_tokens"])
    roles = sorted(set(usage.get("calls", {})) | set(usage.get("input_tokens", {})))
    rows = [
        {
            "role": r,
            "calls": usage.get("calls", {}).get(r, 0),
            "input_tokens": usage.get("input_tokens", {}).get(r, 0),
            "output_tokens": usage.get("output_tokens", {}).get(r, 0),
        }
        for r in roles
    ]
    return pd.DataFrame(rows, columns=["role", "calls", "input_tokens", "output_tokens"])


def equity_series(report: BacktestReport) -> pd.Series:
    s = pd.Series(report.equity_curve, name="portfolio value")
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def drawdown_series(equity: pd.Series) -> pd.Series:
    return (equity / equity.cummax() - 1).rename("drawdown")
