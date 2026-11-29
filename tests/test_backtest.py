import numpy as np
import pandas as pd
import pytest

from scalper.backtest import (
    CostModel, deflated_sharpe, metrics, prepare, random_benchmark, signals, simulate,
    verdict, walk_forward,
)
from scalper.settings import LIMITS
from tests.conftest import make_bars

UNITS = LIMITS.units  # 40
NOCOST = CostModel(spread=0.0, slippage=0.0)
COST = CostModel(spread=0.35, slippage=0.10)


def flat_bars(start="2026-11-17 14:00", n=120, px=4000.0):
    """Perfectly flat bars (range 0.2) so every move in a test is deliberate."""
    idx = pd.date_range(start, periods=n, freq="1min", tz="UTC", name="time")
    return pd.DataFrame({"open": px, "high": px + 0.1, "low": px - 0.1, "close": px,
                         "volume": 100.0}, index=idx)


def setbar(b, i, o, h, l, c):
    b.iloc[i, :4] = [o, h, l, c]


def feats(b):
    f, r = prepare(b)
    f["entries_ok"] = True  # sessions tested separately; keep these tests about fills
    return f


def one_signal(f, i, side, stop, tp):
    sig = pd.DataFrame({"side": 0, "stop": np.nan, "tp": np.nan}, index=f.index)
    sig.iloc[i] = [side, stop, tp]
    return sig


def test_long_hits_target_with_costs():
    b = flat_bars()
    setbar(b, 31, 4000.0, 4006.5, 3999.9, 4006.0)
    f = feats(b)
    res = simulate(f, one_signal(f, 29, 1, 3995.0, 4006.0), costs=COST)
    t = res.trades[0]
    assert t.entry == pytest.approx(4000.0 + 0.35 + 0.10)   # bar 30 open + spread + slip
    assert t.reason == "target" and t.exit == pytest.approx(4006.0)
    assert t.pnl == pytest.approx((4006.0 - 4000.45) * UNITS)
    assert t.cost == pytest.approx(UNITS * (0.35 + 0.10))     # no slippage on limit exit


def test_stop_wins_when_bar_touches_both():
    b = flat_bars()
    setbar(b, 31, 4000.0, 4010.0, 3990.0, 4000.0)
    f = feats(b)
    t = simulate(f, one_signal(f, 29, 1, 3995.0, 4006.0), costs=NOCOST).trades[0]
    assert t.reason == "stop" and t.exit == pytest.approx(3995.0)


def test_gap_through_stop_fills_at_open():
    b = flat_bars()
    setbar(b, 31, 3992.0, 3993.0, 3991.0, 3992.5)
    f = feats(b)
    t = simulate(f, one_signal(f, 29, 1, 3995.0, 4006.0), costs=NOCOST).trades[0]
    assert t.reason == "stop (gap)" and t.exit == pytest.approx(3992.0)


def test_short_stopped_on_ask():
    b = flat_bars()
    setbar(b, 31, 4000.0, 4004.8, 3999.9, 4004.0)  # bid high 4004.8 + spread 0.35 >= 4005
    f = feats(b)
    t = simulate(f, one_signal(f, 29, -1, 4005.0, 3990.0), costs=COST).trades[0]
    assert t.entry == pytest.approx(4000.0 - 0.10)
    assert t.reason == "stop" and t.exit == pytest.approx(4005.0 + 0.10)


def test_time_stop_and_one_position_at_a_time():
    b = flat_bars(n=200)
    f = feats(b)
    sig = one_signal(f, 29, 1, 3995.0, 4006.0)
    sig.iloc[40] = [1, 3995.0, 4006.0]  # ignored: already in a trade
    res = simulate(f, sig, costs=NOCOST, max_hold=60)
    assert len(res.trades) == 1
    t = res.trades[0]
    assert t.reason == "time"
    assert (t.exit_time - t.entry_time) == pd.Timedelta(minutes=59)


def test_forced_flat_before_rollover_and_no_entry_into_it():
    # 21:50 UTC Tue = 16:50 NY; rollover starts 16:55
    b = flat_bars(start="2026-11-17 21:30", n=30)
    f, _ = prepare(b)
    f["entries_ok"] = True
    t = simulate(f, one_signal(f, 5, 1, 3995.0, 4006.0), costs=NOCOST).trades[0]
    assert t.reason == "forced flat"
    assert t.exit_time == pd.Timestamp("2026-11-17 21:54", tz="UTC")


def test_data_gap_forces_exit_before_gap():
    b = flat_bars(n=60)
    b = pd.concat([b.iloc[:40], b.iloc[45:]])
    f = feats(b)
    t = simulate(f, one_signal(f, 29, 1, 3995.0, 4006.0), costs=NOCOST).trades[0]
    assert t.reason == "forced flat"
    assert t.exit_time == b.index[39]


