"""Backtest every candidate strategy on stored XAUUSD 1M bars and print a verdict table.

    python scripts/backtest.py [--train-days 20 --test-days 5 --random-runs 100]

Verdict rules (all required): >= 300 out-of-sample trades, positive expectancy at 1.5x
costs, beats >= 95% of random-entry runs, deflated Sharpe >= 0.95 counting every
parameter variant tested across all strategies.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scalper.backtest import (  # noqa: E402
    PARAM_GRIDS, CostModel, deflated_sharpe, metrics, prepare, random_benchmark, signals,
    simulate, verdict, walk_forward,
)
from dashboard.api import clean  # noqa: E402
from scalper.data import BarStore  # noqa: E402
from scalper.strategies import STRATEGIES  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="data/xauusd_m1")
    ap.add_argument("--train-days", type=int, default=20)
    ap.add_argument("--test-days", type=int, default=5)
    ap.add_argument("--random-runs", type=int, default=100)
    ap.add_argument("--out", default="reports/backtest_latest.json",
                    help="JSON report for the dashboard ('' to skip)")
    args = ap.parse_args()

    bars = BarStore(Path(args.store)).load()
    f, regimes = prepare(bars)
    n_days = f["tday"].nunique()
    n_trials = sum(len(g) for g in PARAM_GRIDS.values())
    print(f"bars {len(f)}  {f.index.min()} -> {f.index.max()}  trading days {n_days}")
    print(f"costs: spread {CostModel().spread} + slippage {CostModel().slippage} per fill "
          f"(ASSUMED; TradingView bars have no spread)")
    print(f"variants tested across all strategies (for deflated Sharpe): {n_trials}")
    wf_ok = n_days >= args.train_days + args.test_days
    if not wf_ok:
        print(f"walk-forward needs {args.train_days + args.test_days} trading days; have {n_days}")

    rows = []
    for name in STRATEGIES:
        sig = signals(f, regimes, name)
        base = simulate(f, sig, name, CostModel())
        tr = base.frame()
        m = metrics(tr)
        # Same trades, higher cost per trade. Re-simulating at higher cost would change which
        # trades the streak/daily gates admit, which is not a cost-sensitivity measure.
        def stressed(mult: float) -> dict:
            if not m.get("trades"):
                return {"trades": 0}
            exp = m["expectancy_usd"] - (mult - 1) * m["cost_usd_per_trade"]
            return {"trades": m["trades"], "expectancy_usd": round(exp, 2)}
        m15, m20 = stressed(1.5), stressed(2.0)
        rand = random_benchmark(f, regimes, name, tr, runs=args.random_runs)
        pct = (100 * float(np.mean(np.array(rand) < m.get("expectancy_usd", -np.inf)))
               if rand else float("nan"))
        if wf_ok:
            oos_tr, _ = walk_forward(f, regimes, name, args.train_days, args.test_days)
            oos = metrics(oos_tr)
            dsr = deflated_sharpe(oos_tr["r"].to_numpy(), n_trials) if len(oos_tr) else float("nan")
        else:
            oos, dsr = {"trades": 0}, float("nan")
        rows.append({
            "strategy": name,
            "trades": m.get("trades", 0),
            "net_usd": m.get("net_usd"),
            "exp_usd": m.get("expectancy_usd"),
            "exp_r": m.get("expectancy_r"),
            "win": m.get("win_rate"),
            "pf": m.get("profit_factor"),
            "max_dd%": m.get("max_dd_pct"),
            "exp@1.5x": m15.get("expectancy_usd"),
            "exp@2x": m20.get("expectancy_usd"),
            "vs_random_pct": round(pct, 0) if not np.isnan(pct) else None,
            "oos_trades": oos.get("trades", 0),
            "oos_exp": oos.get("expectancy_usd"),
            "dsr": None if np.isnan(dsr) else round(dsr, 3),
            "verdict": verdict(oos, m15, pct, dsr),
            "rejected_by_risk": sum(base.rejected.values()),
        })
    pd.set_option("display.width", 250)
    print("\nIN-SAMPLE numbers below use default parameters on ALL data; only oos_* columns are "
          "out-of-sample. Nothing here is evidence of an edge until the verdict says so.\n")
    print(pd.DataFrame(rows).to_string(index=False))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        report = {
            "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
            "bars": len(f), "start": f.index.min().isoformat(), "end": f.index.max().isoformat(),
            "trading_days": int(n_days), "train_days": args.train_days,
            "test_days": args.test_days, "walk_forward_ran": wf_ok, "variants": n_trials,
            "spread": CostModel().spread, "slippage": CostModel().slippage, "rows": rows,
        }
        out.write_text(json.dumps(clean(report), allow_nan=False, indent=1))
        print(f"\nreport written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
