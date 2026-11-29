"""Service layer shared by every front end: the CLI, the Streamlit dashboard, and later an HTTP API.

Each function takes settings and a journal, calls the existing stages and graph, and returns the
typed contracts from ``schemas.py`` (or small read models defined here). Nothing in this module
knows about Streamlit or argparse, so a FastAPI app can expose the same functions as routes
without changing them. Numbers still come only from the stages; this layer only loads and wires.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from stockassistant.config import Settings, load_settings
from stockassistant.data import make_provider
from stockassistant.llm import make_llm
from stockassistant.memory import make_journal
from stockassistant.memory.journal import Journal
from stockassistant.schemas import (
    AdjustedPortfolio,
    AgentEvalReport,
    AlphaScores,
    AnalystReports,
    ApprovedPortfolio,
    BacktestReport,
    DebateRecord,
    DebateSide,
    DevilsAdvocateNote,
    Holdings,
    MonitoringReport,
    PortfolioProposal,
    RebalancePlan,
    RegimeAssessment,
    RiskRejection,
    RunResult,
    ShortList,
    Universe,
)


class ApprovalError(RuntimeError):
    pass


def load(config: str | Path | None = None, provider: str | None = None, llm: str | None = None) -> Settings:
    """Settings from the TOML file, with optional overrides for the data provider and the LLM."""
    s = load_settings(config)
    data = s.data.model_copy(update={"provider": provider}) if provider else s.data
    llm_cfg = s.llm.model_copy(update={"provider": llm}) if llm else s.llm
    return s.model_copy(update={"data": data, "llm": llm_cfg})


def open_journal(s: Settings) -> Journal:
    return make_journal(s.database_url, s.run.journal_dir)


def current_holdings(journal: Journal, s: Settings, path: str | Path | None = None) -> Holdings:
    """Holdings from a JSON file if given, else the latest recorded holdings, else all cash."""
    if path:
        return Holdings.model_validate_json(Path(path).read_text())
    entries = journal.history("holdings", limit=1)
    if entries:
        return Holdings.model_validate(entries[0].payload)
    return Holdings(cash=s.run.portfolio_value)


# ---------------------------------------------------------------- actions


def run_pipeline(as_of: date, s: Settings, journal: Journal, holdings: Holdings | None = None) -> RunResult:
    """Run stages 1 to 9 for one date. Raises ``DataQualityError`` when the data guardrail stops the run."""
    from stockassistant.graph import Deps
    from stockassistant.graph import run_pipeline as _run

    holdings = holdings or current_holdings(journal, s)
    deps = Deps(settings=s, provider=make_provider(s), llm=make_llm(s), journal=journal, holdings=holdings)
    return _run(as_of, deps)


def approve_run(journal: Journal, s: Settings, run_id: str) -> Holdings:
    """Record that the person placed a plan's trades (paper trading) and return the new holdings."""
    plans = [e for e in journal.history("plan", limit=500) if e.run_id == run_id]
    if not plans:
        raise ApprovalError(f"no plan found for run {run_id}")
    if is_approved(journal, run_id):
        raise ApprovalError(f"run {run_id} is already approved")
    plan = RebalancePlan.model_validate(plans[0].payload).model_copy(update={"status": "approved"})
    holdings = current_holdings(journal, s)
    shares, cash = dict(holdings.shares), holdings.cash
    for o in plan.orders:
        signed = o.shares if o.side == "buy" else -o.shares
        shares[o.ticker] = shares.get(o.ticker, 0.0) + signed
        cash -= signed * o.est_price + o.est_cost
    new = Holdings(cash=round(cash, 2), shares={t: n for t, n in shares.items() if n})
    journal.record(run_id, plan.as_of, "approval", {"plan": plan.model_dump(mode="json")})
    journal.record(run_id, plan.as_of, "holdings", new.model_dump(mode="json"))
    return new


def backtest(
    start: date, end: date, s: Settings, mode: Literal["quant", "full"] = "quant"
) -> tuple[BacktestReport, AgentEvalReport | None]:
    from stockassistant.stages.backtest import run_backtest

    llm = make_llm(s) if mode == "full" else None
    return run_backtest(start, end, s, make_provider(s), mode, llm)


