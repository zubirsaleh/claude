from dataclasses import dataclass, field

import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading import paper
from trading.backtest import CostModel, RiskModel, bars_per_year, run_backtest
from trading.strategies import get_strategy

FULL = make_ohlcv(n=1600, seed=4, vol=0.008)
DEPLOY_AT = 1000  # loader returns bars [0, DEPLOY_AT]; the last one is still "forming"
COST = CostModel(fee_bps=5, slippage_bps=2)


@dataclass
class FakeReport:
    verdict: str = "CANDIDATE"
    strategy: str = "momentum"
    params: dict = field(default_factory=lambda: {"roc_period": 10, "threshold": 0.5})
    wf_metrics: dict = field(default_factory=lambda: {"sharpe": 1.2, "win_rate": 0.45, "expectancy_r": 0.3,
                                                      "max_drawdown": -0.1, "n_trades": 40, "bars": 500})
    oos_metrics: dict = field(default_factory=lambda: {"sharpe": 1.0, "win_rate": 0.44, "expectancy_r": 0.25})
    monte_carlo: dict = field(default_factory=lambda: {"max_dd_p95": -0.9, "prob_loss": 0.05})


class Feed:
    """Pretends to be TradingView: returns history up to `upto`, last bar still forming."""
    def __init__(self, upto):
        self.upto = upto

    def __call__(self, symbol, exchange, interval, bars=0):
        return FULL.iloc[: self.upto + 1].reset_index(drop=True)


@pytest.fixture
def store(tmp_path):
    return paper.PaperStore(tmp_path / "paper.db")


def _deploy(store, report=None, **kw):
    df = FULL.iloc[: DEPLOY_AT + 1]
    return paper.deploy(store, report or FakeReport(), "BTCUSDT", "BINANCE", "1h", df, COST, chat_id=42, **kw)


def test_deploy_requires_validated_strategy(store):
    with pytest.raises(paper.NotValidated):
        _deploy(store, FakeReport(verdict="REVIEW"))
    dep_id = _deploy(store, FakeReport(verdict="REVIEW"), force=True)
    dep = store.deployment(dep_id)
    assert dep["status"] == paper.ACTIVE and dep["verdict"] == "REVIEW"
    assert "forced" in store.events(dep_id)[0]["message"]


def test_deploy_starts_at_last_closed_bar(store):
    dep = store.deployment(_deploy(store))
    assert pd.Timestamp(dep["start_time"]) == FULL["datetime"].iloc[DEPLOY_AT - 1]
    assert dep["risk"]["trailing_stop"] is True  # momentum's risk override is kept


def test_paper_matches_backtest_exactly(store):
    """Paper trading must follow exactly the backtest's fill rules on the new bars."""
    dep_id = _deploy(store)
    upto = 1500
    paper.tick(store, loader=Feed(upto))

    closed = FULL.iloc[:upto].reset_index(drop=True)  # forming bar `upto` excluded
    spec = get_strategy("momentum")
    sig = spec.signals(closed, roc_period=10, threshold=0.5)
    expected = run_backtest(closed, sig, COST, RiskModel(trailing_stop=True), start=DEPLOY_AT - 1,
                            close_at_end=False, periods_per_year=bars_per_year(closed["datetime"]))

    got = store.trades(dep_id)
    assert len(got) == len(expected.trades) > 5
    assert got["pnl"].tolist() == pytest.approx([t.pnl for t in expected.trades])
    eq = store.equity(dep_id)
    assert eq.iloc[-1] == pytest.approx(expected.equity.iloc[-1])
    assert eq.index[-1] == FULL["datetime"].iloc[upto - 1]
    dep = store.deployment(dep_id)
    assert dep["metrics"]["n_trades"] == len(expected.trades)
    assert (dep["open_position"] is None) == (expected.open_position is None)


def test_no_trades_before_deployment(store):
    dep_id = _deploy(store)
    paper.tick(store, loader=Feed(1300))
    first_entry = pd.to_datetime(store.trades(dep_id)["entry_time"]).min()
    assert first_entry > FULL["datetime"].iloc[DEPLOY_AT - 1]


def test_events_are_emitted_once(store):
    _deploy(store)
    first = paper.tick(store, loader=Feed(1300))
    assert any(e.kind == "EXIT" for e in first) and all(e.chat_id == 42 for e in first)
    assert paper.tick(store, loader=Feed(1300)) == []
    later = paper.tick(store, loader=Feed(1400))
    texts = {e.message for e in first}
    assert not any(e.message in texts for e in later)


def test_every_closed_trade_has_one_exit_event(store):
    dep_id = _deploy(store)
    events = []
    for upto in range(1010, 1400, 7):  # many small ticks, like a live poller
        events += paper.tick(store, loader=Feed(upto))
    assert sum(e.kind == "EXIT" for e in events) == len(store.trades(dep_id))
    assert sum(e.kind == "ENTRY" for e in events) >= len(store.trades(dep_id))


