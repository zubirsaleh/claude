"""
Risk check + order execution on a paper broker account, with a journal.

Signals arrive as *target positions* (+1 long, -1 short, 0 flat) from a source
("webhook:<strategy>" or "paper:#<id>"). Targets make repeated alerts harmless:
asking to be long while already long does nothing.

Rules:
  * Exits are never blocked — not by limits, not by the halt switch.
  * Each symbol is owned by one source at a time, so two strategies can't
    fight over (or accidentally close) each other's position.
  * New entries must pass: halt switch, daily loss limit, max open positions,
    risk-based sizing (risk % of equity over the stop distance) and a leverage cap.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd

from trading.brokers import BrokerError, broker_for

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, source TEXT NOT NULL,
    broker TEXT, symbol TEXT NOT NULL, action TEXT NOT NULL, units REAL, ref_price REAL,
    fill_price REAL, stop REAL, status TEXT NOT NULL, reason TEXT, broker_order_id TEXT
);
CREATE TABLE IF NOT EXISTS owners (
    broker TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL, side INTEGER NOT NULL,
    opened_at TEXT NOT NULL, stop REAL, PRIMARY KEY (broker, symbol)
);
CREATE TABLE IF NOT EXISTS risk_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


@dataclass
class RiskLimits:
    risk_per_trade: float = 0.01        # fraction of equity lost if the stop is hit
    max_leverage: float = 1.0           # position notional / equity
    max_open_positions: int = 5
    daily_loss_limit: float = 0.03      # halt new entries after -3% on the day
    default_stop_pct: float = 0.02      # used when a signal carries no stop
    allowed_symbols: set[str] = field(default_factory=set)  # empty = any

    @classmethod
    def from_env(cls) -> "RiskLimits":
        g = os.getenv
        syms = {s.strip().upper() for s in g("ALLOWED_SYMBOLS", "").split(",") if s.strip()}
        return cls(risk_per_trade=float(g("RISK_PER_TRADE", 0.01)), max_leverage=float(g("MAX_LEVERAGE", 1.0)),
                   max_open_positions=int(g("MAX_OPEN_POSITIONS", 5)),
                   daily_loss_limit=float(g("DAILY_LOSS_LIMIT", 0.03)),
                   default_stop_pct=float(g("DEFAULT_STOP_PCT", 0.02)), allowed_symbols=syms)


@dataclass
class Intent:
    source: str
    symbol: str
    target: int                 # -1, 0, +1
    price: float                # reference price (alert close / last bar close)
    stop: float | None = None
    reason: str = ""


@dataclass
class Result:
    status: str                 # FILLED | NOOP | REJECTED | ERROR
    message: str
    orders: list[dict] = field(default_factory=list)

    @property
    def notify(self) -> bool:
        return self.status != "NOOP"


class Executor:
    def __init__(self, db: str | Path | None = None, limits: RiskLimits | None = None, broker_factory=None):
        from trading.paper import DEFAULT_DB
        self.path = Path(db or os.getenv("PAPER_DB") or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.limits = limits or RiskLimits.from_env()
        self.broker_factory = broker_factory or broker_for
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ── state ────────────────────────────────────────────────────────────────
    def _get(self, key: str, default=None):
        with self._conn() as c:
            row = c.execute("SELECT value FROM risk_state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def _set(self, key: str, value) -> None:
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO risk_state VALUES (?, ?)", (key, json.dumps(value)))

    @property
    def halted(self) -> bool:
        return bool(self._get("halted", False))

    def set_halted(self, halted: bool, why: str = "") -> None:
        self._set("halted", halted)
        self._set("halt_reason", why if halted else "")

    def halt_reason(self) -> str:
        return self._get("halt_reason", "") or ""

    def owners(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM owners ORDER BY opened_at")]

    def orders(self, limit: int = 50) -> pd.DataFrame:
        with self._conn() as c:
            return pd.read_sql_query("SELECT * FROM orders ORDER BY id DESC LIMIT ?", c, params=(limit,))

    def _journal(self, intent: Intent, broker: str, action: str, status: str, reason: str,
                 units: float | None = None, fill=None, stop: float | None = None) -> dict:
        row = {"created_at": _now().isoformat(timespec="seconds"), "source": intent.source, "broker": broker,
               "symbol": intent.symbol, "action": action, "units": units, "ref_price": intent.price,
               "fill_price": getattr(fill, "price", None), "stop": stop, "status": status, "reason": reason,
               "broker_order_id": getattr(fill, "order_id", None)}
        with self._conn() as c:
            c.execute(f"INSERT INTO orders ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                      tuple(row.values()))
        return row

    def _daily_loss(self, equity: float) -> float:
        """Fractional change since the first equity reading of the UTC day."""
        today = str(_now().date())
        start = self._get("day_start", {})
        if start.get("day") != today:
            start = {"day": today, "equity": equity}
            self._set("day_start", start)
        return equity / start["equity"] - 1 if start["equity"] else 0.0

    # ── execution ────────────────────────────────────────────────────────────
    def execute(self, intent: Intent) -> Result:
        sym = intent.symbol.upper()
        intent.symbol = sym
        if intent.target not in (-1, 0, 1):
            return Result("REJECTED", f"Invalid target {intent.target}")
        try:
            broker = self.broker_factory(sym)
        except BrokerError as exc:
            return Result("ERROR", str(exc), [self._journal(intent, "?", "route", "ERROR", str(exc))])

        with self._conn() as c:
            owner = c.execute("SELECT * FROM owners WHERE broker = ? AND symbol = ?", (broker.name, sym)).fetchone()
        if owner and owner["source"] != intent.source:
            msg = f"{sym} is held by {owner['source']}; {intent.source} may not trade it until that closes"
            return Result("REJECTED", msg, [self._journal(intent, broker.name, "check", "REJECTED", msg)])

        try:
            pos = broker.position(sym)
        except BrokerError as exc:
            return Result("ERROR", str(exc), [self._journal(intent, broker.name, "check", "ERROR", str(exc))])
        current = 0 if pos is None or abs(pos.units) < 1e-12 else (1 if pos.units > 0 else -1)
        if pos is None and owner:  # closed at the broker (e.g. its own stop-loss) — forget ownership
            self._release(broker.name, sym)
            owner = None
        if current == intent.target:
            return Result("NOOP", f"{sym} already {['short', 'flat', 'long'][current + 1]}")
        if current != 0 and not owner:
            msg = f"{sym} has a position this system did not open; close it manually first"
            return Result("REJECTED", msg, [self._journal(intent, broker.name, "check", "REJECTED", msg)])

        orders = []
        if current != 0:
            try:
                fill = broker.close_position(sym, price=intent.price, client_id=f"close-{_now().value}")
            except BrokerError as exc:
                return Result("ERROR", f"Close failed: {exc}",
                              [self._journal(intent, broker.name, "close", "ERROR", str(exc))])
            orders.append(self._journal(intent, broker.name, "close", "FILLED", intent.reason,
                                        units=getattr(fill, "units", -pos.units), fill=fill))
            self._release(broker.name, sym)
            if intent.target == 0:
                return Result("FILLED", f"Closed {sym} at {_px(orders[-1])}", orders)

        ok, why, units, stop = self._size_entry(intent, broker)
        if not ok:
            orders.append(self._journal(intent, broker.name, "open", "REJECTED", why))
            prefix = f"Closed {sym}; " if current else ""
            return Result("FILLED" if current else "REJECTED", prefix + f"entry rejected: {why}", orders)
        try:
            fill = broker.market_order(sym, units, price=intent.price, stop=stop, client_id=f"open-{_now().value}")
        except BrokerError as exc:
            orders.append(self._journal(intent, broker.name, "open", "ERROR", str(exc), units=units, stop=stop))
            return Result("ERROR", f"Entry failed: {exc}", orders)
        orders.append(self._journal(intent, broker.name, "open", "FILLED", intent.reason,
                                    units=units, fill=fill, stop=stop))
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO owners VALUES (?, ?, ?, ?, ?, ?)",
                      (broker.name, sym, intent.source, intent.target, _now().isoformat(timespec="seconds"), stop))
        side = "LONG" if units > 0 else "SHORT"
        return Result("FILLED", f"{'Flipped to' if current else 'Opened'} {side} {abs(units):.6g} {sym} at "
                                f"{_px(orders[-1])}, stop {stop:.6g}", orders)

    def _release(self, broker: str, symbol: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM owners WHERE broker = ? AND symbol = ?", (broker, symbol))

    def _size_entry(self, intent: Intent, broker) -> tuple[bool, str, float, float]:
        lim = self.limits
        if self.halted:
            return False, f"trading halted ({self.halt_reason() or 'manual'})", 0, 0
        if lim.allowed_symbols and intent.symbol not in lim.allowed_symbols:
            return False, f"{intent.symbol} is not in ALLOWED_SYMBOLS", 0, 0
        if not intent.price or intent.price <= 0:
            return False, "no reference price to size the order", 0, 0
        try:
            acct = broker.account()
            open_n = len(broker.positions())
        except BrokerError as exc:
            return False, f"account unavailable: {exc}", 0, 0
        day = self._daily_loss(acct.equity)
        if day <= -lim.daily_loss_limit:
            self.set_halted(True, f"daily loss {day:.1%} hit the {lim.daily_loss_limit:.0%} limit")
            return False, self.halt_reason(), 0, 0
        if open_n >= lim.max_open_positions:
            return False, f"{open_n} positions open (max {lim.max_open_positions})", 0, 0

        stop = intent.stop
        if stop is None or stop <= 0:
            stop = intent.price * (1 - intent.target * lim.default_stop_pct)
        dist = (intent.price - stop) * intent.target
        if dist <= 0:
            return False, f"stop {stop:.6g} is on the wrong side of price {intent.price:.6g}", 0, 0
        units = lim.risk_per_trade * acct.equity / dist
        units = min(units, lim.max_leverage * acct.equity / intent.price)
        if broker.name == "oanda":
            units = float(int(units))
        if units <= 0:
            return False, "position size rounds to zero", 0, 0
        return True, "", intent.target * units, stop

    def flatten(self, source: str | None = None) -> list[Result]:
        """Close every position this system owns, or only those owned by `source`."""
        out = []
        for o in self.owners():
            if source is None or o["source"] == source:
                out.append(self.execute(Intent(o["source"], o["symbol"], 0, price=0.0, reason="flatten")))
        return out


def _px(order: dict) -> str:
    p = order.get("fill_price") or order.get("ref_price")
    return f"{p:.6g}" if p else "market"


def status_dict(ex: Executor) -> dict:
    """Account, positions and owners for Telegram/dashboard (errors reported, not raised)."""
    out: dict = {"halted": ex.halted, "halt_reason": ex.halt_reason(), "limits": asdict(ex.limits),
                 "owners": ex.owners(), "accounts": []}
    out["limits"]["allowed_symbols"] = sorted(out["limits"]["allowed_symbols"])
    seen = set()
    for sym in [o["symbol"] for o in out["owners"]] + ["EURUSD", "BTCUSDT"]:
        try:
            b = ex.broker_factory(sym)
        except BrokerError as exc:
            out["accounts"].append({"error": str(exc)})
            continue
        if b.name in seen:
            continue
        seen.add(b.name)
        try:
            acct = b.account()
            out["accounts"].append({**asdict(acct), "positions": [asdict(p) for p in b.positions()]})
        except BrokerError as exc:
            out["accounts"].append({"broker": b.name, "error": str(exc)})
    return out


def format_status(ex: Executor, orders: int = 5) -> str:
    """HTML summary for Telegram."""
    import html
    e = html.escape
    st = status_dict(ex)
    lines = ["<b>Broker paper account</b>"]
    if st["halted"]:
        lines.append(f"⛔ New entries HALTED: {e(st['halt_reason'] or 'manual')} — /broker resume")
    for a in st["accounts"]:
        if "error" in a:
            lines.append(f"⚠️ {e(a.get('broker', ''))} {e(a['error'])}")
            continue
        lines.append(f"{e(a['broker'])}: equity {a['equity']:,.2f} {e(a['currency'])} · cash {a['cash']:,.2f}")
        owners = {o["symbol"]: o for o in st["owners"]}
        for p in a["positions"]:
            o = owners.get(p["symbol"])
            who = e(o["source"]) if o else "manual"
            stop = f" stop {o['stop']:.6g}" if o and o.get("stop") else ""
            lines.append(f"  {'LONG' if p['units'] > 0 else 'SHORT'} {abs(p['units']):.6g} {e(p['symbol'])} "
                         f"@ {p['avg_price']:.6g}{stop} · uPnL {p['unrealized_pnl']:+,.2f} · {who}")
    lim = st["limits"]
    lines.append(f"Limits: risk {lim['risk_per_trade']:.1%}/trade · max {lim['max_open_positions']} positions · "
                 f"{lim['max_leverage']:g}x · daily loss {lim['daily_loss_limit']:.0%}")
    recent = ex.orders(orders)
    if not recent.empty:
        lines += ["", "<b>Recent orders</b>", "<pre>"]
        for _, r in recent.iterrows():
            px = r["fill_price"] if r["fill_price"] == r["fill_price"] and r["fill_price"] else r["ref_price"]
            lines.append(f"{r['created_at'][5:16]} {r['action']:<5} {r['symbol']:<8} {r['status']:<8} "
                         f"{(px or 0):.6g}")
        lines.append("</pre>")
    return "\n".join(lines)
