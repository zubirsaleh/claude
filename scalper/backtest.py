"""Bar-level backtester for the XAUUSD 1M strategies.

Conventions (chosen to be pessimistic):
- Stored bars are treated as BID prices. Buys fill at ask = bid + spread; shorts are
  stopped out when ask (bid high + spread) reaches the stop.
- A signal on bar t is acted on at bar t+1's open, plus slippage.
- Both stop and target touched in one bar => stop. A gap through the stop fills at the open.
- Flat before the daily rollover/weekend, before any gap in the data, and at the period end.
- Every trade must pass the live RiskEngine (USD 400 cap, daily stop, streak pause,
  trades/day cap, 15% drawdown kill switch) with the same fixed 0.4 lot.
"""
from __future__ import annotations

import math
import random
import tempfile
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from statistics import NormalDist

import numpy as np
import pandas as pd

from scalper import sessions
from scalper.regime import classify
from scalper.risk import MarketSnapshot, OrderRequest, RiskEngine
from scalper.settings import LIMITS, RiskLimits
from scalper.strategies import STRATEGIES

ONE_MIN = timedelta(minutes=1)
NO_ENTRY = {sessions.Session.ROLLOVER, sessions.Session.CLOSED}

PARAM_GRIDS: dict[str, list[dict]] = {
    "asian_range_breakout": [{"stop_atr": s, "buffer_atr": b}
                             for s in (1.5, 2.0, 2.5) for b in (0.05, 0.1, 0.2)],
    "open_momentum": [{"move_atr": m, "min_er": e}
                      for m in (1.0, 1.5, 2.0) for e in (0.3, 0.4, 0.5)],
    "vwap_reversion": [{"dev_sd": d, "stop_atr": s}
                       for d in (1.5, 2.0, 2.5) for s in (1.0, 1.5, 2.0)],
    "liquidity_sweep": [{"poke_atr": p, "stop_atr": s}
                        for p in (0.05, 0.1, 0.2) for s in (0.2, 0.3, 0.5)],
    "ema_pullback": [{"stop_atr": s} for s in (0.3, 0.5, 0.8)],
}


@dataclass(frozen=True)
class CostModel:
    spread: float = 0.35      # assumption: TradingView bars carry no spread
    slippage: float = 0.10    # per market fill (entries, stops, time/forced exits)
    multiplier: float = 1.0

    @property
    def spr(self) -> float:
        return self.spread * self.multiplier

    @property
    def slip(self) -> float:
        return self.slippage * self.multiplier


@dataclass
class Trade:
    strategy: str
    side: int
    signal_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry: float
    stop: float
    tp: float
    exit_time: pd.Timestamp | None = None
    exit: float | None = None
    reason: str = ""
    pnl: float = 0.0
    cost: float = 0.0
    risk_usd: float = 0.0
    session: str = ""

    @property
    def r(self) -> float:
        return self.pnl / self.risk_usd if self.risk_usd else 0.0


@dataclass
class Result:
    trades: list[Trade]
    rejected: dict[str, int] = field(default_factory=dict)
    killed_at: pd.Timestamp | None = None

    def frame(self) -> pd.DataFrame:
        if not self.trades:
            return pd.DataFrame(columns=["entry_time", "exit_time", "side", "pnl", "r", "cost",
                                         "risk_usd", "reason", "session"])
        return pd.DataFrame([{**t.__dict__, "r": t.r} for t in self.trades])


def signals(f: pd.DataFrame, regimes: pd.Series, name: str, params: dict | None = None) -> pd.DataFrame:
    spec = STRATEGIES[name]
    allowed = regimes.isin(spec.regimes) & f["entries_ok"] & f["atr"].notna()
    return spec.fn(f, allowed, **(params or {}))


