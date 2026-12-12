"""
TradingView webhook receiver.

TradingView POSTs the alert's message text to your URL. It cannot add headers,
so the shared secret travels inside the JSON body. Recommended alert message
(for a Pine *strategy*; `market_position` is already a target position):

    {"secret": "<WEBHOOK_SECRET>", "symbol": "{{ticker}}", "exchange": "{{exchange}}",
     "interval": "{{interval}}", "position": "{{strategy.market_position}}",
     "price": {{close}}, "time": "{{timenow}}", "strategy": "breakout"}

Optional fields: "stop" (protective stop price). For indicator alerts use
"position": "long" | "short" | "flat" (or "action": "buy" | "sell" | "close").

Checks, in order: IP allowlist (optional) → size → JSON → secret (constant
time) → schema → staleness → duplicate → rate limit. The HTTP reply goes back
immediately; execution happens afterwards so TradingView never times out.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

MAX_BODY = 8 * 1024
SYMBOL_RE = re.compile(r"^[A-Z0-9._!-]{1,30}$")
TV_INTERVALS = {"1": "1m", "3": "3m", "5": "5m", "15": "15m", "30": "30m", "60": "1h", "120": "2h",
                "240": "4h", "D": "1d", "1D": "1d", "W": "1w", "1W": "1w", "M": "1M", "1M": "1M"}
ALERT_TEMPLATE = (
    '{"secret": "<WEBHOOK_SECRET>", "symbol": "{{ticker}}", "exchange": "{{exchange}}", '
    '"interval": "{{interval}}", "position": "{{strategy.market_position}}", '
    '"price": {{close}}, "time": "{{timenow}}", "strategy": "breakout"}'
)
TARGETS = {"long": 1, "buy": 1, "short": -1, "sell": -1, "flat": 0, "close": 0, "exit": 0}


class AlertError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Alert:
    symbol: str
    exchange: str
    interval: str
    target: int
    price: float
    stop: float | None
    strategy: str
    time: str | None
    key: str

    def describe(self) -> str:
        side = {1: "LONG", -1: "SHORT", 0: "FLAT"}[self.target]
        ex = f"{self.exchange}:" if self.exchange else ""
        return f"{self.strategy} → {side} {ex}{self.symbol} {self.interval} @ {self.price:g}"


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def parse_alert(body: bytes, secret: str, now: pd.Timestamp | None = None, max_age_s: int = 120) -> Alert:
    if not secret:
        raise AlertError(503, "webhook secret not configured")
    if len(body) > MAX_BODY:
        raise AlertError(413, "body too large")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AlertError(400, "body is not JSON — paste the JSON template into the alert message") from None
    if not isinstance(data, dict):
        raise AlertError(400, "body must be a JSON object")
    if not hmac.compare_digest(str(data.get("secret", "")).encode(), secret.encode()):
        raise AlertError(401, "bad secret")

    symbol = str(data.get("symbol", "")).upper().split(":")[-1]
    if not SYMBOL_RE.match(symbol):
        raise AlertError(400, "missing or invalid symbol")
    exchange = str(data.get("exchange", "")).upper()
    if exchange and not SYMBOL_RE.match(exchange):
        raise AlertError(400, "invalid exchange")
    word = str(data.get("position") or data.get("action") or "").strip().lower()
    if word not in TARGETS:
        raise AlertError(400, f"position/action must be one of {sorted(TARGETS)}")
    try:
        price = float(data.get("price") or 0)
        stop = float(data["stop"]) if data.get("stop") not in (None, "") else None
    except (TypeError, ValueError):
        raise AlertError(400, "price/stop must be numbers") from None
    if price <= 0:
        raise AlertError(400, "price must be a positive number (use {{close}})")
    strategy = re.sub(r"[^A-Za-z0-9._-]", "", str(data.get("strategy") or "tradingview"))[:40] or "tradingview"
    iv_raw = str(data.get("interval", ""))
    interval = TV_INTERVALS.get(iv_raw.upper(), iv_raw)[:4]

    now = now or _now()
    ts = data.get("time")
    if ts:
        try:
            t = pd.Timestamp(ts)
            t = t.tz_localize("UTC") if t.tzinfo is None else t
        except (ValueError, TypeError):
            raise AlertError(400, "time must be ISO-8601 (use {{timenow}})") from None
        age = (now - t).total_seconds()
        if age > max_age_s:
            raise AlertError(422, f"stale alert ({age:.0f}s old, max {max_age_s}s)")
        if age < -60:
            raise AlertError(422, "alert time is in the future — check the server clock")

    canon = {k: v for k, v in data.items() if k != "secret"}
    bucket = str(ts) if ts else str(now.floor("min"))  # no timestamp: dedupe within the minute
    key = hashlib.sha256((json.dumps(canon, sort_keys=True) + bucket).encode()).hexdigest()[:32]
    return Alert(symbol, exchange, interval, TARGETS[word], price, stop, strategy, str(ts) if ts else None, key)


class AlertStore:
    def __init__(self, db: str | Path | None = None):
        from trading.paper import DEFAULT_DB
        self.path = Path(db or os.getenv("PAPER_DB") or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS webhook_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL, key TEXT UNIQUE,
                remote TEXT, alert TEXT, status TEXT NOT NULL, message TEXT)""")

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def add(self, alert: Alert | None, remote: str, status: str, message: str = "") -> int | None:
        """Record an alert. Returns None if this alert key was already seen (duplicate)."""
        with self._conn() as c:
            try:
                cur = c.execute(
                    "INSERT INTO webhook_alerts (received_at, key, remote, alert, status, message) VALUES (?,?,?,?,?,?)",
                    (_now().isoformat(timespec="seconds"), alert.key if alert else None, remote,
                     json.dumps(asdict(alert)) if alert else None, status, message))
            except sqlite3.IntegrityError:
                return None
            return cur.lastrowid

    def update(self, alert_id: int, status: str, message: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE webhook_alerts SET status = ?, message = ? WHERE id = ?", (status, message, alert_id))

    def recent_count(self, seconds: int = 60) -> int:
        since = (_now() - pd.Timedelta(seconds=seconds)).isoformat(timespec="seconds")
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM webhook_alerts WHERE received_at >= ? AND status != 'REJECTED'",
                             (since,)).fetchone()[0]

    def recent(self, limit: int = 50) -> pd.DataFrame:
        with self._conn() as c:
            return pd.read_sql_query("SELECT id, received_at, remote, status, message, alert FROM webhook_alerts "
                                     "ORDER BY id DESC LIMIT ?", c, params=(limit,))


