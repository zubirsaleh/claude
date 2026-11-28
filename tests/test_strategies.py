import numpy as np
import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading.strategies import STRATEGIES, atr, get_strategy, rsi


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_signals_have_no_lookahead(name, ohlcv):
    """A signal at bar k must not change when future bars are appended."""
    spec = STRATEGIES[name]
    for params in spec.combos()[:: max(1, len(spec.combos()) // 4)]:
        full = spec.signals(ohlcv, **params)
        for k in (300, 700, 1100):
            part = spec.signals(ohlcv.iloc[:k].copy(), **params)
            pd.testing.assert_series_equal(part, full.iloc[:k], check_names=False)


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_signals_are_valid_positions(name, ohlcv):
    s = STRATEGIES[name].signals(ohlcv)
    assert set(np.unique(s)) <= {-1, 0, 1}
    assert len(s) == len(ohlcv)


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_long_only_flag(name, ohlcv):
    assert STRATEGIES[name].signals(ohlcv, allow_short=False).min() >= 0


def test_trend_goes_long_in_uptrend():
    up = make_ohlcv(n=600, drift=0.003, vol=0.002)
    s = get_strategy("trend").signals(up, adx_min=0)
    assert (s.iloc[-100:] == 1).all()


def test_rsi_extremes():
    rising = pd.Series(np.arange(1, 60, dtype=float))
    assert rsi(rising, 14).iloc[-1] == pytest.approx(100)
    assert rsi(rising[::-1].reset_index(drop=True), 14).iloc[-1] == pytest.approx(0)


def test_atr_constant_range():
    df = pd.DataFrame({"open": 100.0, "high": [101.0] * 30, "low": [99.0] * 30, "close": 100.0})
    assert atr(df, 14).iloc[-1] == pytest.approx(2)


def test_strategy_aliases():
    assert get_strategy("mean-reversion").name == "meanrev"
    assert get_strategy("Donchian").name == "breakout"
    with pytest.raises(KeyError):
        get_strategy("martingale")