def _flat_after(f: pd.DataFrame) -> np.ndarray:
    """True where a position must be closed at this bar's close."""
    times = f.index
    gap = np.ones(len(f), dtype=bool)
    if len(f) > 1:
        gap[:-1] = (times[1:] - times[:-1]) != pd.Timedelta(minutes=1)
    closing = np.array([sessions.session_at((t + ONE_MIN).to_pydatetime()) in NO_ENTRY
                        for t in times])
    return gap | closing


def simulate(f: pd.DataFrame, sig: pd.DataFrame, name: str = "", costs: CostModel = CostModel(),
             limits: RiskLimits = LIMITS, max_hold: int = 60,
             start: int = 0, end: int | None = None,
             flat_after: np.ndarray | None = None, gate_spread: float = 0.35) -> Result:
    end = len(f) if end is None else end
    o, h, l, c = (f[k].to_numpy() for k in ("open", "high", "low", "close"))
    side_a, stop_a, tp_a = (sig[k].to_numpy() for k in ("side", "stop", "tp"))
    times = f.index
    flat = _flat_after(f) if flat_after is None else flat_after
    flat = flat.copy()
    flat[end - 1] = True
    units = limits.units
    spr, slip = costs.spr, costs.slip

    tmp = tempfile.TemporaryDirectory()
    risk = RiskEngine(Path(tmp.name) / "risk.json", limits)
    equity = limits.account_size_usd
    trades: list[Trade] = []
    rejected: dict[str, int] = {}
    pos: Trade | None = None
    pending: tuple[int, float, float, pd.Timestamp] | None = None
    held = 0
    killed_at = None

    def reject(reason: str) -> None:
        key = reason.split(":")[0].split("(")[0].strip()
        rejected[key] = rejected.get(key, 0) + 1

    def close(t: Trade, i: int, px: float, reason: str) -> None:
        nonlocal equity, killed_at
        t.exit_time, t.exit, t.reason = times[i], px, reason
        t.pnl = round((px - t.entry) * t.side * units, 2)
        equity += t.pnl
        trades.append(t)
        exit_close = (times[i] + ONE_MIN).to_pydatetime()
        risk.record_trade_closed(t.pnl, exit_close)
        risk.update_equity(equity, exit_close)
        if risk.state.kill_switch and killed_at is None:
            killed_at = times[i]

    for i in range(start, end):
        if pending is not None:
            s, stp, tp, sig_t = pending
            pending = None
            entry = o[i] + spr + slip if s > 0 else o[i] - slip
            if (entry - stp) * s <= 0:
                reject("gapped beyond stop at fill")
            elif abs(entry - stp) * units > limits.max_risk_per_trade_usd:
                reject("risk at fill over cap")
            else:
                pos = Trade(name, s, sig_t, times[i], entry, stp, tp,
                            risk_usd=abs(entry - stp) * units,
                            session=f["session"].iloc[i])
                pos.cost = units * (spr + 2 * slip)
                held = 0
                risk.record_order_placed()

        if pos is not None:
            held += 1
            if pos.side > 0:
                if o[i] <= pos.stop:
                    close(pos, i, o[i] - slip, "stop (gap)")
                elif l[i] <= pos.stop:
                    close(pos, i, pos.stop - slip, "stop")
                elif h[i] >= pos.tp:
                    close(pos, i, max(pos.tp, o[i]), "target")
                    pos.cost -= units * slip
            else:
                ask_o, ask_h, ask_l = o[i] + spr, h[i] + spr, l[i] + spr
                if ask_o >= pos.stop:
                    close(pos, i, ask_o + slip, "stop (gap)")
                elif ask_h >= pos.stop:
                    close(pos, i, pos.stop + slip, "stop")
                elif ask_l <= pos.tp:
                    close(pos, i, min(pos.tp, ask_o), "target")
                    pos.cost -= units * slip
            if pos is not None and pos.exit_time is not None:
                pos = None
            elif pos is not None and (held >= max_hold or flat[i]):
                px = c[i] - slip if pos.side > 0 else c[i] + spr + slip
                close(pos, i, px, "time" if held >= max_hold else "forced flat")
                pos = None

        s = int(side_a[i])
        if s == 0 or pos is not None or pending is not None or flat[i] or killed_at is not None:
            continue
        now = (times[i] + ONE_MIN).to_pydatetime()
        order = OrderRequest("BUY" if s > 0 else "SELL", units, float(stop_a[i]), float(tp_a[i]))
        # The gate sees the assumed observed spread; cost stress only changes fills.
        mkt = MarketSnapshot(bid=c[i], ask=c[i] + gate_spread, quote_time=now,
                             equity=equity, open_positions=0)
        d = risk.check_order(order, mkt, now)
        if d.allowed:
            pending = (s, float(stop_a[i]), float(tp_a[i]), times[i])
        else:
            for r in d.reasons:
                reject(r)

    tmp.cleanup()
    return Result(trades, rejected, killed_at)


