"""Read-only JSON payloads for the trading dashboard.

Nothing here places, changes or cancels anything: the kill switch and trade actions stay
on Telegram, behind the owner allow-list.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

from scalper import sessions
from scalper.data import BarStore, quality_report
from scalper.journal import Journal
from scalper.manual_desk import ManualDesk
from scalper.risk import RiskEngine

ROOT = Path(__file__).resolve().parent.parent
MAX_BARS = 3000
PRICE_COLS = ["open", "high", "low", "close"]


@dataclass(frozen=True)
class Sources:
    store: Path = ROOT / "data" / "xauusd_m1"
    state: Path = ROOT / "state"
    reports: Path = ROOT / "reports"


def clean(obj):
    """Make a payload JSON-safe: NaN/inf -> None, timestamps -> ISO strings."""
    if isinstance(obj, dict):
        return {str(k): clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (pd.Timestamp, datetime)):
        return obj.isoformat()
    if hasattr(obj, "item"):  # numpy scalar
        return clean(obj.item())
    return obj


def status(src: Sources, now: datetime) -> dict:
    risk = RiskEngine(src.state / "risk.json")
    desk = ManualDesk(src.state / "desk.json", risk, Journal(src.state / "journal.jsonl"))
    st, lim = risk.state, risk.limits
    equity = desk.equity()
    trades = sorted(desk.trades.values(), key=lambda t: t.id)
    return clean({
        "now": now,
        "session": sessions.session_at(now).value,
        "entries_allowed": sessions.entries_allowed(now),
        "trading_day": sessions.trading_day(now).isoformat(),
        "equity": equity,
        "realized": desk.realized,
        "last_price": desk.last_price,
        "peak_equity": st.peak_equity,
        "drawdown_pct": (st.peak_equity - equity) / st.peak_equity * 100 if st.peak_equity else 0.0,
        "day_pnl": equity - st.day_start_equity,
        "trades_today": st.trades_today,
        "consecutive_losses": st.consecutive_losses,
        "kill_switch": st.kill_switch,
        "kill_reason": st.kill_reason,
        "limits": {
            "account": lim.account_size_usd,
            "lot": lim.lot_size,
            "risk_per_trade": lim.max_risk_per_trade_usd,
            "daily_loss": lim.max_daily_loss_usd,
            "max_drawdown_pct": lim.max_drawdown_pct,
            "max_trades_per_day": lim.max_trades_per_day,
            "max_consecutive_losses": lim.max_consecutive_losses,
        },
        "active": [asdict(t) for t in trades if t.status in ("ALERTED", "OPEN")],
        "closed": [asdict(t) for t in trades if t.status == "CLOSED"][-20:][::-1],
    })


class _FeatureCache:
    """Features need the whole history (ATR baseline, EMAs); rebuild only when files change."""

    def __init__(self) -> None:
        self.key = None
        self.value = None

    def get(self, store: Path):
        files = sorted(store.glob("*.csv"))
        key = (str(store), tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files))
        if key != self.key:
            from scalper.backtest import prepare
            bars = BarStore(store).load()
            self.value = (bars,) + (prepare(bars) if len(bars) else (None, None))
            self.key = key
        return self.value


_cache = _FeatureCache()


def _epoch(index: pd.DatetimeIndex) -> list[int]:
    return [int(t.timestamp()) for t in index]


def bars(src: Sources, minutes: int) -> dict:
    minutes = max(30, min(int(minutes), MAX_BARS))
    raw, f, regimes = _cache.get(src.store)
    if raw is None or raw.empty:
        return {"bars": [], "lines": {}, "regimes": [], "last": None}
    f = f.iloc[-minutes:]
    t = _epoch(f.index)
    candles = [{"time": ti, **{c: float(v) for c, v in zip(PRICE_COLS, row)}}
               for ti, row in zip(t, f[PRICE_COLS].to_numpy())]
    lines = {name: [{"time": ti, "value": float(v)} for ti, v in zip(t, f[name]) if pd.notna(v)]
             for name in ("ema_fast", "ema_slow")}
    # VWAP resets each session; a value-less point at each session start breaks the line
    # instead of drawing a fake vertical move between sessions.
    new_session = f["session_id"].ne(f["session_id"].shift()).to_numpy(copy=True)
    new_session[0] = False
    lines["vwap"] = [{"time": ti} if brk else {"time": ti, "value": float(v)}
                     for ti, v, brk in zip(t, f["vwap"], new_session) if brk or pd.notna(v)]
    reg = regimes.iloc[-minutes:]
    last = f.iloc[-1]
    return clean({
        "bars": candles,
        "lines": lines,
        "regimes": [{"time": ti, "regime": r} for ti, r in zip(t, reg)],
        "last": {"time": f.index[-1], "close": last["close"], "atr": last["atr"],
                 "regime": reg.iloc[-1], "session": last["session"]},
    })


def data_health(src: Sources) -> dict:
    raw, f, _ = _cache.get(src.store)
    rep = quality_report(raw)
    out = asdict(rep)
    out["trading_days"] = int(f["tday"].nunique()) if f is not None else 0
    rev_path = src.store / "revisions.csv"
    rev = {"total": 0, "price": 0, "volume_only": 0, "last_seen": None, "recent_price": []}
    if rev_path.exists():
        r = pd.read_csv(rev_path)
        if len(r):
            moved = pd.Series(False, index=r.index)
            for c in PRICE_COLS:
                moved |= r[f"old_{c}"] != r[f"new_{c}"]
            rev.update(total=len(r), price=int(moved.sum()), volume_only=int((~moved).sum()),
                       last_seen=r["seen_at"].iloc[-1])
            cols = ["time", "seen_at"] + [f"{p}_{c}" for c in PRICE_COLS for p in ("old", "new")]
            rev["recent_price"] = r.loc[moved, cols].tail(10).iloc[::-1].to_dict("records")
    out["revisions"] = rev
    return clean(out)


def backtest(src: Sources) -> dict:
    path = src.reports / "backtest_latest.json"
    if not path.exists():
        return {"available": False}
    return clean({"available": True, **json.loads(path.read_text())})


def journal(src: Sources, limit: int) -> list[dict]:
    path = src.state / "journal.jsonl"
    if not path.exists():
        return []
    limit = max(1, min(int(limit), 500))
    out = []
    for line in path.read_text().splitlines()[-limit:][::-1]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return clean(out)
