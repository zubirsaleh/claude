"""
Event-driven bar backtester.

Execution rules (chosen to avoid the usual ways backtests lie):
  * The signal is read at bar i's close and filled at bar i+1's open.
  * Every fill pays slippage (adverse price) and commission (bps of notional).
  * Size = risk_per_trade * equity / stop distance, capped by max_leverage.
  * The protective stop is ATR-based and checked intrabar against high/low;
    if price gaps through the stop, the fill is the open, not the stop.
  * After a stop-out the strategy is not re-entered on the same side until
    its signal changes, so a still-"long" signal can't churn stop after stop.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from trading.strategies import atr as atr_indicator


@dataclass
class CostModel:
    fee_bps: float = 5.0        # commission per side, basis points of notional
    slippage_bps: float = 2.0   # adverse fill vs. quoted price, per side (covers spread)


@dataclass
class RiskModel:
    risk_per_trade: float = 0.01
    stop_atr_mult: float = 2.0
    atr_period: int = 14
    max_leverage: float = 1.0
    trailing_stop: bool = False


@dataclass
class Trade:
    side: int
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    qty: float
    pnl: float
    return_pct: float     # pnl / equity at entry
    r_multiple: float     # pnl / initial risk
    bars_held: int
    exit_reason: str


@dataclass
class BacktestResult:
    equity: pd.Series
    trades: list[Trade]
    metrics: dict
    exposure: pd.Series = field(repr=False, default=None)
    open_position: dict | None = None

    def trades_frame(self) -> pd.DataFrame:
        return pd.DataFrame([asdict(t) for t in self.trades])


def bars_per_year(times: pd.Series) -> float:
    """Infer annualisation from the data itself (handles 24/7 crypto vs. 24/5 FX vs. sessions)."""
    t = pd.to_datetime(times)
    span_days = (t.iloc[-1] - t.iloc[0]).total_seconds() / 86400 if len(t) > 1 else 0
    if span_days <= 0:
        return 252.0
    return (len(t) - 1) / (span_days / 365.25)


def compute_metrics(equity: pd.Series, trades: list[Trade], periods_per_year: float,
                    exposure: float | None = None) -> dict:
    eq = equity.astype(float)
    rets = eq.pct_change().dropna()
    total = eq.iloc[-1] / eq.iloc[0] - 1 if len(eq) else 0.0
    years = len(rets) / periods_per_year if periods_per_year else 0
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1 if years > 0 and eq.iloc[-1] > 0 else float("nan")
    sd = rets.std(ddof=1)
    sharpe = rets.mean() / sd * math.sqrt(periods_per_year) if len(rets) > 1 and sd > 0 else 0.0
    downside = np.sqrt((np.minimum(rets, 0) ** 2).mean()) if len(rets) else 0
    sortino = rets.mean() / downside * math.sqrt(periods_per_year) if downside > 0 else 0.0
    dd = eq / eq.cummax() - 1
    pnls = np.array([t.pnl for t in trades])
    wins, losses = pnls[pnls > 0], pnls[pnls < 0]
    pf = wins.sum() / -losses.sum() if len(losses) else (float("inf") if len(wins) else 0.0)
    return {
        "total_return": float(total),
        "cagr": float(cagr),
        "sharpe": float(sharpe),
        "sortino": float(sortino),
        "max_drawdown": float(dd.min()) if len(dd) else 0.0,
        "n_trades": len(trades),
        "win_rate": float(len(wins) / len(trades)) if trades else 0.0,
        "profit_factor": float(pf),
        "expectancy_r": float(np.mean([t.r_multiple for t in trades])) if trades else 0.0,
        "avg_trade_return": float(np.mean([t.return_pct for t in trades])) if trades else 0.0,
        "avg_bars_held": float(np.mean([t.bars_held for t in trades])) if trades else 0.0,
        "exposure": float(exposure) if exposure is not None else float("nan"),
        "bars": len(eq),
    }


def run_backtest(
    df: pd.DataFrame,
    signals: pd.Series,
    cost: CostModel | None = None,
    risk: RiskModel | None = None,
    initial_equity: float = 10_000.0,
    start: int = 0,
    end: int | None = None,
    periods_per_year: float | None = None,
    close_at_end: bool = True,
) -> BacktestResult:
    """
    Backtest `signals` (desired position at each bar close) over bars [start, end).

    Bars before `start` are only used as indicator warm-up. By default any open
    position is closed at the last bar's close so results are fully realised;
    paper trading passes close_at_end=False and reads `open_position` instead.
    """
    cost = cost or CostModel()
    risk = risk or RiskModel()
    end = len(df) if end is None else min(end, len(df))
    if end - start < 2:
        raise ValueError("Need at least 2 bars to backtest")

    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    times = df["datetime"].astype(str).to_numpy() if "datetime" in df else np.arange(len(df)).astype(str)
    sig = signals.reindex(df.index).fillna(0).to_numpy(int)
    a = atr_indicator(df, risk.atr_period).to_numpy(float)
    fee = cost.fee_bps / 1e4
    slip = cost.slippage_bps / 1e4

    cash = initial_equity
    qty = 0.0
    side = 0
    stop = entry_px = entry_equity = init_risk = 0.0
    entry_i = 0
    blocked_side = 0
    trades: list[Trade] = []
    equity = np.empty(end - start)
    in_mkt = np.zeros(end - start, dtype=bool)

    def fill_price(px: float, buy: bool) -> float:
        return px * (1 + slip) if buy else px * (1 - slip)

    def close_position(i: int, px: float, reason: str) -> None:
        nonlocal cash, qty, side
        fp = fill_price(px, buy=side < 0)
        cash += qty * fp - abs(qty * fp) * fee
        pnl = cash - entry_equity
        trades.append(Trade(
            side=side, entry_time=times[entry_i], exit_time=times[i],
            entry_price=entry_px, exit_price=fp, qty=abs(qty), pnl=pnl,
            return_pct=pnl / entry_equity, r_multiple=pnl / init_risk if init_risk else 0.0,
            bars_held=i - entry_i, exit_reason=reason,
        ))
        qty, side = 0.0, 0

    for i in range(start, end):
        # 1) act on the previous bar's signal at this bar's open
        if i > start:
            target = sig[i - 1]
            if blocked_side and target != blocked_side:
                blocked_side = 0
            if side != 0 and target != side:
                close_position(i, o[i], "signal")
            if side == 0 and target != 0 and target != blocked_side and np.isfinite(a[i - 1]) and a[i - 1] > 0:
                equity_now = cash
                stop_dist = risk.stop_atr_mult * a[i - 1]
                fp = fill_price(o[i], buy=target > 0)
                size = risk.risk_per_trade * equity_now / stop_dist
                size = min(size, risk.max_leverage * equity_now / fp)
                if size > 0:
                    side = int(target)
                    qty = side * size
                    cash -= qty * fp + abs(qty * fp) * fee
                    entry_px, entry_equity, entry_i = fp, equity_now, i
                    stop = o[i] - side * stop_dist
                    init_risk = size * stop_dist

        # 2) intrabar stop
        if side == 1 and l[i] <= stop:
            close_position(i, min(o[i], stop), "stop")
            blocked_side = 1
        elif side == -1 and h[i] >= stop:
            close_position(i, max(o[i], stop), "stop")
            blocked_side = -1

        # 3) trail the stop using information known at this close
        if side != 0 and risk.trailing_stop and np.isfinite(a[i]):
            trail = c[i] - side * risk.stop_atr_mult * a[i]
            stop = max(stop, trail) if side == 1 else min(stop, trail)

        equity[i - start] = cash + qty * c[i]
        in_mkt[i - start] = side != 0

    open_position = None
    if side != 0 and close_at_end:
        close_position(end - 1, c[end - 1], "end")
        equity[-1] = cash
    elif side != 0:
        open_position = {
            "side": side, "entry_time": times[entry_i], "entry_price": entry_px, "qty": abs(qty),
            "stop": stop, "mark_price": c[end - 1],
            "unrealized_pnl": cash + qty * c[end - 1] - entry_equity,
        }

    idx = df["datetime"].iloc[start:end] if "datetime" in df else df.index[start:end]
    eq = pd.Series(equity, index=pd.Index(idx, name="datetime"), name="equity")
    if periods_per_year:
        ppy = periods_per_year
    else:
        ppy = bars_per_year(df["datetime"]) if "datetime" in df else 252.0
    metrics = compute_metrics(eq, trades, ppy, exposure=in_mkt.mean())
    return BacktestResult(equity=eq, trades=trades, metrics=metrics,
                          exposure=pd.Series(in_mkt, index=eq.index), open_position=open_position)