def metrics(trades: pd.DataFrame, limits: RiskLimits = LIMITS) -> dict:
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    pnl = trades["pnl"].astype(float)
    wins, losses = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    eq = limits.account_size_usd + pnl.cumsum()
    peak = np.maximum.accumulate(np.concatenate([[limits.account_size_usd], eq.to_numpy()]))[1:]
    dd = ((peak - eq) / peak).max()
    daily = pnl.groupby(pd.to_datetime(trades["exit_time"]).dt.date).sum()
    sharpe = (daily.mean() / daily.std() * math.sqrt(252)) if len(daily) > 1 and daily.std() > 0 else float("nan")
    return {
        "trades": n,
        "net_usd": round(float(pnl.sum()), 2),
        "expectancy_usd": round(float(pnl.mean()), 2),
        "expectancy_r": round(float(trades["r"].mean()), 3),
        "win_rate": round(float((pnl > 0).mean()), 3),
        "profit_factor": round(float(wins / losses), 2) if losses > 0 else float("inf"),
        "max_dd_pct": round(float(dd * 100), 2),
        "sharpe_daily_ann": round(float(sharpe), 2),
        "cost_usd_per_trade": round(float(trades["cost"].mean()), 2),
        "days": int(len(daily)),
    }


def random_benchmark(f: pd.DataFrame, regimes: pd.Series, name: str, strat: pd.DataFrame,
                     runs: int = 100, seed: int = 0, costs: CostModel = CostModel(),
                     max_hold: int = 60) -> list[float]:
    """Expectancy per trade of random entries with the strategy's own trade count, stop
    distances, reward:risk, regime gate and sessions. Returns one value per run."""
    if strat.empty:
        return []
    spec = STRATEGIES[name]
    eligible = np.where((regimes.isin(spec.regimes) & f["entries_ok"] & f["atr"].notna()).to_numpy())[0]
    stops = (strat["entry"] - strat["stop"]).abs().to_numpy()
    rr = ((strat["tp"] - strat["entry"]).abs() / (strat["entry"] - strat["stop"]).abs()).to_numpy()
    flat = _flat_after(f)
    rng = random.Random(seed)
    out = []
    for _ in range(runs):
        side = np.zeros(len(f), dtype=int)
        stop = np.full(len(f), np.nan)
        tp = np.full(len(f), np.nan)
        for i in rng.sample(list(eligible), min(len(eligible), len(strat) * 3)):
            k = rng.randrange(len(stops))
            s = rng.choice((1, -1))
            px = f["close"].iat[i]
            side[i], stop[i], tp[i] = s, px - s * stops[k], px + s * stops[k] * rr[k]
        sig = pd.DataFrame({"side": side, "stop": stop, "tp": tp}, index=f.index)
        res = simulate(f, sig, name, costs, max_hold=max_hold, flat_after=flat)
        tr = res.frame().head(len(strat))
        out.append(float(tr["pnl"].mean()) if len(tr) else 0.0)
    return out


