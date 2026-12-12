"""
Paper trading: forward-test validated strategies on bars that did not exist
when they were deployed.

Each tick replays `run_backtest` from the deployment bar to the latest *closed*
bar, so paper fills follow exactly the same rules as the backtest (next-open
fills, costs, ATR stops). The newest bar from TradingView is still forming
and is ignored. New trades and entries become events for Telegram; results
are compared with what the backtest promised, and a deployment whose drawdown
exceeds the Monte Carlo worst-5% drawdown is halted.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

from trading.backtest import CostModel, RiskModel, bars_per_year, run_backtest
from trading.data import load_history
from trading.strategies import get_strategy

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "paper.db"

ACTIVE, HALTED, STOPPED = "ACTIVE", "HALTED", "STOPPED"

# Paper results worth a human review before any real money (live stays blocked in code).
MIN_PAPER_DAYS = 28
MIN_PAPER_TRADES = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    symbol TEXT NOT NULL, exchange TEXT NOT NULL, interval TEXT NOT NULL,
    strategy TEXT NOT NULL, params TEXT NOT NULL,
    cost TEXT NOT NULL, risk TEXT NOT NULL, initial_equity REAL NOT NULL,
    start_time TEXT NOT NULL, created_at TEXT NOT NULL,
    status TEXT NOT NULL, verdict TEXT, expected TEXT,
    last_bar TEXT, last_tick TEXT, metrics TEXT, open_position TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    deployment_id INTEGER NOT NULL, entry_time TEXT NOT NULL, side INTEGER NOT NULL,
    exit_time TEXT, entry_price REAL, exit_price REAL, qty REAL, pnl REAL,
    return_pct REAL, r_multiple REAL, bars_held INTEGER, exit_reason TEXT,
    PRIMARY KEY (deployment_id, entry_time, side)
);
CREATE TABLE IF NOT EXISTS equity (
    deployment_id INTEGER NOT NULL, datetime TEXT NOT NULL, equity REAL NOT NULL,
    PRIMARY KEY (deployment_id, datetime)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id INTEGER NOT NULL,
    created_at TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL
);
"""


def _now() -> str:
    return pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat(timespec="seconds")


class PaperStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or os.getenv("PAPER_DB") or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(deployments)")}
            for col in ("broker_mirror", "broker_target"):  # added after the first release
                if col not in cols:
                    c.execute(f"ALTER TABLE deployments ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")

    def set_mirror(self, dep_id: int, on: bool) -> None:
        with self.conn() as c:
            c.execute("UPDATE deployments SET broker_mirror = ? WHERE id = ?", (int(on), dep_id))

    @contextmanager
    def conn(self):
        # Short-lived connections: the bot and the dashboard are separate processes.
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def deployments(self, status: str | None = None) -> list[dict]:
        with self.conn() as c:
            q = "SELECT * FROM deployments" + (" WHERE status = ?" if status else "") + " ORDER BY id"
            rows = c.execute(q, (status,) if status else ()).fetchall()
        return [_decode(r) for r in rows]

    def deployment(self, dep_id: int) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM deployments WHERE id = ?", (dep_id,)).fetchone()
        return _decode(row) if row else None

    def trades(self, dep_id: int) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query(
                "SELECT * FROM trades WHERE deployment_id = ? ORDER BY entry_time", c, params=(dep_id,))

    def equity(self, dep_id: int) -> pd.Series:
        with self.conn() as c:
            df = pd.read_sql_query(
                "SELECT datetime, equity FROM equity WHERE deployment_id = ? ORDER BY datetime", c, params=(dep_id,))
        return pd.Series(df["equity"].to_numpy(), index=pd.to_datetime(df["datetime"]), name="equity")

    def events(self, dep_id: int | None = None, limit: int = 50) -> list[dict]:
        with self.conn() as c:
            if dep_id is None:
                rows = c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM events WHERE deployment_id = ? ORDER BY id DESC LIMIT ?",
                                 (dep_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def set_status(self, dep_id: int, status: str, note: str = "") -> None:
        with self.conn() as c:
            c.execute("UPDATE deployments SET status = ?, note = ? WHERE id = ?", (status, note, dep_id))
            c.execute("INSERT INTO events (deployment_id, created_at, kind, message) VALUES (?, ?, ?, ?)",
                      (dep_id, _now(), status, note or f"Deployment {status.lower()}"))


_JSON_COLS = ("params", "cost", "risk", "expected", "metrics", "open_position")


def _decode(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _JSON_COLS:
        d[k] = json.loads(d[k]) if d.get(k) else None
    return d


def _dumps(x) -> str:
    def clean(v):
        if isinstance(v, float):
            return v if v == v and abs(v) != float("inf") else None
        if isinstance(v, dict):
            return {k: clean(i) for k, i in v.items()}
        if isinstance(v, list):
            return [clean(i) for i in v]
        return v
    return json.dumps(clean(x), default=str)


def closed_bars(df: pd.DataFrame) -> pd.DataFrame:
    """Drop the newest bar: TradingView returns the still-forming candle last."""
    return df.iloc[:-1].reset_index(drop=True)


class NotValidated(Exception):
    pass


def deploy(store: PaperStore, report, symbol: str, exchange: str, interval: str, df: pd.DataFrame,
           cost: CostModel, risk: RiskModel | None = None, chat_id: int | None = None,
           initial_equity: float = 10_000.0, force: bool = False) -> int:
    """Start paper trading `report`'s best parameters from the latest closed bar."""
    if report.verdict != "CANDIDATE" and not force:
        raise NotValidated(
            f"{report.strategy} is {report.verdict}: it did not pass the validation gate. "
            "Paper trading is for strategies that passed (add 'force' to override for testing).")
    spec = get_strategy(report.strategy)
    rk = RiskModel(**{**(risk or RiskModel()).__dict__, **spec.risk})
    start = closed_bars(df)["datetime"].iloc[-1]
    expected = {
        "walk_forward": {k: report.wf_metrics.get(k) for k in
                         ("sharpe", "win_rate", "expectancy_r", "max_drawdown", "n_trades", "avg_bars_held")},
        "out_of_sample": {k: report.oos_metrics.get(k) for k in ("sharpe", "win_rate", "expectancy_r")},
        "monte_carlo": report.monte_carlo,
        "test_bars": int(report.wf_metrics.get("bars", 0)),
    }
    with store.conn() as c:
        cur = c.execute(
            """INSERT INTO deployments (chat_id, symbol, exchange, interval, strategy, params, cost, risk,
               initial_equity, start_time, created_at, status, verdict, expected, last_bar, metrics)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (chat_id, symbol, exchange, interval, spec.name, _dumps(report.params), _dumps(asdict(cost)),
             _dumps(asdict(rk)), initial_equity, str(start), _now(), ACTIVE, report.verdict,
             _dumps(expected), str(start), _dumps({})))
        dep_id = cur.lastrowid
        c.execute("INSERT INTO events (deployment_id, created_at, kind, message) VALUES (?, ?, ?, ?)",
                  (dep_id, _now(), "DEPLOYED",
                   f"#{dep_id} {exchange}:{symbol} {interval} {spec.name} {json.dumps(report.params)} "
                   f"paper trading from bar {start}" + (" (forced, not validated)" if force else "")))
    return dep_id


@dataclass
class Event:
    deployment_id: int
    chat_id: int | None
    kind: str
    message: str


def _fmt_px(x: float) -> str:
    return f"{x:.5f}" if abs(x) < 10 else f"{x:,.2f}"


def tick_one(store: PaperStore, dep: dict, loader=None, executor=None) -> list[Event]:
    """Advance one deployment to the latest closed bar; return new events."""
    if dep["status"] != ACTIVE:
        return []
    raw = (loader or load_history)(dep["symbol"], dep["exchange"], dep["interval"], bars=0)
    df = closed_bars(raw)
    start_ts = pd.Timestamp(dep["start_time"])
    start_idx = int(df["datetime"].searchsorted(start_ts, side="left"))
    label = f"#{dep['id']} {dep['exchange']}:{dep['symbol']} {dep['interval']} {dep['strategy']}"
    if start_idx >= len(df) - 1:
        with store.conn() as c:
            c.execute("UPDATE deployments SET last_tick = ? WHERE id = ?", (_now(), dep["id"]))
        return []

    spec = get_strategy(dep["strategy"])
    signals = spec.signals(df, **dep["params"])
    res = run_backtest(df, signals, CostModel(**dep["cost"]), RiskModel(**dep["risk"]),
                       initial_equity=dep["initial_equity"], start=start_idx, close_at_end=False,
                       periods_per_year=bars_per_year(df["datetime"]))

    events: list[Event] = []
    emit = lambda kind, msg: events.append(Event(dep["id"], dep["chat_id"], kind, msg))

    with store.conn() as c:
        known = {(r["entry_time"], r["side"]) for r in
                 c.execute("SELECT entry_time, side FROM trades WHERE deployment_id = ?", (dep["id"],))}
        prev_open = dep["open_position"] or {}
        for t in res.trades:
            if (t.entry_time, t.side) in known:
                continue
            c.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (dep["id"], t.entry_time, t.side, t.exit_time, t.entry_price, t.exit_price, t.qty,
                       t.pnl, t.return_pct, t.r_multiple, t.bars_held, t.exit_reason))
            if prev_open.get("entry_time") != t.entry_time:
                emit("ENTRY", f"{label}: {'LONG' if t.side > 0 else 'SHORT'} filled {_fmt_px(t.entry_price)} "
                              f"at {t.entry_time}")
            emit("EXIT", f"{label}: closed {'LONG' if t.side > 0 else 'SHORT'} at {_fmt_px(t.exit_price)} "
                         f"({t.exit_reason}) · P&L {t.pnl:+,.2f} ({t.r_multiple:+.2f}R)")

        pos = res.open_position
        if pos and pos["entry_time"] != prev_open.get("entry_time"):
            emit("ENTRY", f"{label}: {'LONG' if pos['side'] > 0 else 'SHORT'} filled {_fmt_px(pos['entry_price'])} "
                          f"at {pos['entry_time']} · stop {_fmt_px(pos['stop'])}")

        m = res.metrics
        status, note = ACTIVE, dep.get("note") or ""
        mc_dd = (dep["expected"] or {}).get("monte_carlo", {}).get("max_dd_p95")
        if mc_dd is not None and m["max_drawdown"] < mc_dd:
            status = HALTED
            note = (f"Kill switch: paper drawdown {m['max_drawdown']:.1%} is worse than the "
                    f"backtest's worst-5% Monte Carlo drawdown {mc_dd:.1%}")
            emit("HALTED", f"{label}: {note}. Strategy halted; review before redeploying.")

        c.execute("DELETE FROM equity WHERE deployment_id = ?", (dep["id"],))
        c.executemany("INSERT INTO equity VALUES (?,?,?)",
                      [(dep["id"], str(ts), float(v)) for ts, v in res.equity.items()])
        c.execute("""UPDATE deployments SET last_bar = ?, last_tick = ?, metrics = ?, open_position = ?,
                     status = ?, note = ? WHERE id = ?""",
                  (str(df["datetime"].iloc[-1]), _now(), _dumps(m), _dumps(pos) if pos else None,
                   status, note, dep["id"]))
        c.executemany("INSERT INTO events (deployment_id, created_at, kind, message) VALUES (?, ?, ?, ?)",
                      [(e.deployment_id, _now(), e.kind, e.message) for e in events])

    if dep.get("broker_mirror") and executor is not None:
        # After the commit above: the executor writes to the same SQLite file.
        desired = pos["side"] if pos and status == ACTIVE else 0
        mirrored = mirror_to_broker(store, dep, executor, desired, float(df["close"].iloc[-1]),
                                    pos["stop"] if pos and desired else None, label)
        if mirrored:
            events.append(mirrored)
    return events


def mirror_to_broker(store: PaperStore, dep: dict, executor, desired: int, price: float,
                     stop: float | None, label: str) -> Event | None:
    """Send a paper position change to the broker paper account (once per change, never retried)."""
    if desired == dep.get("broker_target", 0):
        return None
    from trading.execution import Intent
    res = executor.execute(Intent(source=f"paper:#{dep['id']}", symbol=dep["symbol"], target=desired,
                                  price=price, stop=stop, reason=label))
    ev = Event(dep["id"], dep["chat_id"], "BROKER", f"{label}: broker {res.status} — {res.message}")
    with store.conn() as c:
        c.execute("UPDATE deployments SET broker_target = ? WHERE id = ?", (desired, dep["id"]))
        c.execute("INSERT INTO events (deployment_id, created_at, kind, message) VALUES (?, ?, ?, ?)",
                  (dep["id"], _now(), ev.kind, ev.message))
    return ev if res.notify else None


def tick(store: PaperStore, loader=None, executor=None) -> list[Event]:
    """Advance every active deployment. A failure in one never blocks the others."""
    import logging
    events = []
    deps = store.deployments(ACTIVE)
    if executor is None and any(d.get("broker_mirror") for d in deps):
        from trading.execution import Executor
        executor = Executor(store.path)
    for dep in deps:
        try:
            events += tick_one(store, dep, loader, executor)
        except Exception as exc:
            logging.getLogger(__name__).warning("Paper tick failed for #%s: %s", dep["id"], exc)
    return events


def digest(events: list[Event], max_each: int = 6) -> list[Event]:
    """Collapse a burst of fills (e.g. after the bot was offline) into one summary per deployment."""
    out: list[Event] = []
    by_dep: dict[int, list[Event]] = {}
    for e in events:
        by_dep.setdefault(e.deployment_id, []).append(e)
    for dep_id, evs in by_dep.items():
        if len(evs) <= max_each:
            out += evs
            continue
        exits = [e for e in evs if e.kind == "EXIT"]
        keep = [e for e in evs if e.kind in ("HALTED", "BROKER")]
        out.append(Event(dep_id, evs[0].chat_id, "DIGEST",
                         f"#{dep_id}: {len(exits)} trades closed since the last check "
                         f"(latest: {exits[-1].message.split(': ', 1)[-1] if exits else 'none'}). "
                         f"See /paper show {dep_id}."))
        out += keep
    return out


def readiness(dep: dict) -> list[dict]:
    """How a paper deployment compares with what the backtest promised."""
    m = dep["metrics"] or {}
    exp = (dep["expected"] or {}).get("walk_forward", {})
    mc = (dep["expected"] or {}).get("monte_carlo", {})
    days = (pd.Timestamp(dep["last_bar"]) - pd.Timestamp(dep["start_time"])).days if dep.get("last_bar") else 0
    n = m.get("n_trades", 0) or 0
    checks = [
        ("Duration", days >= MIN_PAPER_DAYS, f"{days} of {MIN_PAPER_DAYS}+ days"),
        ("Sample size", n >= MIN_PAPER_TRADES, f"{n} of {MIN_PAPER_TRADES}+ closed trades"),
        ("Expectancy", (m.get("expectancy_r") or 0) > 0,
         f"{(m.get('expectancy_r') or 0):+.2f}R per trade (backtest {(exp.get('expectancy_r') or 0):+.2f}R)"),
        ("Drawdown", mc.get("max_dd_p95") is None or (m.get("max_drawdown") or 0) >= mc["max_dd_p95"],
         f"{(m.get('max_drawdown') or 0):.1%} (limit {(mc.get('max_dd_p95') or 0):.1%})"),
        ("Win rate", n == 0 or abs((m.get("win_rate") or 0) - (exp.get("win_rate") or 0)) <= 0.15,
         f"{(m.get('win_rate') or 0):.0%} vs backtest {(exp.get('win_rate') or 0):.0%} (±15pp)"),
    ]
    out = [{"check": k, "ok": bool(ok), "detail": d} for k, ok, d in checks]
    ready = dep["status"] == ACTIVE and all(c["ok"] for c in out)
    out.append({"check": "Live deployment", "ok": False,
                "detail": "Ready for your review: no broker execution is built yet" if ready
                else "Blocked until every paper check passes"})
    return out


def format_status(deps: list[dict]) -> str:
    """HTML summary of paper deployments for Telegram."""
    import html
    if not deps:
        return "No paper deployments. Start one with <code>/paper add EURUSD 1h breakout</code>."
    lines = ["<b>Paper trading</b>", "<pre>",
             f"{'id':<3}{'market':<15}{'strat':<9}{'status':<8}{'ret':>7}{'DD':>7}{'trd':>4}{'R':>6}"]
    for d in deps:
        m = d["metrics"] or {}
        lines.append(f"{d['id']:<3}{(d['symbol'] + ' ' + d['interval'])[:14]:<15}{d['strategy'][:8]:<9}"
                     f"{d['status'][:7]:<8}{(m.get('total_return') or 0):>7.1%}{(m.get('max_drawdown') or 0):>7.1%}"
                     f"{m.get('n_trades', 0) or 0:>4}{(m.get('expectancy_r') or 0):>6.2f}")
    lines.append("</pre>")
    for d in deps:
        pos = d["open_position"]
        if pos:
            lines.append(f"#{d['id']} open {'LONG' if pos['side'] > 0 else 'SHORT'} {_fmt_px(pos['entry_price'])}, "
                         f"stop {_fmt_px(pos['stop'])}, unrealised {pos['unrealized_pnl']:+,.2f}")
        if d["status"] != ACTIVE and d.get("note"):
            lines.append(f"#{d['id']} {html.escape(d['note'])}")
    lines.append("\nDetails: <code>/paper show ID</code> · readiness needs "
                 f"{MIN_PAPER_DAYS}+ days and {MIN_PAPER_TRADES}+ trades")
    return "\n".join(lines)


def format_detail(store: PaperStore, dep: dict) -> str:
    import html
    e = html.escape
    lines = [f"<b>#{dep['id']} {e(dep['exchange'])}:{e(dep['symbol'])} {e(dep['interval'])} "
             f"{e(dep['strategy'])}</b> — {dep['status']}",
             f"Params <code>{e(json.dumps(dep['params']))}</code> · since {e(dep['start_time'])}",
             "", "<b>Paper vs backtest</b>"]
    for c in readiness(dep):
        lines.append(f"{'✅' if c['ok'] else '⏳' if c['check'] != 'Live deployment' else '⛔'} "
                     f"{c['check']}: {e(c['detail'])}")
    tr = store.trades(dep["id"]).tail(5)
    if not tr.empty:
        lines += ["", "<b>Last trades</b>", "<pre>"]
        for _, t in tr.iterrows():
            lines.append(f"{str(t['exit_time'])[:16]} {'L' if t['side'] > 0 else 'S'} "
                         f"{t['pnl']:+9.2f} {t['r_multiple']:+5.2f}R {t['exit_reason']}")
        lines.append("</pre>")
    return "\n".join(lines)
