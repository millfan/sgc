from datetime import date
from pathlib import Path

import pytest

from stockassistant import service
from stockassistant.dashboard import views
from stockassistant.memory.journal import FileJournal

APP = Path(__file__).resolve().parents[1] / "src" / "stockassistant" / "dashboard" / "app.py"


@pytest.fixture(scope="module")
def journaled_run(tmp_path_factory, settings):
    journal = FileJournal(tmp_path_factory.mktemp("journal"))
    result = service.run_pipeline(date(2024, 6, 28), settings, journal)
    return journal, result


def test_service_lists_and_loads_a_run(journaled_run):
    journal, result = journaled_run
    runs = service.list_runs(journal)
    assert [r.run_id for r in runs] == [result.run_id] and not runs[0].approved
    run = service.load_run(journal, result.run_id)
    assert run is not None and run.plan == result.plan
    assert run.reports and run.debate and run.regime and run.alpha and run.adjustments
    assert run.stages[0] == "snapshot" and run.stages[-1] == "run_result"
    assert service.load_run(journal, "missing") is None


def test_service_approve_once_then_monitor(tmp_path, settings):
    journal = FileJournal(tmp_path)
    result = service.run_pipeline(date(2024, 6, 28), settings, journal)
    holdings = service.approve_run(journal, settings, result.run_id)
    assert holdings.shares and service.list_runs(journal)[0].approved
    with pytest.raises(service.ApprovalError):
        service.approve_run(journal, settings, result.run_id)
    report = service.monitor(date(2024, 7, 31), settings, journal)
    assert report is not None and service.latest_monitoring(journal) == report


def test_views_reshape_without_inventing_numbers(journaled_run):
    journal, result = journaled_run
    run = service.load_run(journal, result.run_id)
    assert run and run.plan and run.reports and run.alpha and run.debate and run.proposal
    weights = views.weights_table(run.plan, run.snapshot["sectors"], run.proposal)
    assert weights["target_weight"].tolist() == sorted(
        (w for w in run.plan.target_weights.values() if w > 0), reverse=True
    )
    assert views.sector_table(weights)["weight"].sum() == pytest.approx(weights["target_weight"].sum())
    assert len(views.orders_table(run.plan)) == len(run.plan.orders)
    alpha = views.alpha_table(run.alpha, run.short_list)
    assert alpha["short_listed"].sum() == len(set(run.short_list.tickers) & set(alpha["ticker"]))
    assert len(views.reports_table(run.reports)) == len(run.reports.reports)
    assert "macro" not in views.view_matrix(run.reports).columns
    assert len(views.verdicts_table(run.debate)) == len(run.debate.verdicts)
    assert views.usage_table(run.llm_usage)["calls"].sum() > 0


def test_equity_and_drawdown(settings, provider):
    from stockassistant.stages.backtest import run_backtest

    report, _ = run_backtest(date(2023, 1, 1), date(2023, 6, 30), settings, provider)
    eq = views.equity_series(report)
    dd = views.drawdown_series(eq)
    assert eq.index.is_monotonic_increasing and (dd <= 0).all()
    assert -dd.min() <= report.max_drawdown + 1e-9  # month-end points can only miss intra-month lows


def test_app_renders_empty_then_runs(tmp_path, monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.chdir(tmp_path)  # the file journal lives in ./runs
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    at = testing.AppTest.from_file(str(APP), default_timeout=120).run()
    assert not at.exception
    assert any("No runs" in i.value for i in at.info)

    at.sidebar.button[0].click().run()
    assert not at.exception
    assert any("planned" in s.value for s in at.sidebar.success)
    assert at.title[0].value.startswith("Run 2024-06-28")
    assert [t.label for t in at.tabs] == ["Portfolio", "Signals", "Agents", "Backtest", "Monitor"]
    assert len(at.dataframe) > 5

    record = next(b for b in at.button if b.label.startswith("I placed these trades"))
    record.click().run()
    assert not at.exception
    assert any("executed" in s.value for s in at.success)

    at.tabs[3].date_input[0].set_value(date(2023, 1, 1))
    at.tabs[3].date_input[1].set_value(date(2023, 3, 31))
    at.button(key="FormSubmitter:backtest-Run backtest").click().run()
    assert not at.exception
    assert any(m.label == "Sharpe" for m in at.tabs[3].metric)

    next(b for b in at.button if b.label == "Check the portfolio").click().run()
    assert not at.exception
    assert any(m.label == "Portfolio return" for m in at.tabs[4].metric)