def process(alert: Alert, executor) -> "object":
    """Turn an accepted alert into an order on the paper broker (runs in a worker thread)."""
    from trading.execution import Intent
    return executor.execute(Intent(source=f"webhook:{alert.strategy}", symbol=alert.symbol, target=alert.target,
                                   price=alert.price, stop=alert.stop, reason=f"TradingView alert {alert.time or ''}"))


@dataclass
class WebhookConfig:
    secret: str
    max_age_s: int = 120
    rate_per_min: int = 30
    allowed_ips: frozenset = frozenset()
    trust_proxy: bool = False
    path: str = "/webhook/tradingview"

    @classmethod
    def from_env(cls) -> "WebhookConfig":
        g = os.getenv
        ips = frozenset(i.strip() for i in g("WEBHOOK_ALLOWED_IPS", "").split(",") if i.strip())
        return cls(secret=g("WEBHOOK_SECRET", ""), max_age_s=int(g("WEBHOOK_MAX_AGE", 120)),
                   rate_per_min=int(g("WEBHOOK_RATE_PER_MIN", 30)), allowed_ips=ips,
                   trust_proxy=g("WEBHOOK_TRUST_PROXY", "0") == "1")


def client_ip(request, trust_proxy: bool) -> str:
    if trust_proxy:
        # The right-most X-Forwarded-For entry is the one our own reverse proxy appended.
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[-1].strip()
    return request.remote or ""


def make_app(cfg: WebhookConfig, store: AlertStore, on_accepted):
    """aiohttp app. `on_accepted(alert, alert_id)` is awaited in a background task."""
    import asyncio
    from aiohttp import web

    tasks: set = set()

    async def receive(request: "web.Request") -> "web.Response":
        ip = client_ip(request, cfg.trust_proxy)
        if cfg.allowed_ips and ip not in cfg.allowed_ips:
            logger.warning("Webhook from non-allowlisted IP %s", ip)
            return web.json_response({"error": "forbidden"}, status=403)
        body = await request.content.read(MAX_BODY + 1)
        try:
            alert = parse_alert(body, cfg.secret, max_age_s=cfg.max_age_s)
        except AlertError as exc:
            # Never store or echo the body of a rejected request: it may hold a guessed secret.
            store.add(None, ip, "REJECTED", str(exc))
            logger.warning("Webhook rejected from %s: %s", ip, exc)
            return web.json_response({"error": str(exc)}, status=exc.status)
        if store.recent_count() >= cfg.rate_per_min:
            store.add(None, ip, "REJECTED", "rate limited")
            return web.json_response({"error": "rate limited"}, status=429)
        alert_id = store.add(alert, ip, "ACCEPTED")
        if alert_id is None:
            return web.json_response({"status": "duplicate"})
        task = asyncio.create_task(on_accepted(alert, alert_id))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return web.json_response({"status": "accepted", "id": alert_id})

    async def health(_request) -> "web.Response":
        return web.json_response({"status": "ok"})

    app = web.Application(client_max_size=MAX_BODY + 1)
    app.router.add_post(cfg.path, receive)
    app.router.add_get("/health", health)
    return app


async def start_server(cfg: WebhookConfig, store: AlertStore, on_accepted, host: str, port: int):
    from aiohttp import web
    if len(cfg.secret) < 16:
        raise ValueError("WEBHOOK_SECRET must be at least 16 characters")
    runner = web.AppRunner(make_app(cfg, store, on_accepted), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    logger.info("TradingView webhook listening on http://%s:%s%s", host, port, cfg.path)
    return runner


def _main() -> None:
    """Run the receiver without Telegram: `python -m trading.webhook` (logs results only)."""
    import asyncio
    from dotenv import load_dotenv
    from trading.execution import Executor

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg, store, ex = WebhookConfig.from_env(), AlertStore(), Executor()

    async def on_accepted(alert: Alert, alert_id: int) -> None:
        res = await asyncio.to_thread(process, alert, ex)
        store.update(alert_id, res.status, res.message)
        logger.info("%s: %s — %s", alert.describe(), res.status, res.message)

    async def run() -> None:
        await start_server(cfg, store, on_accepted, os.getenv("WEBHOOK_HOST", "127.0.0.1"),
                           int(os.getenv("WEBHOOK_PORT", 8080)))
        await asyncio.Event().wait()

    asyncio.run(run())


if __name__ == "__main__":
    _main()
