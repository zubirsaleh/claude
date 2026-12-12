"""Known-answer tests: every number below is computed by hand.

Bars have a constant 2-point range, so ATR(3) == 2 and a 2xATR stop sits
4 points away. Risking 1% of 10,000 = 100 over 4 points => 25 units.
"""
import pandas as pd
import pytest

from tests.conftest import bars
from trading.backtest import CostModel, RiskModel, compute_metrics, run_backtest

FLAT = (100, 101, 99, 100)
NO_COST = CostModel(fee_bps=0, slippage_bps=0)
RISK = RiskModel(risk_per_trade=0.01, stop_atr_mult=2.0, atr_period=3, max_leverage=1.0)


def sig(n, on: dict):
    s = pd.Series(0, index=range(n))
    for i, v in on.items():
        s[i] = v
    return s


def test_long_enters_next_open_and_exits_on_signal():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (105, 106, 104, 105), (110, 111, 109, 110), FLAT])
    res = run_backtest(df, sig(8, {3: 1, 4: 1}), NO_COST, RISK)
    (t,) = res.trades
    assert t.side == 1
    assert t.entry_price == 100 and t.exit_price == 110
    assert t.qty == pytest.approx(25)
    assert t.pnl == pytest.approx(250)
    assert t.r_multiple == pytest.approx(2.5)
    assert t.exit_reason == "signal" and t.bars_held == 2
    assert res.equity.iloc[-1] == pytest.approx(10_250)


def test_commission_charged_on_both_sides():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (105, 106, 104, 105), (110, 111, 109, 110), FLAT])
    res = run_backtest(df, sig(8, {3: 1, 4: 1}), CostModel(fee_bps=10, slippage_bps=0), RISK)
    # 250 gross - 0.1% * (25*100 + 25*110)
    assert res.trades[0].pnl == pytest.approx(250 - 2.5 - 2.75)


def test_slippage_is_adverse_on_entry_and_exit():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (105, 106, 104, 105), (110, 111, 109, 110), FLAT])
    res = run_backtest(df, sig(8, {3: 1, 4: 1}), CostModel(fee_bps=0, slippage_bps=10), RISK)
    t = res.trades[0]
    assert t.entry_price == pytest.approx(100.1)
    assert t.exit_price == pytest.approx(109.89)


def test_intrabar_stop_fills_at_stop():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (99, 100, 95, 97), FLAT, FLAT])
    res = run_backtest(df, sig(8, {3: 1, 4: 1, 5: 1}), NO_COST, RISK)
    t = res.trades[0]
    assert t.exit_reason == "stop" and t.exit_price == 96
    assert t.r_multiple == pytest.approx(-1)


def test_gap_through_stop_fills_at_open_not_stop():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (90, 91, 89, 90), FLAT, FLAT])
    res = run_backtest(df, sig(8, {3: 1, 4: 1, 5: 1}), NO_COST, RISK)
    t = res.trades[0]
    assert t.exit_price == 90
    assert t.pnl == pytest.approx(-250)


def test_no_reentry_after_stop_until_signal_changes():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (99, 100, 95, 97)] + [FLAT] * 6)
    long_through = {i: 1 for i in range(3, 9)}
    res = run_backtest(df, sig(12, long_through), NO_COST, RISK)
    assert len(res.trades) == 1

    flip = {**long_through, 8: 0, 9: 1}
    res = run_backtest(df, sig(12, flip), NO_COST, RISK)
    assert len(res.trades) == 2
    assert pd.Timestamp(res.trades[1].entry_time) == df["datetime"].iloc[10]


def test_short_profits_when_price_falls():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (95, 96, 94, 95), (90, 91, 89, 90), FLAT])
    res = run_backtest(df, sig(8, {3: -1, 4: -1}), NO_COST, RISK)
    t = res.trades[0]
    assert t.side == -1 and t.pnl == pytest.approx(25 * 10)


def test_short_stop_above_entry():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (101, 105, 100, 104), FLAT, FLAT])
    res = run_backtest(df, sig(8, {3: -1, 4: -1, 5: -1}), NO_COST, RISK)
    assert res.trades[0].exit_price == 104 and res.trades[0].exit_reason == "stop"


def test_open_position_closed_at_end():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (102, 103, 101, 102)])
    res = run_backtest(df, sig(6, {3: 1, 4: 1, 5: 1}), NO_COST, RISK)
    t = res.trades[0]
    assert t.exit_reason == "end" and t.exit_price == 102
    assert res.equity.iloc[-1] == pytest.approx(10_050)


def test_open_position_reported_when_not_closed_at_end():
    df = bars([FLAT] * 4 + [(100, 101, 99, 100), (102, 103, 101, 102)])
    res = run_backtest(df, sig(6, {3: 1, 4: 1, 5: 1}), NO_COST, RISK, close_at_end=False)
    assert res.trades == []
    pos = res.open_position
    assert pos["side"] == 1 and pos["entry_price"] == 100 and pos["stop"] == 96
    assert pos["unrealized_pnl"] == pytest.approx(50)
    assert res.equity.iloc[-1] == pytest.approx(10_050)


def test_signal_on_last_bar_is_never_filled():
    df = bars([FLAT] * 6)
    res = run_backtest(df, sig(6, {5: 1}), NO_COST, RISK)
    assert res.trades == []


def test_leverage_cap_limits_size():
    # 1% risk over a tiny stop would want 2,500 units (250k notional); capped at 1x equity = 100 units
    tight = [(100, 100.01, 99.99, 100)] * 5 + [(100, 100.01, 99.99, 100)] * 2
    df = bars(tight)
    res = run_backtest(df, sig(7, {3: 1, 4: 1}), NO_COST, RISK)
    assert res.trades[0].qty == pytest.approx(100)


def test_trailing_stop_ratchets_up():
    # Wilder ATR(3): bars 5 and 6 have TR 11, so ATR goes 2 -> 5 -> 7.
    # After bar 6 the trail is 120 - 2*7 = 106 (the fixed stop was 96).
    # Bar 7 opens at 105, below 106, so it exits at the open: +5 * 25 units.
    rows = [FLAT] * 4 + [(100, 101, 99, 100), (110, 111, 109, 110), (120, 121, 119, 120), (105, 106, 104, 105)]
    signals = sig(8, {i: 1 for i in range(3, 8)})
    trail = RiskModel(**{**RISK.__dict__, "trailing_stop": True})
    t = run_backtest(bars(rows), signals, NO_COST, trail).trades[0]
    assert t.exit_reason == "stop" and t.exit_price == 105 and t.pnl == pytest.approx(125)

    fixed = run_backtest(bars(rows), signals, NO_COST, RISK).trades[0]
    assert fixed.exit_reason == "end"


def test_window_start_uses_prior_bars_only_as_warmup():
    df = bars([FLAT] * 10)
    res = run_backtest(df, sig(10, {}), NO_COST, RISK, start=4)
    assert len(res.equity) == 6
    assert res.equity.index[0] == df["datetime"].iloc[4]


def test_metrics_max_drawdown_and_profit_factor():
    eq = pd.Series([100.0, 120.0, 90.0, 130.0])
    m = compute_metrics(eq, [], periods_per_year=252)
    assert m["max_drawdown"] == pytest.approx(-0.25)
    assert m["total_return"] == pytest.approx(0.30)
    assert m["n_trades"] == 0 and m["profit_factor"] == 0
