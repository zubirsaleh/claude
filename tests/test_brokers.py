import json

import httpx
import pytest

from trading.brokers import (AlpacaPaper, BrokerError, OandaPractice, SimBroker, alpaca_symbol, broker_for,
                             is_crypto, is_fx, oanda_instrument)


class Recorder:
    """httpx MockTransport that records requests and replies from a route table."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, dict(request.headers), body))
        status, payload = self.routes[(request.method, request.url.path)]
        return httpx.Response(status, json=payload)


def test_symbol_classification_and_mapping():
    assert is_fx("EURUSD") and is_fx("xauusd") and not is_fx("BTCUSD")
    assert is_crypto("BTCUSDT") and is_crypto("ETHUSD") and not is_crypto("AAPL") and not is_crypto("EURUSD")
    assert alpaca_symbol("BTCUSDT") == "BTC/USD" and alpaca_symbol("aapl") == "AAPL"
    assert oanda_instrument("EURUSD") == "EUR_USD"
    with pytest.raises(BrokerError):
        oanda_instrument("AAPL")


@pytest.mark.parametrize("cls,kw,live", [
    (AlpacaPaper, {"key_id": "k", "secret": "s"}, "https://api.alpaca.markets"),
    (OandaPractice, {"token": "t", "account_id": "101-1"}, "https://api-fxtrade.oanda.com"),
])
def test_live_hosts_are_refused(cls, kw, live):
    with pytest.raises(BrokerError, match="Refusing"):
        cls(base_url=live, **kw)
    with pytest.raises(BrokerError, match="Refusing"):
        cls(base_url="https://evil.example.com", **kw)


def test_missing_credentials_are_explained(monkeypatch):
    for v in ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "OANDA_API_TOKEN", "OANDA_ACCOUNT_ID"):
        monkeypatch.delenv(v, raising=False)
    with pytest.raises(BrokerError, match="ALPACA_API_KEY_ID"):
        AlpacaPaper()
    with pytest.raises(BrokerError, match="OANDA_API_TOKEN"):
        OandaPractice()


def test_alpaca_requests_match_api():
    rec = Recorder({
        ("GET", "/v2/account"): (200, {"equity": "100000.5", "cash": "90000", "currency": "USD"}),
        ("POST", "/v2/orders"): (200, {"id": "ord-1", "filled_avg_price": None}),
        ("GET", "/v2/positions"): (200, [{"symbol": "BTCUSD", "qty": "-0.5", "side": "short",
                                         "avg_entry_price": "60000", "unrealized_pl": "12.5"}]),
    })
    b = AlpacaPaper("KEY", "SECRET", transport=httpx.MockTransport(rec))
    acct = b.account()
    assert acct.equity == 100000.5 and acct.broker == "alpaca"
    _, _, headers, _ = rec.calls[0]
    assert headers["apca-api-key-id"] == "KEY" and headers["apca-api-secret-key"] == "SECRET"

    fill = b.market_order("BTCUSDT", -0.5, price=60000, client_id="open-1")
    _, path, _, body = rec.calls[-1]
    assert body == {"symbol": "BTC/USD", "qty": "0.5", "side": "sell", "type": "market",
                    "time_in_force": "gtc", "client_order_id": "open-1"}
    assert fill.price == 60000 and fill.order_id == "ord-1"  # unfilled yet: reference price reported

    b.market_order("AAPL", 3, price=200)
    assert rec.calls[-1][3]["time_in_force"] == "day" and rec.calls[-1][3]["side"] == "buy"

    pos = b.position("BTCUSDT")
    assert pos.units == -0.5 and pos.symbol == "BTCUSDT"


def test_alpaca_error_message_surfaces():
    rec = Recorder({("POST", "/v2/orders"): (403, {"message": "insufficient buying power"})})
    b = AlpacaPaper("k", "s", transport=httpx.MockTransport(rec))
    with pytest.raises(BrokerError, match="insufficient buying power"):
        b.market_order("AAPL", 1)


def test_oanda_requests_match_api():
    acct = "/v3/accounts/101-001-1"
    rec = Recorder({
        ("GET", f"{acct}/summary"): (200, {"account": {"NAV": "50000", "balance": "49900", "currency": "USD"}}),
        ("POST", f"{acct}/orders"): (201, {"orderFillTransaction": {"id": "77", "units": "-1500", "price": "1.08010"}}),
        ("GET", f"{acct}/openPositions"): (200, {"positions": [
            {"instrument": "EUR_USD", "long": {"units": "0"},
             "short": {"units": "-1500", "averagePrice": "1.08010", "unrealizedPL": "-0.3"}}]}),
        ("PUT", f"{acct}/positions/EUR_USD/close"): (200, {"shortOrderFillTransaction": {"id": "78", "price": "1.07"}}),
    })
    b = OandaPractice("TOKEN", "101-001-1", transport=httpx.MockTransport(rec))
    assert b.account().equity == 50000
    assert rec.calls[0][2]["authorization"] == "Bearer TOKEN"

    fill = b.market_order("EURUSD", -1500.4, stop=1.09, client_id="open-9")
    order = rec.calls[-1][3]["order"]
    assert order == {"type": "MARKET", "instrument": "EUR_USD", "units": "-1500", "timeInForce": "FOK",
                     "positionFill": "DEFAULT", "stopLossOnFill": {"price": "1.09000"},
                     "clientExtensions": {"id": "open-9"}}
    assert fill.units == -1500 and fill.price == 1.0801

    assert b.position("EURUSD").units == -1500
    close = b.close_position("EURUSD")
    assert rec.calls[-1][3] == {"shortUnits": "ALL"} and close.price == 1.07


def test_oanda_cancelled_order_is_an_error():
    rec = Recorder({("POST", "/v3/accounts/A/orders"): (201, {"orderCancelTransaction": {"reason": "MARKET_HALTED"}})})
    b = OandaPractice("t", "A", transport=httpx.MockTransport(rec))
    with pytest.raises(BrokerError, match="MARKET_HALTED"):
        b.market_order("EURUSD", 1000)


def test_sim_broker_accounting(tmp_path):
    b = SimBroker(tmp_path / "db.sqlite", starting_cash=10_000, fee_bps=0, slippage_bps=0)
    b.market_order("AAPL", 10, price=100)
    b.market_order("AAPL", 10, price=110)
    pos = b.position("aapl")
    assert pos.units == 20 and pos.avg_price == pytest.approx(105)
    assert b.account().equity == pytest.approx(10_000 + 20 * 110 - 20 * 105)
    b.market_order("AAPL", -30, price=120)          # flip to short 10 @ 120
    pos = b.position("AAPL")
    assert pos.units == -10 and pos.avg_price == 120
    b.close_position("AAPL", price=100)              # short gains 200
    assert b.position("AAPL") is None
    assert b.account().equity == pytest.approx(10_000 + 20 * (120 - 105) + 10 * (120 - 100))


def test_sim_broker_costs(tmp_path):
    b = SimBroker(tmp_path / "db.sqlite", starting_cash=10_000, fee_bps=10, slippage_bps=10)
    fill = b.market_order("X", 10, price=100)
    assert fill.price == pytest.approx(100.1)
    assert b.account().cash == pytest.approx(10_000 - 1001 - 1.001)


def test_broker_routing(monkeypatch, tmp_path):
    monkeypatch.setenv("PAPER_DB", str(tmp_path / "db.sqlite"))
    assert broker_for("EURUSD", "sim").name == "sim"
    monkeypatch.setenv("OANDA_API_TOKEN", "t")
    monkeypatch.setenv("OANDA_ACCOUNT_ID", "a")
    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    assert broker_for("EURUSD", "auto").name == "oanda"
    assert broker_for("BTCUSDT", "auto").name == "alpaca"
    with pytest.raises(BrokerError):
        broker_for("X", "robinhood")
