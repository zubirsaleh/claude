"""
Broker adapters for *paper / practice* accounts only.

  SimBroker      local simulated account (SQLite) — default, no signup needed
  AlpacaPaper    Alpaca paper trading: US stocks + crypto
  OandaPractice  OANDA fxTrade Practice: FX + metals

Every adapter talks to its broker's paper host, which is fixed in code. A live
host is refused even if passed explicitly: live trading stays blocked until a
strategy has passed paper trading and someone deliberately changes this file.
"""
from __future__ import annotations

import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

ALPACA_PAPER_HOST = "https://paper-api.alpaca.markets"
OANDA_PRACTICE_HOST = "https://api-fxpractice.oanda.com"
LIVE_HOSTS = {"api.alpaca.markets", "api-fxtrade.oanda.com"}

FX_CCY = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "XAU", "XAG", "SGD", "HKD", "NOK", "SEK"}
CRYPTO_QUOTES = ("USDT", "USDC", "USD")


class BrokerError(Exception):
    pass


@dataclass
class Account:
    broker: str
    equity: float
    cash: float
    currency: str = "USD"


@dataclass
class Position:
    symbol: str          # our symbol, e.g. EURUSD / BTCUSDT / AAPL
    units: float         # signed: + long, - short
    avg_price: float
    unrealized_pnl: float = 0.0


@dataclass
class Fill:
    symbol: str
    units: float         # signed quantity filled
    price: float
    order_id: str


def is_fx(symbol: str) -> bool:
    s = symbol.upper()
    return len(s) == 6 and s[:3] in FX_CCY and s[3:] in FX_CCY


def is_crypto(symbol: str) -> bool:
    s = symbol.upper()
    return not is_fx(s) and any(s.endswith(q) and len(s) > len(q) + 1 for q in CRYPTO_QUOTES)


def _check_paper_host(url: str, expected: str) -> str:
    host = urlparse(url).hostname or ""
    if host in LIVE_HOSTS or url.rstrip("/") != expected:
        raise BrokerError(f"Refusing broker host {host!r}: only the paper/practice host {expected} is allowed")
    return url.rstrip("/")


# ── Simulated broker ──────────────────────────────────────────────────────────

