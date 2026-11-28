"""
End-to-end research run: data -> optimise (IS) -> holdout (OOS) -> walk-forward
-> Monte Carlo -> deflated Sharpe -> validation gate -> report.

CLI:
    python -m trading.research EURUSD OANDA 1h breakout
    python -m trading.research BTCUSDT 4h            # all strategies, leaderboard
    python -m trading.research --csv export.csv 1h trend --png out.png
"""
from __future__ import annotations

import argparse
import html
import io
import json
import logging
import re
from dataclasses import dataclass, field

import pandas as pd

from trading.backtest import CostModel, RiskModel, bars_per_year, run_backtest
from trading.data import load_csv, load_history, quality_report
from trading.strategies import STRATEGIES, StrategySpec, get_strategy
from trading.validation import GateConfig, deflated_sharpe, gate, monte_carlo, optimize, walk_forward

logger = logging.getLogger(__name__)

INTERVALS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d", "1w", "1M")
FX_EXCHANGES = {"OANDA", "FX", "FX_IDC", "FOREXCOM", "FXCM", "PEPPERSTONE"}
CRYPTO_EXCHANGES = {"BINANCE", "BYBIT", "COINBASE", "KRAKEN", "OKX", "BITSTAMP", "BINANCEUS"}
FX_CCY = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "XAU", "XAG"}


def default_exchange(symbol: str) -> str:
    s = symbol.upper()
    if len(s) == 6 and s[:3] in FX_CCY and s[3:] in FX_CCY:
        return "OANDA"
    return "BINANCE"


def default_costs(exchange: str) -> CostModel:
    """Conservative round-number costs; override for your broker."""
    ex = exchange.upper()
    if ex in FX_EXCHANGES:
        return CostModel(fee_bps=0.0, slippage_bps=1.0)     # ~1 pip spread+slip on majors
    if ex in CRYPTO_EXCHANGES:
        return CostModel(fee_bps=10.0, slippage_bps=2.0)    # 0.1% taker fee
    return CostModel(fee_bps=1.0, slippage_bps=2.0)         # equities


@dataclass
class Request:
    symbol: str
    exchange: str
    interval: str = "1h"
    strategy: str = "all"
    bars: int = 5000


def parse_request(text: str) -> Request:
    """
    Parse free-order args like 'EURUSD 15m breakout', 'BTCUSDT BINANCE 4h all 3000'.
    The first unrecognised token is the symbol, the second the exchange.
    """
    tokens = [t for t in re.split(r"[\s,]+", text.strip()) if t]
    if not tokens:
        raise ValueError("Usage: /backtest SYMBOL [EXCHANGE] [INTERVAL] [STRATEGY|all] [BARS]")
    interval, strategy, bars, rest = "1h", "all", 5000, []
    for tok in tokens:
        low = tok.lower()
        if tok in INTERVALS or low in INTERVALS:
            interval = tok if tok == "1M" else low
        elif low == "all":
            strategy = "all"
        elif tok.isdigit():
            bars = max(300, min(int(tok), 20000))
        else:
            try:
                strategy = get_strategy(tok).name
            except KeyError:
                if not re.fullmatch(r"[A-Za-z0-9._!:-]{1,30}", tok):
                    raise ValueError(f"Invalid symbol/exchange: {tok!r}")
                rest.append(tok.upper())
    if not rest:
        raise ValueError("Missing symbol, e.g. /backtest EURUSD 1h breakout")
    if ":" in rest[0]:  # TradingView style EXCHANGE:SYMBOL
        exchange, symbol = rest[0].split(":", 1)
    else:
        symbol = rest[0]
        exchange = rest[1] if len(rest) > 1 else default_exchange(symbol)
    return Request(symbol=symbol, exchange=exchange, interval=interval, strategy=strategy, bars=bars)


@dataclass
class StrategyReport:
    strategy: str
    family: str
    params: dict
    qualified: bool
    is_metrics: dict
    oos_metrics: dict
    wf_metrics: dict
    wf_folds: list[dict]
    monte_carlo: dict
    dsr: dict
    gate: list[dict]
    is_equity: pd.Series = field(repr=False)
    oos_equity: pd.Series = field(repr=False)
    wf_equity: pd.Series = field(repr=False)

    @property
    def verdict(self) -> str:
        statuses = [g["status"] for g in self.gate[:5]]
        if all(s == "PASSED" for s in statuses):
            return "CANDIDATE"
        if "FAILED" in statuses[:3]:
            return "REJECTED"
        return "REVIEW"

    def to_dict(self) -> dict:
        return {
            "strategy": self.strategy, "family": self.family, "params": self.params,
            "verdict": self.verdict, "qualified": self.qualified,
            "in_sample": self.is_metrics, "out_of_sample": self.oos_metrics,
            "walk_forward": {**self.wf_metrics, "folds": self.wf_folds},
            "monte_carlo": self.monte_carlo, "deflated_sharpe": self.dsr, "gate": self.gate,
        }


