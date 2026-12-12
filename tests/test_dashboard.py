"""Smoke tests: every dashboard page renders without exceptions (no network)."""
from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from tests.conftest import make_ohlcv
from tests.test_paper import FULL, Feed, FakeReport, _deploy
from trading import paper

APP = str(Path(__file__).resolve().parent.parent / "dashboard" / "app.py")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPER_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    return paper.PaperStore()


def _page(name):
    at = AppTest.from_file(APP, default_timeout=60).run()
    if name != "Paper trading":
        at.sidebar.radio[0].set_value(name).run()
    assert not at.exception, at.exception
    return at


def test_paper_page_empty(db):
    at = _page("Paper trading")
    assert "No paper deployments" in at.info[0].value


def test_paper_page_with_deployment(db):
    dep_id = _deploy(db)
    paper.tick(db, loader=Feed(1300))
    at = _page("Paper trading")
    assert at.metric[0].value == "1"
    assert any("Paper vs backtest" in h.value for h in at.subheader)
    assert len(at.dataframe) >= 2  # deployments + trade journal
    assert db.trades(dep_id).shape[0] > 0


def test_research_page_runs_and_deploys(db, monkeypatch):
    import trading.research as research
    monkeypatch.setattr(research, "load_history", lambda *a, **k: make_ohlcv(n=2000, seed=2))
    at = _page("Research")
    at.text_input[0].set_value("EURUSD")
    at.selectbox[1].set_value("momentum")
    at.button[0].click().run()
    assert not at.exception, at.exception
    assert any("Validation gate" in h.value for h in at.subheader)

    if at.checkbox:  # did not pass the gate: deploy only with the explicit override
        at.checkbox[0].check().run()
    deploy = next(b for b in at.button if b.label == "Deploy to paper trading")
    deploy.click().run()
    assert not at.exception, at.exception
    (dep,) = db.deployments()
    assert dep["symbol"] == "EURUSD" and dep["chat_id"] == 42


def test_research_page_rejects_bad_symbol(db):
    at = _page("Research")
    at.text_input[0].set_value("EUR<script>")
    at.button[0].click().run()
    assert at.error and "Symbol" in at.error[0].value


def test_market_widget_validates_symbol():
    from dashboard.widgets import tradingview_widget
    html = tradingview_widget("OANDA:EURUSD", "1h")
    assert '"symbol": "OANDA:EURUSD"' in html and '"interval": "60"' in html
    with pytest.raises(ValueError):
        tradingview_widget('OANDA:EUR"});alert(1)//', "1h")


def test_market_page_renders(db):
    at = _page("Market")
    assert at.title[0].value == "Market"


def test_broker_page_empty_and_with_position(db, monkeypatch):
    monkeypatch.setenv("BROKER", "sim")
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    at = _page("Broker")
    assert any("sim account" in h.value for h in at.subheader)
    assert "<WEBHOOK_SECRET>" in at.code[0].value

    from trading.execution import Executor, Intent
    Executor().execute(Intent("webhook:a", "AAPL", 1, 100.0, 98.0))
    _deploy(db)
    at = _page("Broker")
    assert at.metric[2].value == "1"
    assert len(at.dataframe) == 2  # positions + order journal
    assert len(at.toggle) == 1

    next(b for b in at.button if b.label == "Halt new entries").click().run()
    assert not at.exception, at.exception
    assert Executor().halted
    assert any("HALTED" in e.value for e in at.error)
