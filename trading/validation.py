"""
Validation: the part that decides whether a backtest result is believable.

  optimize        grid search on in-sample data only
  walk_forward    rolling re-optimise / test; only test windows are reported
  monte_carlo     bootstrap the trade list to see the luck-adjusted range
  deflated_sharpe Bailey & Lopez de Prado: penalise Sharpe for #trials tried
  gate            turns all of the above into PASSED / REVIEW / FAILED steps
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import NormalDist

import numpy as np
import pandas as pd

from trading.backtest import (BacktestResult, CostModel, RiskModel, bars_per_year, compute_metrics,
                              run_backtest)
from trading.strategies import StrategySpec

_N = NormalDist()
EULER_GAMMA = 0.5772156649015329


@dataclass
class GateConfig:
    min_is_trades: int = 30
    min_oos_trades: int = 10
    oos_sharpe_ratio: float = 0.5      # OOS Sharpe must keep >= 50% of IS Sharpe
    max_mc_loss_prob: float = 0.10     # bootstrap P(losing money) must be below this
    min_dsr: float = 0.95              # deflated Sharpe probability


def _risk_for(spec: StrategySpec, risk: RiskModel | None) -> RiskModel:
    base = risk or RiskModel()
    return RiskModel(**{**base.__dict__, **spec.risk}) if spec.risk else base


@dataclass
class Trial:
    params: dict
    result: BacktestResult


@dataclass
class Optimization:
    best: Trial
    trials: list[Trial] = field(repr=False)
    qualified: bool  # best met min_trades


def precompute_signals(df: pd.DataFrame, spec: StrategySpec, combos: list[dict]) -> list[pd.Series]:
    # Indicators are causal, so computing on the full frame once is identical to
    # recomputing per window (asserted by tests/test_strategies.py) and far cheaper.
    return [spec.signals(df, **p) for p in combos]


def optimize(df: pd.DataFrame, spec: StrategySpec, start: int, end: int, cost: CostModel | None = None,
             risk: RiskModel | None = None, min_trades: int = 30,
             signals: list[pd.Series] | None = None, ppy: float | None = None) -> Optimization:
    combos = spec.combos()
    signals = signals or precompute_signals(df, spec, combos)
    rk = _risk_for(spec, risk)
    trials = [Trial(p, run_backtest(df, s, cost, rk, start=start, end=end, periods_per_year=ppy))
              for p, s in zip(combos, signals)]
    eligible = [t for t in trials if t.result.metrics["n_trades"] >= min_trades]
    pool = eligible or trials
    best = max(pool, key=lambda t: t.result.metrics["sharpe"])
    return Optimization(best=best, trials=trials, qualified=bool(eligible))


@dataclass
class WalkForward:
    folds: list[dict]
    equity: pd.Series
    trades: list
    metrics: dict


def walk_forward(df: pd.DataFrame, spec: StrategySpec, n_folds: int = 4, train_ratio: float = 0.5,
                 cost: CostModel | None = None, risk: RiskModel | None = None, min_trades: int = 15,
                 initial_equity: float = 10_000.0, ppy: float | None = None) -> WalkForward:
    """Rolling windows: optimise on `train`, trade the following `test`, roll by `test`."""
    n = len(df)
    train = int(n * train_ratio)
    test = (n - train) // n_folds
    if train < 50 or test < 20:
        raise ValueError(f"Not enough data for walk-forward ({n} bars)")
    ppy = ppy or bars_per_year(df["datetime"])
    combos = spec.combos()
    signals = precompute_signals(df, spec, combos)
    rk = _risk_for(spec, risk)

    folds, pieces, trades = [], [], []
    equity = initial_equity
    for k in range(n_folds):
        tr_start = k * test
        tr_end = tr_start + train
        te_end = tr_end + test if k < n_folds - 1 else n
        opt = optimize(df, spec, tr_start, tr_end, cost, risk, min_trades, signals, ppy)
        sig = signals[combos.index(opt.best.params)]
        res = run_backtest(df, sig, cost, rk, initial_equity=equity, start=tr_end, end=te_end, periods_per_year=ppy)
        equity = float(res.equity.iloc[-1])
        pieces.append(res.equity)
        trades.extend(res.trades)
        folds.append({
            "fold": k + 1,
            "train": [str(df["datetime"].iloc[tr_start]), str(df["datetime"].iloc[tr_end - 1])],
            "test": [str(df["datetime"].iloc[tr_end]), str(df["datetime"].iloc[te_end - 1])],
            "params": opt.best.params,
            "is_sharpe": opt.best.result.metrics["sharpe"],
            "oos_sharpe": res.metrics["sharpe"],
            "oos_return": res.metrics["total_return"],
            "oos_trades": res.metrics["n_trades"],
        })

    eq = pd.concat(pieces)
    metrics = compute_metrics(eq, trades, ppy)
    metrics["folds_profitable"] = sum(f["oos_return"] > 0 for f in folds)
    return WalkForward(folds=folds, equity=eq, trades=trades, metrics=metrics)


def monte_carlo(trade_returns: list[float], n_sims: int = 1000, seed: int = 7) -> dict:
    """Bootstrap trade returns (with replacement), compounding the same number of trades."""
    r = np.asarray(trade_returns, dtype=float)
    if len(r) < 2:
        return {"sims": 0}
    rng = np.random.default_rng(seed)
    draws = rng.choice(r, size=(n_sims, len(r)), replace=True)
    paths = np.cumprod(1 + draws, axis=1)
    final = paths[:, -1] - 1
    peaks = np.maximum.accumulate(np.concatenate([np.ones((n_sims, 1)), paths], axis=1), axis=1)[:, 1:]
    max_dd = (paths / peaks - 1).min(axis=1)
    return {
        "sims": n_sims,
        "trades_per_sim": len(r),
        "return_p5": float(np.percentile(final, 5)),
        "return_p50": float(np.percentile(final, 50)),
        "return_p95": float(np.percentile(final, 95)),
        "max_dd_p50": float(np.percentile(max_dd, 50)),
        "max_dd_p95": float(np.percentile(max_dd, 5)),  # 5th pct of a negative number = worst 5%
        "prob_loss": float((final <= 0).mean()),
    }


def deflated_sharpe(returns: pd.Series, trial_sharpes: list[float]) -> dict:
    """
    Probability that the true (per-bar) Sharpe exceeds what the best of N
    random trials would show by luck. Inputs are *non-annualised* Sharpes.
    """
    r = returns.dropna().to_numpy(float)
    t = len(r)
    if t < 10 or r.std(ddof=1) == 0:
        return {"dsr": 0.0, "trials": len(trial_sharpes)}
    sr = r.mean() / r.std(ddof=1)
    skew = float(pd.Series(r).skew())
    kurt = float(pd.Series(r).kurt()) + 3  # pandas returns excess kurtosis
    n = max(len(trial_sharpes), 1)
    var_sr = float(np.var(trial_sharpes, ddof=1)) if n > 1 else 0.0
    if n > 1 and var_sr > 0:
        sr0 = math.sqrt(var_sr) * ((1 - EULER_GAMMA) * _N.inv_cdf(1 - 1 / n)
                                   + EULER_GAMMA * _N.inv_cdf(1 - 1 / (n * math.e)))
    else:
        sr0 = 0.0
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr ** 2
    z = (sr - sr0) * math.sqrt(t - 1) / math.sqrt(denom) if denom > 0 else 0.0
    return {"dsr": float(_N.cdf(z)), "sharpe_per_bar": float(sr), "sr_benchmark": float(sr0),
            "trials": n, "skew": skew, "kurtosis": kurt}


def gate(is_m: dict, oos_m: dict, wf_m: dict, mc: dict, dsr: dict, cfg: GateConfig | None = None) -> list[dict]:
    """Return the validation-gate steps in order, each with status + reason."""
    cfg = cfg or GateConfig()
    steps = []

    def add(name, ok, reason, review=False):
        steps.append({"step": name, "status": "PASSED" if ok else ("REVIEW" if review else "FAILED"),
                      "reason": reason})

    add("Backtest (in-sample)",
        is_m["sharpe"] > 0 and is_m["n_trades"] >= cfg.min_is_trades,
        f"Sharpe {is_m['sharpe']:.2f}, {is_m['n_trades']} trades (need >0 and >={cfg.min_is_trades})")

    keep = oos_m["sharpe"] / is_m["sharpe"] if is_m["sharpe"] > 0 else 0
    add("Out-of-sample holdout",
        oos_m["sharpe"] > 0 and keep >= cfg.oos_sharpe_ratio and oos_m["n_trades"] >= cfg.min_oos_trades,
        f"Sharpe {oos_m['sharpe']:.2f} ({keep:.0%} of IS), {oos_m['n_trades']} trades")

    add("Walk-forward",
        wf_m["sharpe"] > 0 and wf_m["profit_factor"] > 1,
        f"Sharpe {wf_m['sharpe']:.2f}, PF {wf_m['profit_factor']:.2f}, "
        f"{wf_m.get('folds_profitable', 0)} profitable folds")

    add("Multiple-testing (deflated Sharpe)",
        dsr.get("dsr", 0) >= cfg.min_dsr,
        f"DSR {dsr.get('dsr', 0):.2f} over {dsr.get('trials', 0)} trials (need >={cfg.min_dsr})",
        review=dsr.get("dsr", 0) >= 0.5)

    if mc.get("sims"):
        add("Monte Carlo",
            mc["prob_loss"] < cfg.max_mc_loss_prob,
            f"P(loss) {mc['prob_loss']:.0%}, 95% worst DD {mc['max_dd_p95']:.1%}",
            review=mc["prob_loss"] < 0.3)
    else:
        add("Monte Carlo", False, "too few walk-forward trades to resample")

    all_ok = all(s["status"] == "PASSED" for s in steps)
    steps.append({"step": "Paper trading", "status": "REQUIRED" if all_ok else "BLOCKED",
                  "reason": "Run 4-8 weeks on live data before risking capital" if all_ok
                  else "Fix the failed checks first"})
    steps.append({"step": "Live deployment", "status": "BLOCKED",
                  "reason": "Not available until paper trading results exist"})
    return steps