def monitor(as_of: date, s: Settings, journal: Journal, summarize: bool = False) -> MonitoringReport | None:
    """Mark the latest plan to market and journal the report. ``None`` when there is no plan yet."""
    from stockassistant.stages import monitor as _monitor

    report = _monitor.run(as_of, journal, make_provider(s), s, make_llm(s) if summarize else None)
    if report is not None:
        journal.record(f"monitor-{as_of}", as_of, "monitoring", report.model_dump(mode="json"))
    return report


# ---------------------------------------------------------------- read models


class RunSummary(BaseModel):
    run_id: str
    as_of: date
    status: str
    message: str
    approved: bool


class RunDetails(BaseModel):
    """Every stage output one run journaled, parsed back into its contract."""

    run_id: str
    as_of: date
    stages: list[str] = Field(description="Journaled stage keys, in the order they were written")
    snapshot: dict[str, Any] | None = None  # the compact journal view, not the price history
    universe: Universe | None = None
    regime: RegimeAssessment | None = None
    alpha: AlphaScores | None = None
    short_list: ShortList | None = None
    reports: AnalystReports | None = None
    proposal: PortfolioProposal | None = None
    bull: DebateSide | None = None
    bear: DebateSide | None = None
    devils_note: DevilsAdvocateNote | None = None
    debate: DebateRecord | None = None
    adjustments: list[AdjustedPortfolio] = Field(default_factory=list)  # two when risk asked for a retry
    rejections: list[RiskRejection] = Field(default_factory=list)
    approved: ApprovedPortfolio | None = None
    plan: RebalancePlan | None = None
    llm_usage: dict[str, Any] | None = None
    result: RunResult | None = None
    executed: bool = False


_MODELS: dict[str, type[BaseModel]] = {
    "universe": Universe,
    "regime": RegimeAssessment,
    "alpha": AlphaScores,
    "short_list": ShortList,
    "reports": AnalystReports,
    "proposal": PortfolioProposal,
    "bull": DebateSide,
    "bear": DebateSide,
    "devils_note": DevilsAdvocateNote,
    "debate": DebateRecord,
    "approved": ApprovedPortfolio,
    "plan": RebalancePlan,
    "run_result": RunResult,
}


def is_approved(journal: Journal, run_id: str) -> bool:
    return any(e.run_id == run_id for e in journal.history("approval", limit=500))


def list_runs(journal: Journal, limit: int = 50) -> list[RunSummary]:
    """Completed pipeline runs, newest first."""
    approved = {e.run_id for e in journal.history("approval", limit=500)}
    return [
        RunSummary(
            run_id=e.run_id,
            as_of=e.known_at,
            status=str(e.payload.get("status", "")),
            message=str(e.payload.get("message", "")),
            approved=e.run_id in approved,
        )
        for e in journal.history("run_result", limit=limit)
    ]


def load_run(journal: Journal, run_id: str) -> RunDetails | None:
    entries = journal.run_entries(run_id)
    if not entries:
        return None
    fields: dict[str, Any] = {"adjustments": [], "rejections": []}
    for e in entries:
        if e.stage == "adjusted":
            fields["adjustments"].append(AdjustedPortfolio.model_validate(e.payload))
        elif e.stage == "rejection":
            fields["rejections"].append(RiskRejection.model_validate(e.payload))
        elif e.stage == "snapshot":
            fields["snapshot"] = e.payload
        elif e.stage == "llm_usage":
            fields["llm_usage"] = e.payload
        elif e.stage == "approval":
            fields["executed"] = True
        elif e.stage in _MODELS:
            key = "result" if e.stage == "run_result" else e.stage
            fields[key] = _MODELS[e.stage].model_validate(e.payload)
    return RunDetails(run_id=run_id, as_of=entries[0].known_at, stages=[e.stage for e in entries], **fields)


def latest_monitoring(journal: Journal) -> MonitoringReport | None:
    entries = journal.history("monitoring", limit=1)
    return MonitoringReport.model_validate(entries[0].payload) if entries else None