def walk_forward(f: pd.DataFrame, regimes: pd.Series, name: str, train_days: int, test_days: int,
                 costs: CostModel = CostModel(), min_train_trades: int = 10,
                 grid: list[dict] | None = None) -> tuple[pd.DataFrame, list[dict]]:
    """Choose params on each train window by net expectancy, trade them on the next unseen
    test window, roll forward by test_days. Returns OOS trades and per-fold choices."""
    grid = grid or PARAM_GRIDS[name]
    days = sorted(f["tday"].unique())
    day_of = f["tday"].to_numpy()
    flat = _flat_after(f)
    sigs = [signals(f, regimes, name, p) for p in grid]
    oos, folds = [], []
    k = 0
    while k + train_days + test_days <= len(days):
        train = set(days[k:k + train_days])
        test = set(days[k + train_days:k + train_days + test_days])
        tr_idx = np.where(np.isin(day_of, list(train)))[0]
        te_idx = np.where(np.isin(day_of, list(test)))[0]
        best, best_score = None, -math.inf
        for p, sig in zip(grid, sigs):
            res = simulate(f, sig, name, costs, start=tr_idx[0], end=tr_idx[-1] + 1, flat_after=flat)
            fr = res.frame()
            if len(fr) >= min_train_trades and fr["pnl"].mean() > best_score:
                best, best_score = p, float(fr["pnl"].mean())
        fold = {"train": (min(train), max(train)), "test": (min(test), max(test)),
                "params": best, "train_expectancy": None if best is None else round(best_score, 2)}
        if best is not None:
            sig = sigs[grid.index(best)]
            res = simulate(f, sig, name, costs, start=te_idx[0], end=te_idx[-1] + 1, flat_after=flat)
            fr = res.frame()
            fold["test_trades"] = len(fr)
            oos.append(fr)
        folds.append(fold)
        k += test_days
    trades = pd.concat(oos, ignore_index=True) if oos else Result([]).frame()
    return trades, folds


def deflated_sharpe(returns: np.ndarray, n_trials: int, trial_sr_var: float | None = None) -> float:
    """Probability the per-trade Sharpe beats the best Sharpe expected from n_trials of luck
    (Bailey & Lopez de Prado). Returns NaN with fewer than 30 returns."""
    r = np.asarray(returns, dtype=float)
    t = len(r)
    if t < 30 or r.std(ddof=1) == 0:
        return float("nan")
    sr = r.mean() / r.std(ddof=1)
    skew = float(((r - r.mean()) ** 3).mean() / r.std() ** 3)
    kurt = float(((r - r.mean()) ** 4).mean() / r.std() ** 4)
    nd = NormalDist()
    var = trial_sr_var if trial_sr_var is not None else 1.0 / t
    if n_trials > 1:
        g = 0.5772156649
        sr0 = math.sqrt(var) * ((1 - g) * nd.inv_cdf(1 - 1 / n_trials)
                                + g * nd.inv_cdf(1 - 1 / (n_trials * math.e)))
    else:
        sr0 = 0.0
    denom = math.sqrt(max(1e-12, 1 - skew * sr + (kurt - 1) / 4 * sr ** 2))
    return nd.cdf((sr - sr0) * math.sqrt(t - 1) / denom)


def verdict(oos: dict, cost15: dict, random_pct: float, dsr: float, min_trades: int = 300) -> str:
    if oos.get("trades", 0) < min_trades:
        return f"INSUFFICIENT DATA ({oos.get('trades', 0)}/{min_trades} OOS trades)"
    if cost15.get("expectancy_usd", -1) <= 0:
        return "REJECT: negative after 1.5x costs"
    if not random_pct >= 95:
        return "REJECT: does not beat random entries (95th pct)"
    if not dsr >= 0.95:
        return "REJECT: deflated Sharpe < 0.95"
    return "CANDIDATE for paper trading"


def prepare(bars: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    from scalper.features import build_features
    f = build_features(bars)
    return f, classify(f)
