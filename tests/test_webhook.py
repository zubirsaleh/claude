import asyncio
import json

import pandas as pd
import pytest
from aiohttp.test_utils import TestClient, TestServer

from trading.brokers import SimBroker
from trading.execution import Executor, RiskLimits
from trading.webhook import AlertError, AlertStore, WebhookConfig, make_app, parse_alert, process

SECRET = "s3cret-s3cret-s3cret"
NOW = pd.Timestamp("2026-12-12T10:00:00Z")


def body(**kw):
    d = {"secret": SECRET, "symbol": "EURUSD", "exchange": "OANDA", "interval": "60",
         "position": "long", "price": 1.08, "time": "2026-12-12T09:59:30Z", "strategy": "breakout"}
    d.update(kw)
    return json.dumps({k: v for k, v in d.items() if v is not None}).encode()


def test_parse_valid_alert():
    a = parse_alert(body(), SECRET, now=NOW)
    assert (a.symbol, a.exchange, a.interval, a.target, a.price, a.strategy) == \
        ("EURUSD", "OANDA", "1h", 1, 1.08, "breakout")
    assert "LONG OANDA:EURUSD" in a.describe()


@pytest.mark.parametrize("kw,status", [
    ({"secret": "wrong"}, 401),
    ({"secret": None}, 401),
    ({"position": "moon"}, 400),
    ({"position": None}, 400),
    ({"symbol": "EUR USD"}, 400),
    ({"price": "abc"}, 400),
    ({"price": 0}, 400),
    ({"time": "2026-12-12T09:50:00Z"}, 422),       # 10 minutes old
    ({"time": "2026-12-12T10:05:00Z"}, 422),       # from the future
    ({"time": "yesterday-ish"}, 400),
])
def test_parse_rejections(kw, status):
    with pytest.raises(AlertError) as e:
        parse_alert(body(**kw), SECRET, now=NOW)
    assert e.value.status == status


def test_parse_non_json_and_unconfigured():
    with pytest.raises(AlertError) as e:
        parse_alert(b"BUY EURUSD", SECRET, now=NOW)
    assert e.value.status == 400
    with pytest.raises(AlertError) as e:
        parse_alert(body(), "", now=NOW)
    assert e.value.status == 503


@pytest.mark.parametrize("word,target", [("long", 1), ("buy", 1), ("short", -1), ("sell", -1),
                                         ("flat", 0), ("close", 0), ("FLAT", 0)])
def test_position_words(word, target):
    assert parse_alert(body(position=word), SECRET, now=NOW).target == target


def test_tradingview_placeholders_are_normalised():
    a = parse_alert(body(symbol="OANDA:EURUSD", interval="240", stop="1.07"), SECRET, now=NOW)
    assert a.symbol == "EURUSD" and a.interval == "4h" and a.stop == 1.07
    assert parse_alert(body(interval="D"), SECRET, now=NOW).interval == "1d"


def test_dedupe_key_ignores_secret_but_not_content():
    a = parse_alert(body(), SECRET, now=NOW)
    assert a.key == parse_alert(body(), SECRET, now=NOW).key
    assert a.key != parse_alert(body(position="short"), SECRET, now=NOW).key
    assert SECRET not in json.dumps(a.__dict__)


# ── HTTP layer ────────────────────────────────────────────────────────────────

def run_client(cfg, store, on_accepted, fn):
    async def go():
        async with TestClient(TestServer(make_app(cfg, store, on_accepted))) as client:
            return await fn(client)
    return asyncio.run(go())


def fresh_body(**kw):
    return body(time=pd.Timestamp.now(tz="UTC").isoformat(), **kw)


@pytest.fixture
def store(tmp_path):
    return AlertStore(tmp_path / "paper.db")


def test_http_accepts_then_dedupes(store):
    got = []

    async def on_accepted(alert, alert_id):
        got.append((alert.symbol, alert_id))

    payload = fresh_body()

    async def fn(client):
        r1 = await client.post("/webhook/tradingview", data=payload)
        r2 = await client.post("/webhook/tradingview", data=payload)
        await asyncio.sleep(0.05)
        return r1.status, await r1.json(), await r2.json()

    s, j1, j2 = run_client(WebhookConfig(SECRET), store, on_accepted, fn)
    assert s == 200 and j1["status"] == "accepted" and j2["status"] == "duplicate"
    assert got == [("EURUSD", j1["id"])]


def test_http_rejections_do_not_store_payload(store):
    async def fn(client):
        r = await client.post("/webhook/tradingview", data=fresh_body(secret="guess-123"))
        return r.status

    assert run_client(WebhookConfig(SECRET), store, None, fn) == 401
    row = store.recent().iloc[0]
    assert row["status"] == "REJECTED" and row["alert"] is None


def test_http_ip_allowlist_and_proxy_header(store):
    async def noop(*a):
        pass

    async def fn(client):
        blocked = await client.post("/webhook/tradingview", data=fresh_body())
        ok = await client.post("/webhook/tradingview", data=fresh_body(strategy="x"),
                               headers={"X-Forwarded-For": "1.2.3.4, 52.89.214.238"})
        spoof = await client.post("/webhook/tradingview", data=fresh_body(strategy="y"),
                                  headers={"X-Forwarded-For": "52.89.214.238, 9.9.9.9"})
        return blocked.status, ok.status, spoof.status

    cfg = WebhookConfig(SECRET, allowed_ips=frozenset({"52.89.214.238"}), trust_proxy=True)
    assert run_client(cfg, store, noop, fn) == (403, 200, 403)


def test_http_rate_limit(store):
    async def noop(*a):
        pass

    async def fn(client):
        codes = []
        for i in range(4):
            r = await client.post("/webhook/tradingview", data=fresh_body(strategy=f"s{i}"))
            codes.append(r.status)
        return codes

    assert run_client(WebhookConfig(SECRET, rate_per_min=3), store, noop, fn) == [200, 200, 200, 429]


def test_http_body_too_large(store):
    async def fn(client):
        r = await client.post("/webhook/tradingview", data=b"x" * 20_000)
        return r.status

    assert run_client(WebhookConfig(SECRET), store, None, fn) == 413


def test_end_to_end_alert_to_broker_order(tmp_path):
    """TradingView alert -> webhook -> risk check -> sim broker fill -> journal."""
    db = tmp_path / "paper.db"
    sim = SimBroker(db, starting_cash=100_000, fee_bps=0, slippage_bps=0)
    ex = Executor(db, RiskLimits(), broker_factory=lambda s: sim)
    store = AlertStore(db)
    results = []

    async def on_accepted(alert, alert_id):
        res = await asyncio.to_thread(process, alert, ex)
        store.update(alert_id, res.status, res.message)
        results.append(res)

    async def fn(client):
        await client.post("/webhook/tradingview", data=fresh_body(price=1.08, stop=1.07))
        await asyncio.sleep(0.3)
        await client.post("/webhook/tradingview", data=fresh_body(position="flat", price=1.09))
        await asyncio.sleep(0.3)

    run_client(WebhookConfig(SECRET), store, on_accepted, fn)
    assert [r.status for r in results] == ["FILLED", "FILLED"]
    assert sim.position("EURUSD") is None
    assert sim.account().equity == pytest.approx(100_000 + 92_592.59 * 0.01, rel=1e-3)  # 1x-capped size
    assert list(store.recent()["status"]) == ["FILLED", "FILLED"]
    assert ex.orders().iloc[0]["source"] == "webhook:breakout"
