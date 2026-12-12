import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading.research import Request, parse_request, research
from trading.strategies import get_strategy
from trading.validation import deflated_sharpe, gate, monte_carlo, walk_forward


def test_walk_forward_windows_never_test_on_training_data():
    df = make_ohlcv(n=1200)
    wf = walk_forward(df, get_strategy("momentum"), n_folds=4, train_ratio=0.5, min_trades=1)
    assert len(wf.folds) == 4
    for f in wf.folds:
        assert pd.Timestamp(f["train"][1]) < pd.Timestamp(f["test"][0])
    for a, b in zip(wf.folds, wf.folds[1:]):
        assert pd.Timestamp(a["test"][1]) < pd.Timestamp(b["test"][0])
    assert wf.equity.index.is_monotonic_increasing
    assert wf.equity.index[0] == df["datetime"].iloc[600]
    assert wf.equity.index[-1] == df["datetime"].iloc[-1]


def test_monte_carlo_is_reproducible_and_sane():
    r = [0.02, -0.01, 0.015, -0.005, 0.01]
    a, b = monte_carlo(r, seed=1), monte_carlo(r, seed=1)
    assert a == b
    assert a["return_p5"] <= a["return_p50"] <= a["return_p95"]
    assert monte_carlo([0.01, 0.02, 0.03])["prob_loss"] == 0
    assert monte_carlo([0.01])["sims"] == 0


def test_deflated_sharpe_penalises_more_trials():
    import numpy as np
    rng = np.random.default_rng(3)
    rets = pd.Series(rng.normal(0.0005, 0.01, 2000))
    few = deflated_sharpe(rets, list(rng.normal(0, 0.01, 3)))
    many = deflated_sharpe(rets, list(rng.normal(0, 0.01, 500)))
    assert many["dsr"] < few["dsr"]


def _m(sharpe, trades=50, pf=1.5):
    return {"sharpe": sharpe, "n_trades": trades, "profit_factor": pf, "folds_profitable": 3}


def test_gate_blocks_live_and_requires_paper_when_all_pass():
    mc = {"sims": 1000, "prob_loss": 0.02, "max_dd_p95": -0.1}
    steps = gate(_m(1.5), _m(1.0, 20), _m(1.0), mc, {"dsr": 0.99, "trials": 10})
    status = {s["step"]: s["status"] for s in steps}
    assert status["Paper trading"] == "REQUIRED"
    assert status["Live deployment"] == "BLOCKED"


def test_gate_fails_oos_decay():
    mc = {"sims": 1000, "prob_loss": 0.02, "max_dd_p95": -0.1}
    steps = gate(_m(2.0), _m(0.5, 20), _m(1.0), mc, {"dsr": 0.99, "trials": 10})
    oos = next(s for s in steps if s["step"].startswith("Out-of-sample"))
    assert oos["status"] == "FAILED"
    assert next(s for s in steps if s["step"] == "Paper trading")["status"] == "BLOCKED"


def test_random_walk_produces_no_candidates():
    """The whole point of the gate: noise must not graduate to paper trading."""
    df = make_ohlcv(n=3000, seed=11, freq="4h")
    res = research(Request("RW", "BINANCE", "4h", "all", 3000), df=df)
    assert len(res.reports) == 4
    assert all(r.verdict != "CANDIDATE" for r in res.reports)


@pytest.mark.parametrize("text,expect", [
    ("EURUSD 15m breakout", ("EURUSD", "OANDA", "15m", "breakout", 5000)),
    ("btcusdt binance 4h", ("BTCUSDT", "BINANCE", "4h", "all", 5000)),
    ("NASDAQ:AAPL 1d trend 3000", ("AAPL", "NASDAQ", "1d", "trend", 3000)),
    ("ETHUSDT mean-reversion 1h", ("ETHUSDT", "BINANCE", "1h", "meanrev", 5000)),
    ("XAUUSD 1M", ("XAUUSD", "OANDA", "1M", "all", 5000)),
])
def test_parse_request(text, expect):
    r = parse_request(text)
    assert (r.symbol, r.exchange, r.interval, r.strategy, r.bars) == expect


@pytest.mark.parametrize("bad", ["", "15m trend", "EUR<script> 1h"])
def test_parse_request_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_request(bad)