class SimBroker:
    """Fills market orders at the reference price ± slippage, charging commission."""

    name = "sim"

    def __init__(self, path: str | Path | None = None, starting_cash: float = 100_000.0,
                 fee_bps: float = 5.0, slippage_bps: float = 2.0):
        from trading.paper import DEFAULT_DB
        self.path = Path(path or os.getenv("PAPER_DB") or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fee, self.slip = fee_bps / 1e4, slippage_bps / 1e4
        with self._conn() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS sim_account (id INTEGER PRIMARY KEY CHECK (id = 1), cash REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS sim_positions (symbol TEXT PRIMARY KEY, units REAL NOT NULL,
                                                          avg_price REAL NOT NULL, last_price REAL NOT NULL);
            """)
            c.execute("INSERT OR IGNORE INTO sim_account (id, cash) VALUES (1, ?)", (starting_cash,))

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def account(self) -> Account:
        with self._conn() as c:
            cash = c.execute("SELECT cash FROM sim_account WHERE id = 1").fetchone()[0]
            mtm = sum(u * p for u, p in c.execute("SELECT units, last_price FROM sim_positions"))
        return Account(self.name, equity=cash + mtm, cash=cash)

    def positions(self) -> list[Position]:
        with self._conn() as c:
            rows = c.execute("SELECT symbol, units, avg_price, last_price FROM sim_positions").fetchall()
        return [Position(s, u, a, u * (p - a)) for s, u, a, p in rows]

    def position(self, symbol: str) -> Position | None:
        return next((p for p in self.positions() if p.symbol == symbol.upper()), None)

    def market_order(self, symbol: str, units: float, price: float | None = None, stop: float | None = None,
                     client_id: str | None = None) -> Fill:
        symbol = symbol.upper()
        if not price or price <= 0:
            with self._conn() as c:
                row = c.execute("SELECT last_price FROM sim_positions WHERE symbol = ?", (symbol,)).fetchone()
            if not row:
                raise BrokerError("SimBroker needs a reference price to fill a market order")
            price = row[0]
        fp = price * (1 + self.slip) if units > 0 else price * (1 - self.slip)
        with self._conn() as c:
            row = c.execute("SELECT units, avg_price FROM sim_positions WHERE symbol = ?", (symbol,)).fetchone()
            old, avg = row if row else (0.0, 0.0)
            new = old + units
            if abs(new) < 1e-12:
                c.execute("DELETE FROM sim_positions WHERE symbol = ?", (symbol,))
            else:
                if old == 0 or (old > 0) != (new > 0):
                    avg = fp                                    # fresh or flipped position
                elif (old > 0) == (units > 0):
                    avg = (old * avg + units * fp) / new        # added to the position
                c.execute("INSERT OR REPLACE INTO sim_positions VALUES (?, ?, ?, ?)", (symbol, new, avg, fp))
            c.execute("UPDATE sim_account SET cash = cash - ? - ? WHERE id = 1",
                      (units * fp, abs(units * fp) * self.fee))
        return Fill(symbol, units, fp, client_id or uuid.uuid4().hex[:12])

    def close_position(self, symbol: str, price: float | None = None, client_id: str | None = None) -> Fill | None:
        pos = self.position(symbol)
        return self.market_order(symbol, -pos.units, price, client_id=client_id) if pos else None

    def mark(self, symbol: str, price: float) -> None:
        with self._conn() as c:
            c.execute("UPDATE sim_positions SET last_price = ? WHERE symbol = ?", (price, symbol.upper()))


# ── Alpaca paper ──────────────────────────────────────────────────────────────

def alpaca_symbol(symbol: str) -> str:
    s = symbol.upper()
    if is_crypto(s):
        base = next(s[: -len(q)] for q in CRYPTO_QUOTES if s.endswith(q))
        return f"{base}/USD"
    return s


class AlpacaPaper:
    name = "alpaca"

    def __init__(self, key_id: str | None = None, secret: str | None = None, base_url: str = ALPACA_PAPER_HOST,
                 transport: httpx.BaseTransport | None = None):
        key_id = key_id or os.getenv("ALPACA_API_KEY_ID", "")
        secret = secret or os.getenv("ALPACA_API_SECRET_KEY", "")
        if not key_id or not secret:
            raise BrokerError("Set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY (paper keys)")
        self.http = httpx.Client(base_url=_check_paper_host(base_url, ALPACA_PAPER_HOST), timeout=15,
                                 headers={"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret},
                                 transport=transport)
        self._symbols: dict[str, str] = {}

    def _req(self, method: str, path: str, **kw):
        r = self.http.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            raise BrokerError(f"Alpaca {r.status_code}: {msg}")
        return r.json() if r.content else None

    def account(self) -> Account:
        a = self._req("GET", "/v2/account")
        return Account(self.name, equity=float(a["equity"]), cash=float(a["cash"]), currency=a.get("currency", "USD"))

    def positions(self) -> list[Position]:
        out = []
        for p in self._req("GET", "/v2/positions"):
            qty = abs(float(p["qty"])) * (-1 if p.get("side") == "short" else 1)
            sym = p["symbol"].replace("/", "")
            out.append(Position(self._symbols.get(sym, sym), qty, float(p["avg_entry_price"]),
                                float(p.get("unrealized_pl") or 0)))
        return out

    def position(self, symbol: str) -> Position | None:
        target = alpaca_symbol(symbol).replace("/", "")
        return next((p for p in self.positions() if alpaca_symbol(p.symbol).replace("/", "") == target), None)

    def market_order(self, symbol: str, units: float, price: float | None = None, stop: float | None = None,
                     client_id: str | None = None) -> Fill:
        sym = alpaca_symbol(symbol)
        self._symbols[sym.replace("/", "")] = symbol.upper()
        body = {"symbol": sym, "qty": f"{abs(units):.6g}", "side": "buy" if units > 0 else "sell",
                "type": "market", "time_in_force": "gtc" if is_crypto(symbol) else "day"}
        if client_id:
            body["client_order_id"] = client_id[:128]
        o = self._req("POST", "/v2/orders", json=body)
        filled = float(o.get("filled_avg_price") or 0) or (price or 0)
        return Fill(symbol.upper(), units, filled, o["id"])

    def close_position(self, symbol: str, price: float | None = None, client_id: str | None = None) -> Fill | None:
        pos = self.position(symbol)
        if not pos:
            return None
        o = self._req("DELETE", f"/v2/positions/{alpaca_symbol(symbol).replace('/', '')}")
        return Fill(symbol.upper(), -pos.units, float(o.get("filled_avg_price") or 0) or (price or 0), o.get("id", ""))


# ── OANDA practice ────────────────────────────────────────────────────────────

def oanda_instrument(symbol: str) -> str:
    s = symbol.upper()
    if not is_fx(s):
        raise BrokerError(f"{symbol} is not an FX/metal pair OANDA can trade (e.g. EURUSD, XAUUSD)")
    return f"{s[:3]}_{s[3:]}"


class OandaPractice:
    name = "oanda"

    def __init__(self, token: str | None = None, account_id: str | None = None,
                 base_url: str = OANDA_PRACTICE_HOST, transport: httpx.BaseTransport | None = None):
        token = token or os.getenv("OANDA_API_TOKEN", "")
        self.account_id = account_id or os.getenv("OANDA_ACCOUNT_ID", "")
        if not token or not self.account_id:
            raise BrokerError("Set OANDA_API_TOKEN and OANDA_ACCOUNT_ID (fxTrade Practice account)")
        self.http = httpx.Client(base_url=_check_paper_host(base_url, OANDA_PRACTICE_HOST), timeout=15,
                                 headers={"Authorization": f"Bearer {token}"}, transport=transport)

    def _req(self, method: str, path: str, **kw):
        r = self.http.request(method, f"/v3/accounts/{self.account_id}{path}", **kw)
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            raise BrokerError(f"OANDA {r.status_code}: {data.get('errorMessage', r.text)}")
        return data

    def account(self) -> Account:
        a = self._req("GET", "/summary")["account"]
        return Account(self.name, equity=float(a["NAV"]), cash=float(a["balance"]), currency=a.get("currency", "USD"))

    def positions(self) -> list[Position]:
        out = []
        for p in self._req("GET", "/openPositions")["positions"]:
            for side in ("long", "short"):
                units = float(p[side]["units"])
                if units:
                    out.append(Position(p["instrument"].replace("_", ""), units,
                                        float(p[side].get("averagePrice", 0)), float(p[side].get("unrealizedPL", 0))))
        return out

    def position(self, symbol: str) -> Position | None:
        return next((p for p in self.positions() if p.symbol == symbol.upper()), None)

    def market_order(self, symbol: str, units: float, price: float | None = None, stop: float | None = None,
                     client_id: str | None = None) -> Fill:
        order = {"type": "MARKET", "instrument": oanda_instrument(symbol), "units": str(int(round(units))),
                 "timeInForce": "FOK", "positionFill": "DEFAULT"}
        if stop:
            order["stopLossOnFill"] = {"price": f"{stop:.5f}"}
        if client_id:
            order["clientExtensions"] = {"id": client_id[:128]}
        data = self._req("POST", "/orders", json={"order": order})
        fill = data.get("orderFillTransaction")
        if not fill:
            reason = (data.get("orderCancelTransaction") or {}).get("reason", "not filled")
            raise BrokerError(f"OANDA order cancelled: {reason}")
        return Fill(symbol.upper(), float(fill["units"]), float(fill["price"]), fill["id"])

    def close_position(self, symbol: str, price: float | None = None, client_id: str | None = None) -> Fill | None:
        pos = self.position(symbol)
        if not pos:
            return None
        side = "longUnits" if pos.units > 0 else "shortUnits"
        data = self._req("PUT", f"/positions/{oanda_instrument(symbol)}/close", json={side: "ALL"})
        fill = data.get("longOrderFillTransaction") or data.get("shortOrderFillTransaction") or {}
        return Fill(symbol.upper(), -pos.units, float(fill.get("price", price or 0)), fill.get("id", ""))


# ── Routing ───────────────────────────────────────────────────────────────────

def broker_for(symbol: str, mode: str | None = None):
    """
    BROKER=sim (default) | alpaca | oanda | auto.
    auto sends FX/metals to OANDA and everything else (stocks, crypto) to Alpaca.
    """
    mode = (mode or os.getenv("BROKER", "sim")).lower()
    if mode == "sim":
        return SimBroker()
    if mode == "alpaca":
        return AlpacaPaper()
    if mode == "oanda":
        return OandaPractice()
    if mode == "auto":
        return OandaPractice() if is_fx(symbol) else AlpacaPaper()
    raise BrokerError(f"Unknown BROKER={mode!r}; use sim, alpaca, oanda or auto")