def evaluate_strategy(df: pd.DataFrame, spec: StrategySpec, cost: CostModel, risk: RiskModel | None = None,
                      holdout: float = 0.3, folds: int = 4, gate_cfg: GateConfig | None = None) -> StrategyReport:
    gate_cfg = gate_cfg or GateConfig()
    n = len(df)
    split = int(n * (1 - holdout))
    ppy = bars_per_year(df["datetime"])

    opt = optimize(df, spec, 0, split, cost, risk, gate_cfg.min_is_trades, ppy=ppy)
    best = opt.best
    sig = spec.signals(df, **best.params)
    rk = RiskModel(**{**(risk or RiskModel()).__dict__, **spec.risk})
    oos = run_backtest(df, sig, cost, rk, start=split, periods_per_year=ppy)
    wf = walk_forward(df, spec, n_folds=folds, cost=cost, risk=risk,
                      min_trades=max(5, gate_cfg.min_is_trades // 2), ppy=ppy)
    mc = monte_carlo([t.return_pct for t in wf.trades])
    trial_sr = [_per_bar_sharpe(t.result.equity) for t in opt.trials]
    dsr = deflated_sharpe(best.result.equity.pct_change(), trial_sr)

    steps = gate(best.result.metrics, oos.metrics, wf.metrics, mc, dsr, gate_cfg)
    return StrategyReport(
        strategy=spec.name, family=spec.family, params=best.params, qualified=opt.qualified,
        is_metrics=best.result.metrics, oos_metrics=oos.metrics, wf_metrics=wf.metrics, wf_folds=wf.folds,
        monte_carlo=mc, dsr=dsr, gate=steps,
        is_equity=best.result.equity, oos_equity=oos.equity, wf_equity=wf.equity,
    )


def _per_bar_sharpe(eq: pd.Series) -> float:
    r = eq.pct_change().dropna()
    return float(r.mean() / r.std(ddof=1)) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0


@dataclass
class ResearchResult:
    request: Request
    data_quality: dict
    reports: list[StrategyReport]
    df: pd.DataFrame = field(default=None, repr=False)

    def ranked(self) -> list[StrategyReport]:
        order = {"CANDIDATE": 0, "REVIEW": 1, "REJECTED": 2}
        return sorted(self.reports, key=lambda r: (order[r.verdict], -r.wf_metrics["sharpe"]))

    def to_dict(self) -> dict:
        return {"request": self.request.__dict__, "data_quality": self.data_quality,
                "results": [r.to_dict() for r in self.ranked()]}


def research(req: Request, df: pd.DataFrame | None = None, cost: CostModel | None = None,
             risk: RiskModel | None = None) -> ResearchResult:
    if df is None:
        df = load_history(req.symbol, req.exchange, req.interval, bars=req.bars)
    quality = quality_report(df)
    if len(df) < 300:
        raise ValueError(f"Only {len(df)} bars available; need at least 300 for a meaningful test")
    cost = cost or default_costs(req.exchange)
    specs = list(STRATEGIES.values()) if req.strategy == "all" else [get_strategy(req.strategy)]
    reports = [evaluate_strategy(df, spec, cost, risk) for spec in specs]
    return ResearchResult(request=req, data_quality=quality, reports=reports, df=df)


# ── Formatting ────────────────────────────────────────────────────────────────

def _jsonable(x):
    if isinstance(x, float):
        return round(x, 4) if x == x and abs(x) != float("inf") else None
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    return x


def json_report(res: ResearchResult) -> str:
    """Strict JSON (no NaN/inf), rounded: for Claude tool results and the MCP server."""
    return json.dumps(_jsonable(res.to_dict()), indent=1, default=str)


ICON = {"PASSED": "✅", "FAILED": "❌", "REVIEW": "🟡", "REQUIRED": "🔵", "BLOCKED": "⛔"}
VERDICT_ICON = {"CANDIDATE": "🟢", "REVIEW": "🟡", "REJECTED": "🔴"}


def _pct(x: float) -> str:
    return "n/a" if x != x else f"{x:+.1%}"


def format_telegram(res: ResearchResult) -> str:
    """HTML-formatted summary for Telegram (parse_mode='HTML')."""
    q, rq = res.data_quality, res.request
    e = html.escape
    lines = [f"<b>Backtest · {e(rq.exchange)}:{e(rq.symbol)} · {e(rq.interval)}</b>",
             f"Data: {q['bars']} bars, {e(str(q['start'])[:10])} → {e(str(q['end'])[:10])}"]
    if q["issues"]:
        lines.append("⚠️ Data: " + e("; ".join(q["issues"])))
    ranked = res.ranked()

    if len(ranked) > 1:
        lines += ["", "<b>Leaderboard</b> (walk-forward, out-of-sample only)", "<pre>",
                  f"{'strategy':<9}{'sharpe':>7}{'return':>8}{'maxDD':>7}{'trades':>7}  verdict"]
        for r in ranked:
            m = r.wf_metrics
            lines.append(f"{r.strategy:<9}{m['sharpe']:>7.2f}{m['total_return']:>8.1%}"
                         f"{m['max_drawdown']:>7.1%}{m['n_trades']:>7}  {r.verdict}")
        lines.append("</pre>")

    top = ranked[0]
    lines += ["", f"{VERDICT_ICON[top.verdict]} <b>{e(top.family)} ({e(top.strategy)})</b> — {top.verdict}",
              f"Best IS params: <code>{e(json.dumps(top.params))}</code>", "<pre>",
              f"{'':<11}{'IS':>8}{'OOS':>8}{'WF':>8}"]
    for key, label, fmt in [("sharpe", "Sharpe", "{:>8.2f}"), ("total_return", "Return", "{:>8.1%}"),
                            ("max_drawdown", "Max DD", "{:>8.1%}"), ("profit_factor", "PF", "{:>8.2f}"),
                            ("win_rate", "Win rate", "{:>8.0%}"), ("expectancy_r", "Exp. R", "{:>8.2f}"),
                            ("n_trades", "Trades", "{:>8}")]:
        row = f"{label:<11}"
        for m in (top.is_metrics, top.oos_metrics, top.wf_metrics):
            v = m[key]
            row += fmt.format(v) if v == v and v != float("inf") else f"{'inf' if v == float('inf') else 'n/a':>8}"
        lines.append(row)
    lines.append("</pre>")

    mc = top.monte_carlo
    if mc.get("sims"):
        lines.append(f"Monte Carlo ({mc['sims']}×{mc['trades_per_sim']} trades): return p5 {_pct(mc['return_p5'])}, "
                     f"p50 {_pct(mc['return_p50'])}, worst-5% DD {mc['max_dd_p95']:.1%}, "
                     f"P(loss) {mc['prob_loss']:.0%}")
    lines += ["", "<b>Validation gate</b>"]
    for g in top.gate:
        lines.append(f"{ICON.get(g['status'], '')} {e(g['step'])}: {g['status']} — {e(g['reason'])}")
    lines += ["", "<i>Research only. Not financial advice. Past performance ≠ future results.</i>"]
    return "\n".join(lines)


def equity_chart_png(report: StrategyReport, title: str = "") -> bytes:
    """Two panels: IS vs OOS holdout (like the slide's reality check) and walk-forward OOS."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9, 6.5), sharex=False)
    is_eq = report.is_equity / report.is_equity.iloc[0]
    oos_eq = report.oos_equity / report.oos_equity.iloc[0] * is_eq.iloc[-1]
    ax1.plot(is_eq.index, is_eq.values, color="#2a7de1", label="In-sample (optimised)")
    ax1.plot(oos_eq.index, oos_eq.values, color="#e0412f", label="Out-of-sample (holdout)")
    ax1.axvline(oos_eq.index[0], color="grey", ls="--", lw=1)
    ax1.set_title(title or f"{report.family} — {report.strategy}", fontsize=11)
    ax1.set_ylabel("Growth of 1")
    ax1.legend(loc="upper left", fontsize=8)
    ax1.grid(alpha=0.3)

    wf = report.wf_equity / report.wf_equity.iloc[0]
    ax2.plot(wf.index, wf.values, color="#1d9e5c", label="Walk-forward (stitched OOS)")
    for f in report.wf_folds[1:]:
        ax2.axvline(pd.Timestamp(f["test"][0]), color="grey", ls=":", lw=0.8)
    ax2.set_ylabel("Growth of 1")
    ax2.legend(loc="upper left", fontsize=8)
    ax2.grid(alpha=0.3)
    for ax in (ax1, ax2):
        ax.tick_params(axis="x", labelrotation=25, labelsize=8)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110)
    plt.close(fig)
    return buf.getvalue()


def _main() -> None:
    ap = argparse.ArgumentParser(description="Backtest + validate strategies on TradingView data")
    ap.add_argument("args", nargs="*", help="SYMBOL [EXCHANGE] [INTERVAL] [STRATEGY|all] [BARS]")
    ap.add_argument("--csv", help="Use a TradingView 'Export chart data' CSV instead of downloading")
    ap.add_argument("--png", help="Write the top strategy's equity chart here")
    ap.add_argument("--json", action="store_true", help="Print the full JSON report")
    ns = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if ns.csv:
        try:
            req = parse_request(" ".join(ns.args))
        except ValueError:  # no symbol given: label the run after the file
            req = parse_request(" ".join(["CSV", *ns.args]))
        res = research(req, df=load_csv(ns.csv))
    else:
        res = research(parse_request(" ".join(ns.args)))

    if ns.json:
        print(json_report(res))
    else:
        print(re.sub(r"<[^>]+>", "", html.unescape(format_telegram(res))))
    if ns.png:
        with open(ns.png, "wb") as fh:
            fh.write(equity_chart_png(res.ranked()[0]))
        print(f"Chart written to {ns.png}")


if __name__ == "__main__":
    _main()