def test_risk_gate_rejects_wide_stop():
    b = flat_bars()
    f = feats(b)
    res = simulate(f, one_signal(f, 29, 1, 3985.0, 4020.0), costs=COST)  # 15.35 * 40 > 400
    assert res.trades == []
    assert any("trade risk" in k for k in res.rejected)


def test_daily_stop_after_three_full_losses():
    b = flat_bars(n=200)
    f = feats(b)
    sig = pd.DataFrame({"side": 0, "stop": np.nan, "tp": np.nan}, index=f.index)
    for k, i in enumerate((10, 40, 70, 100)):
        sig.iloc[i] = [1, 3990.5, 4020.0]  # 394 risk at the gate
        setbar(b, i + 2, 4000.0, 4000.1, 3990.0, 3990.5)  # stop hit next bar after entry
    f = feats(b)
    res = simulate(f, sig, costs=NOCOST)
    assert len(res.trades) == 3
    assert any("daily" in k for k in res.rejected)


def test_trades_before_cut_are_unchanged_by_future_bars():
    bars = make_bars(n=4000, seed=11, vol=0.9)
    f, r = prepare(bars)
    full = simulate(f, signals(f, r, "vwap_reversion"), "vwap_reversion", COST).frame()
    cut = 3000
    fp, rp = prepare(bars.iloc[:cut])
    part = simulate(fp, signals(fp, rp, "vwap_reversion"), "vwap_reversion", COST).frame()
    last = bars.index[cut - 1]
    a = full[full["exit_time"] < last].reset_index(drop=True)
    p = part[part["exit_time"] < last].reset_index(drop=True)
    assert len(a) > 0
    pd.testing.assert_frame_equal(a, p)


def test_higher_costs_never_help():
    bars = make_bars(n=4000, seed=11, vol=0.9)
    f, r = prepare(bars)
    sig = signals(f, r, "liquidity_sweep")
    base = metrics(simulate(f, sig, costs=COST).frame())
    worse = metrics(simulate(f, sig, costs=CostModel(multiplier=2.0)).frame())
    assert worse["cost_usd_per_trade"] > base["cost_usd_per_trade"]
    assert worse["net_usd"] <= base["net_usd"]


def test_metrics_known_sequence():
    tr = pd.DataFrame({
        "pnl": [100.0, -50.0, -50.0, 200.0], "r": [1.0, -0.5, -0.5, 2.0], "cost": [10.0] * 4,
        "exit_time": pd.to_datetime(["2026-11-17 10:00", "2026-11-17 11:00",
                                     "2026-11-18 10:00", "2026-11-18 11:00"], utc=True),
    })
    m = metrics(tr)
    assert m["net_usd"] == 200.0
    assert m["profit_factor"] == 3.0
    assert m["win_rate"] == 0.5
    assert m["max_dd_pct"] == pytest.approx(100 / 40100 * 100, abs=0.01)


def test_random_benchmark_is_seeded():
    bars = make_bars(n=4000, seed=11, vol=0.9)
    f, r = prepare(bars)
    strat = simulate(f, signals(f, r, "liquidity_sweep"), costs=COST).frame()
    a = random_benchmark(f, r, "liquidity_sweep", strat, runs=3, seed=1)
    b = random_benchmark(f, r, "liquidity_sweep", strat, runs=3, seed=1)
    assert a == b and len(a) == 3


def test_walk_forward_tests_only_unseen_days():
    bars = make_bars(start="2026-11-16 23:10", n=1440 * 6, seed=4, vol=0.9)
    f, r = prepare(bars)
    trades, folds = walk_forward(f, r, "vwap_reversion", train_days=2, test_days=1,
                                 min_train_trades=1)
    assert len(folds) >= 2
    for fold in folds:
        assert fold["train"][1] < fold["test"][0]
    if len(trades):
        test_days = set()
        for fold in folds:
            if fold["params"] is not None:
                d0, d1 = fold["test"]
                test_days |= {d for d in f["tday"].unique() if d0 <= d <= d1}
        assert set(pd.to_datetime(trades["entry_time"]).map(
            lambda t: f.loc[t, "tday"])) <= test_days


def test_deflated_sharpe_penalises_more_trials():
    rng = np.random.default_rng(0)
    r = rng.normal(0.1, 1.0, 400)
    assert deflated_sharpe(r, 1) > deflated_sharpe(r, 50) > deflated_sharpe(r, 500)
    assert np.isnan(deflated_sharpe(r[:10], 5))


def test_verdict_rules():
    ok = {"trades": 400, "expectancy_usd": 5.0}
    assert verdict({"trades": 50}, ok, 99, 0.99).startswith("INSUFFICIENT")
    assert verdict(ok, {"expectancy_usd": -1}, 99, 0.99).startswith("REJECT")
    assert verdict(ok, ok, 90, 0.99).startswith("REJECT")
    assert verdict(ok, ok, 99, 0.5).startswith("REJECT")
    assert verdict(ok, ok, 99, 0.99).startswith("CANDIDATE")
