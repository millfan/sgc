"""Command line entry point: ``stockassistant run | approve | backtest | monitor | dashboard``."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path

from stockassistant import service
from stockassistant.config import Settings
from stockassistant.memory.journal import Journal
from stockassistant.schemas import Holdings, RebalancePlan
from stockassistant.stages.data_universe import DataQualityError


def _settings(args: argparse.Namespace) -> Settings:
    return service.load(args.config, args.provider, getattr(args, "llm", None))


def _journal(s: Settings) -> Journal:
    return service.open_journal(s)


def current_holdings(journal: Journal, s: Settings, path: str | None) -> Holdings:
    return service.current_holdings(journal, s, path)


def _print_plan(plan: RebalancePlan) -> None:
    print(f"\nRebalance plan for {plan.as_of}  (portfolio value ${plan.portfolio_value:,.0f})")
    print(f"{'side':<5} {'ticker':<7} {'shares':>8} {'price':>10} {'notional':>12} {'cost':>8} {'target':>8}")
    for o in plan.orders:
        print(
            f"{o.side:<5} {o.ticker:<7} {o.shares:>8} {o.est_price:>10.2f} {o.notional:>12,.0f} "
            f"{o.est_cost:>8.2f} {o.target_weight:>8.2%}"
        )
    for sk in plan.skipped:
        print(f"skip  {sk.ticker:<7} {sk.reason}")
    print(f"turnover {plan.turnover:.1%}, estimated cost ${plan.est_total_cost:,.2f}")
    print(plan.note)


def cmd_run(args: argparse.Namespace) -> int:
    s = _settings(args)
    journal = _journal(s)
    holdings = current_holdings(journal, s, args.holdings)
    try:
        result = service.run_pipeline(args.date, s, journal, holdings)
    except DataQualityError as exc:
        print(f"Run stopped by the data-quality guardrail: {exc}", file=sys.stderr)
        return 3
    print(f"run {result.run_id}: {result.status}. {result.message}")
    if result.plan:
        _print_plan(result.plan)
        print(f"\nReview it, place the trades yourself, then record them with: stockassistant approve {result.run_id}")
    return 0 if result.status == "planned" else 2


def cmd_approve(args: argparse.Namespace) -> int:
    s = _settings(args)
    try:
        new = service.approve_run(_journal(s), s, args.run_id)
    except service.ApprovalError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Recorded run {args.run_id} as executed. Holdings: {new.model_dump_json()}")
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    report, agent_eval = service.backtest(args.start, args.end, _settings(args), args.mode)
    out = {
        "backtest": report.model_dump(mode="json"),
        "agent_eval": agent_eval.model_dump(mode="json") if agent_eval else None,
    }
    if args.output:
        Path(args.output).write_text(json.dumps(out, indent=2))
    summary = {k: v for k, v in out["backtest"].items() if k != "equity_curve"}
    print(json.dumps({"backtest": summary, "agent_eval": out["agent_eval"]}, indent=2))
    return 0


def cmd_monitor(args: argparse.Namespace) -> int:
    s = _settings(args)
    report = service.monitor(args.date, s, _journal(s), args.summarize)
    if report is None:
        print("No plan in the journal yet. Run the pipeline first.")
        return 1
    print(report.model_dump_json(indent=2))
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """Start the Streamlit dashboard (needs the ``dashboard`` extra)."""
    import subprocess

    try:
        import streamlit  # noqa: F401
    except ImportError:
        print("Streamlit is not installed. Run: uv sync --extra dashboard", file=sys.stderr)
        return 1
    app = Path(__file__).with_name("dashboard") / "app.py"
    cmd = [sys.executable, "-m", "streamlit", "run", str(app), "--server.port", str(args.port)]
    if args.config:
        cmd += ["--", "--config", args.config]
    return subprocess.call(cmd)


def cmd_update_universe(args: argparse.Namespace) -> int:
    from stockassistant.data.universe_list import fetch_sp500, write_members

    s = _settings(args)
    if not s.data.universe_file:
        print("data.universe_file is empty in the config; nothing to update", file=sys.stderr)
        return 1
    old = {m.ticker for m in s.universe_members()} if s.data.universe_file else set()
    members = fetch_sp500()
    path = write_members(members, s.data.universe_file)
    new = {m.ticker for m in members}
    print(f"Wrote {len(members)} S&P 500 constituents to {path}")
    print(f"added: {sorted(new - old) or 'none'}; removed: {sorted(old - new) or 'none'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stockassistant", description=__doc__)
    p.add_argument("--config", help="TOML config file (default: config/default.toml)")
    p.add_argument("--provider", choices=["yfinance", "synthetic"], help="override the data provider")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run stages 1 to 9 for one date and print the trade plan")
    r.add_argument("--date", type=date.fromisoformat, default=date.today())
    r.add_argument("--holdings", help='JSON file with current holdings: {"cash": ..., "shares": {...}}')
    r.add_argument("--llm", choices=["anthropic", "offline"], help="override the LLM provider")
    r.set_defaults(func=cmd_run)

    a = sub.add_parser("approve", help="record that you placed a plan's trades (paper trading)")
    a.add_argument("run_id")
    a.set_defaults(func=cmd_approve)

    b = sub.add_parser("backtest", help="walk-forward backtest")
    b.add_argument("--start", type=date.fromisoformat, required=True)
    b.add_argument("--end", type=date.fromisoformat, required=True)
    b.add_argument("--mode", choices=["quant", "full"], default="quant")
    b.add_argument("--llm", choices=["anthropic", "offline"], help="override the LLM provider (full mode)")
    b.add_argument("--output", help="write the full report, with the equity curve, to this JSON file")
    b.set_defaults(func=cmd_backtest)

    m = sub.add_parser("monitor", help="mark the latest plan to market and raise alerts")
    m.add_argument("--date", type=date.fromisoformat, default=date.today())
    m.add_argument("--summarize", action="store_true", help="add a plain-language LLM summary")
    m.add_argument("--llm", choices=["anthropic", "offline"], help="override the LLM provider")
    m.set_defaults(func=cmd_monitor)

    u = sub.add_parser("update-universe", help="refresh the S&P 500 constituent list in the universe file")
    u.set_defaults(func=cmd_update_universe)

    d = sub.add_parser("dashboard", help="open the Streamlit dashboard in the browser")
    d.add_argument("--port", type=int, default=8501)
    d.set_defaults(func=cmd_dashboard)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
