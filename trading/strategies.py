"""
Strategy library: four families, each a pure function of OHLCV + params.

A strategy returns the *desired position* decided at each bar's close:
+1 long, -1 short, 0 flat. The backtester acts on it at the next bar's open,
so a strategy may use the current bar's close without lookahead.

Indicators are implemented here in plain pandas (Wilder smoothing where the
textbook definition uses it) so every signal is causal and unit-testable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from typing import Callable

import numpy as np
import pandas as pd


# ── Indicators ────────────────────────────────────────────────────────────────

def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    return pd.concat(
        [df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1
    ).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return wilder(true_range(df), n)


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = wilder(delta.clip(lower=0), n)
    loss = wilder(-delta.clip(upper=0), n)
    rs = gain / loss.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0).where(gain.notna())


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = close.rolling(n).mean()
    sd = close.rolling(n).std(ddof=0)
    return mid - k * sd, mid, mid + k * sd


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = wilder(true_range(df), n)
    plus_di = 100 * wilder(plus_dm, n) / tr
    minus_di = 100 * wilder(minus_dm, n) / tr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return wilder(dx, n)


def roc(close: pd.Series, n: int) -> pd.Series:
    return 100 * (close / close.shift(n) - 1)


# ── Strategies ────────────────────────────────────────────────────────────────

def _no_short(sig: pd.Series, allow_short: bool) -> pd.Series:
    return sig if allow_short else sig.clip(lower=0)


def ema_trend(df: pd.DataFrame, fast: int = 20, slow: int = 100, adx_min: float = 20,
              allow_short: bool = True) -> pd.Series:
    """Trend following: EMA fast/slow regime, only when ADX shows a trend."""
    f, s = ema(df["close"], fast), ema(df["close"], slow)
    trending = adx(df) > adx_min if adx_min > 0 else pd.Series(True, index=df.index)
    sig = pd.Series(0, index=df.index)
    sig[(f > s) & trending] = 1
    sig[(f < s) & trending] = -1
    return _no_short(sig, allow_short)


def breakout(df: pd.DataFrame, lookback: int = 20, exit_lookback: int = 10, buffer_atr: float = 0.0,
             allow_short: bool = True) -> pd.Series:
    """Donchian breakout: enter beyond the prior N-bar extreme, exit on the opposite M-bar extreme."""
    upper = df["high"].rolling(lookback).max().shift(1)
    lower = df["low"].rolling(lookback).min().shift(1)
    exit_lo = df["low"].rolling(exit_lookback).min().shift(1)
    exit_hi = df["high"].rolling(exit_lookback).max().shift(1)
    buf = buffer_atr * atr(df)
    close = df["close"].to_numpy()
    long_in = (df["close"] > upper + buf).to_numpy()
    short_in = (df["close"] < lower - buf).to_numpy()
    long_out = (df["close"] < exit_lo).to_numpy()
    short_out = (df["close"] > exit_hi).to_numpy()

    pos, out = 0, np.zeros(len(close), dtype=int)
    for i in range(len(close)):
        if pos == 1 and long_out[i]:
            pos = 0
        elif pos == -1 and short_out[i]:
            pos = 0
        if long_in[i]:
            pos = 1
        elif short_in[i] and allow_short:
            pos = -1
        out[i] = pos
    return pd.Series(out, index=df.index)


def mean_reversion(df: pd.DataFrame, bb_len: int = 20, bb_std: float = 2.0, rsi_len: int = 14,
                   rsi_low: float = 30, allow_short: bool = True) -> pd.Series:
    """Fade closes outside the Bollinger band when RSI confirms; exit at the mid band."""
    lo, mid, hi = bollinger(df["close"], bb_len, bb_std)
    r = rsi(df["close"], rsi_len)
    c = df["close"]
    long_in = ((c < lo) & (r < rsi_low)).to_numpy()
    short_in = ((c > hi) & (r > 100 - rsi_low)).to_numpy()
    long_out = (c >= mid).to_numpy()
    short_out = (c <= mid).to_numpy()

    pos, out = 0, np.zeros(len(c), dtype=int)
    for i in range(len(c)):
        if pos == 1 and long_out[i]:
            pos = 0
        elif pos == -1 and short_out[i]:
            pos = 0
        if pos == 0:
            if long_in[i]:
                pos = 1
            elif short_in[i] and allow_short:
                pos = -1
        out[i] = pos
    return pd.Series(out, index=df.index)


def momentum(df: pd.DataFrame, roc_period: int = 20, threshold: float = 1.0,
             allow_short: bool = True) -> pd.Series:
    """Rate-of-change momentum: long above +threshold %, short below -threshold %."""
    r = roc(df["close"], roc_period)
    sig = pd.Series(0, index=df.index)
    sig[r > threshold] = 1
    sig[r < -threshold] = -1
    return _no_short(sig, allow_short)


# ── Registry ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class StrategySpec:
    name: str
    family: str
    fn: Callable[..., pd.Series]
    defaults: dict
    grid: dict[str, list]
    description: str
    risk: dict = field(default_factory=dict)

    def signals(self, df: pd.DataFrame, **params) -> pd.Series:
        return self.fn(df, **{**self.defaults, **params})

    def combos(self) -> list[dict]:
        keys = list(self.grid)
        return [dict(zip(keys, vals)) for vals in product(*(self.grid[k] for k in keys))]


# Grids are deliberately small: every extra combination raises the odds that
# the "best" result is luck (see the deflated Sharpe check in validation.py).
STRATEGIES: dict[str, StrategySpec] = {
    "trend": StrategySpec(
        name="trend", family="Trend Following", fn=ema_trend,
        defaults={"fast": 20, "slow": 100, "adx_min": 20},
        grid={"fast": [10, 20, 30], "slow": [50, 100, 200], "adx_min": [0, 20, 25]},
        description="EMA fast/slow crossover with ADX trend filter",
    ),
    "breakout": StrategySpec(
        name="breakout", family="Breakout", fn=breakout,
        defaults={"lookback": 20, "exit_lookback": 10, "buffer_atr": 0.0},
        grid={"lookback": [20, 40, 55], "exit_lookback": [10, 20], "buffer_atr": [0.0, 0.25, 0.5]},
        description="Donchian channel breakout with ATR buffer",
    ),
    "meanrev": StrategySpec(
        name="meanrev", family="Mean Reversion", fn=mean_reversion,
        defaults={"bb_len": 20, "bb_std": 2.0, "rsi_len": 14, "rsi_low": 30},
        grid={"bb_std": [2.0, 2.5], "rsi_len": [7, 14], "rsi_low": [25, 30, 35]},
        description="Bollinger band fade confirmed by RSI, exit at mid band",
    ),
    "momentum": StrategySpec(
        name="momentum", family="Momentum", fn=momentum,
        defaults={"roc_period": 20, "threshold": 1.0},
        grid={"roc_period": [10, 20, 40], "threshold": [0.5, 1.0, 2.0]},
        description="Rate-of-change momentum with ATR trailing stop",
        risk={"trailing_stop": True},
    ),
}


def get_strategy(name: str) -> StrategySpec:
    key = name.lower().replace("-", "").replace("_", "")
    aliases = {"meanreversion": "meanrev", "mr": "meanrev", "trendfollowing": "trend", "ema": "trend",
               "mom": "momentum", "donchian": "breakout"}
    key = aliases.get(key, key)
    if key not in STRATEGIES:
        raise KeyError(f"Unknown strategy '{name}'. Choose from: {', '.join(STRATEGIES)}")
    return STRATEGIES[key]