def test_nothing_happens_without_new_closed_bars(store):
    dep_id = _deploy(store)
    assert paper.tick(store, loader=Feed(DEPLOY_AT)) == []
    assert store.trades(dep_id).empty


def test_kill_switch_halts_on_drawdown_beyond_monte_carlo(store):
    report = FakeReport(monte_carlo={"max_dd_p95": -0.001, "prob_loss": 0.05})
    dep_id = _deploy(store, report)
    events = paper.tick(store, loader=Feed(1500))
    dep = store.deployment(dep_id)
    assert dep["status"] == paper.HALTED and "Kill switch" in dep["note"]
    assert any(e.kind == "HALTED" for e in events)
    assert paper.tick(store, loader=Feed(1600 - 1)) == []  # halted deployments stay frozen


def test_failed_feed_does_not_block_other_deployments(store):
    _deploy(store)
    good = _deploy(store)

    def flaky(symbol, *a, **k):
        if flaky.calls == 0:
            flaky.calls += 1
            raise ConnectionError("down")
        return Feed(1300)(symbol, *a, **k)
    flaky.calls = 0
    paper.tick(store, loader=flaky)
    assert store.deployment(good)["last_tick"] is not None


def test_readiness_needs_time_and_trades(store):
    dep_id = _deploy(store)
    paper.tick(store, loader=Feed(1040))
    checks = {c["check"]: c for c in paper.readiness(store.deployment(dep_id))}
    assert not checks["Duration"]["ok"]
    assert not checks["Live deployment"]["ok"]


def test_stop_and_status_formatting(store):
    dep_id = _deploy(store)
    paper.tick(store, loader=Feed(1300))
    store.set_status(dep_id, paper.STOPPED, "stopped by user")
    assert paper.tick(store, loader=Feed(1400)) == []
    text = paper.format_status(store.deployments())
    assert "STOPPED" in text and "BTCUSDT" in text
    detail = paper.format_detail(store, store.deployment(dep_id))
    assert "Paper vs backtest" in detail


def test_digest_collapses_bursts_but_keeps_halts():
    burst = [paper.Event(1, 42, "EXIT", f"#1 X: closed LONG at {i} (stop)") for i in range(10)]
    burst.append(paper.Event(1, 42, "HALTED", "#1 halted"))
    quiet = [paper.Event(2, 42, "ENTRY", "#2 entry")]
    out = paper.digest(burst + quiet)
    kinds = [(e.deployment_id, e.kind) for e in out]
    assert kinds == [(1, "DIGEST"), (1, "HALTED"), (2, "ENTRY")]
    assert "10 trades closed" in out[0].message


def _mirror_executor(store):
    from trading.brokers import SimBroker
    from trading.execution import Executor, RiskLimits
    sim = SimBroker(store.path, starting_cash=100_000, fee_bps=0, slippage_bps=0)
    return Executor(store.path, RiskLimits(), broker_factory=lambda s: sim), sim


def test_broker_mirror_tracks_paper_position(store):
    dep_id = _deploy(store)
    store.set_mirror(dep_id, True)
    ex, sim = _mirror_executor(store)
    kinds = []
    for upto in range(1010, 1400, 9):
        kinds += [e.kind for e in paper.tick(store, loader=Feed(upto), executor=ex)]
        dep = store.deployment(dep_id)
        pos = sim.position("BTCUSDT")
        paper_side = dep["open_position"]["side"] if dep["open_position"] else 0
        broker_side = 0 if pos is None else (1 if pos.units > 0 else -1)
        assert broker_side == paper_side == dep["broker_target"]
    assert "BROKER" in kinds
    assert (ex.orders()["source"] == f"paper:#{dep_id}").all()


def test_broker_mirror_closes_when_halted(store):
    dep_id = _deploy(store, FakeReport(monte_carlo={"max_dd_p95": -0.02, "prob_loss": 0.05}))
    store.set_mirror(dep_id, True)
    ex, sim = _mirror_executor(store)
    for upto in range(1010, 1599, 9):
        paper.tick(store, loader=Feed(upto), executor=ex)
        if store.deployment(dep_id)["status"] == paper.HALTED:
            break
    assert store.deployment(dep_id)["status"] == paper.HALTED
    assert sim.position("BTCUSDT") is None


def test_unmirrored_deployments_never_touch_the_broker(store):
    _deploy(store)
    ex, sim = _mirror_executor(store)
    paper.tick(store, loader=Feed(1300), executor=ex)
    assert sim.positions() == [] and ex.orders().empty


def test_schema_migration_adds_mirror_columns(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as c:  # a database created before mirroring existed
        c.executescript(paper.SCHEMA)
    store = paper.PaperStore(db)
    dep = store.deployment(_deploy(store))
    assert dep["broker_mirror"] == 0 and dep["broker_target"] == 0
