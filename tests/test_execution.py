"""Risk + execution against the simulated broker (zero costs so numbers are exact).

Equity 100,000; risk 1% = 1,000. Price 100 with stop 98 => 2 points => 500 units.
"""
import pytest

from trading.brokers import SimBroker
from trading.execution import Executor, Intent, RiskLimits


@pytest.fixture
def ex(tmp_path):
    db = tmp_path / "paper.db"
    sim = SimBroker(db, starting_cash=100_000, fee_bps=0, slippage_bps=0)
    e = Executor(db, RiskLimits(), broker_factory=lambda symbol: sim)
    e.sim = sim
    return e


def go(ex, target, src="webhook:a", sym="AAPL", price=100.0, stop=98.0):
    return ex.execute(Intent(src, sym, target, price, stop if target else None))


def test_open_long_sizes_by_risk(ex):
    r = go(ex, 1)
    assert r.status == "FILLED" and "Opened LONG 500 AAPL" in r.message
    assert ex.sim.position("AAPL").units == 500
    assert ex.owners()[0]["source"] == "webhook:a"


def test_repeat_signal_is_noop(ex):
    go(ex, 1)
    r = go(ex, 1)
    assert r.status == "NOOP" and not r.notify
    assert ex.sim.position("AAPL").units == 500


def test_flip_closes_then_opens(ex):
    go(ex, 1)
    r = go(ex, -1, stop=102)
    assert r.status == "FILLED" and r.message.startswith("Flipped to SHORT")
    assert [o["action"] for o in r.orders] == ["close", "open"]
    assert ex.sim.position("AAPL").units == pytest.approx(-500)


def test_flat_closes_and_releases_ownership(ex):
    go(ex, 1)
    r = go(ex, 0, price=105)
    assert r.status == "FILLED" and ex.sim.position("AAPL") is None and ex.owners() == []
    assert ex.sim.account().equity == pytest.approx(100_000 + 500 * 5)


def test_other_source_cannot_touch_owned_symbol(ex):
    go(ex, 1, src="webhook:a")
    r = go(ex, 0, src="paper:#2")
    assert r.status == "REJECTED" and "held by webhook:a" in r.message
    assert ex.sim.position("AAPL").units == 500
    go(ex, 0, src="webhook:a")
    assert go(ex, 1, src="paper:#2").status == "FILLED"


def test_halt_blocks_entries_but_never_exits(ex):
    go(ex, 1)
    ex.set_halted(True, "manual")
    assert go(ex, 0).status == "FILLED"              # exit allowed while halted
    r = go(ex, 1)
    assert r.status == "REJECTED" and "halted" in r.message
    ex.set_halted(False)
    assert go(ex, 1).status == "FILLED"


def test_flip_while_halted_closes_but_does_not_reopen(ex):
    go(ex, 1)
    ex.set_halted(True)
    r = go(ex, -1, stop=102)
    assert r.status == "FILLED" and "entry rejected" in r.message
    assert ex.sim.position("AAPL") is None


def test_daily_loss_limit_halts_new_entries(ex):
    go(ex, 1)
    ex._set("day_start", {"day": str(__import__("pandas").Timestamp.now(tz="UTC").date()), "equity": 110_000})
    go(ex, 0)
    r = go(ex, 1, sym="MSFT")
    assert r.status == "REJECTED" and "daily loss" in r.message and ex.halted


def test_max_open_positions(ex):
    ex.limits.max_open_positions = 2
    assert go(ex, 1, sym="A").status == "FILLED"
    assert go(ex, 1, sym="B").status == "FILLED"
    r = go(ex, 1, sym="C")
    assert r.status == "REJECTED" and "max 2" in r.message


def test_leverage_cap(ex):
    r = go(ex, 1, price=100, stop=99.99)              # 1% risk / 0.01 would be 100k units
    assert r.status == "FILLED" and ex.sim.position("AAPL").units == pytest.approx(1000)  # 1x equity


def test_default_stop_and_wrong_side_stop(ex):
    r = ex.execute(Intent("webhook:a", "AAPL", 1, 100.0, None))
    assert r.status == "FILLED" and ex.owners()[0]["stop"] == pytest.approx(98)
    go(ex, 0)
    r = go(ex, -1, stop=95)
    assert r.status == "REJECTED" and "wrong side" in r.message


def test_unknown_existing_position_is_left_alone(ex):
    ex.sim.market_order("AAPL", 7, price=100)          # opened by hand, not by this system
    assert go(ex, 0).status == "REJECTED"
    r = go(ex, -1, stop=102)
    assert r.status == "REJECTED" and "did not open" in r.message
    assert ex.sim.position("AAPL").units == 7


def test_position_closed_at_broker_releases_ownership(ex):
    go(ex, 1)
    ex.sim.close_position("AAPL", price=98)            # e.g. broker-side stop-loss fired
    r = go(ex, 1)
    # Lost 2 x 500 = 1,000 on the stop, so the new size is 1% of 99,000 over 2 points.
    assert r.status == "FILLED" and ex.sim.position("AAPL").units == pytest.approx(495)


def test_allowed_symbols(ex):
    ex.limits.allowed_symbols = {"EURUSD"}
    r = go(ex, 1)
    assert r.status == "REJECTED" and "ALLOWED_SYMBOLS" in r.message


def test_flatten_by_source(ex):
    go(ex, 1, src="paper:#1", sym="A")
    go(ex, 1, src="paper:#10", sym="B")
    ex.flatten("paper:#1")
    assert ex.sim.position("A") is None and ex.sim.position("B").units > 0
    ex.flatten()
    assert ex.sim.positions() == []


def test_every_attempt_is_journaled(ex):
    go(ex, 1)
    go(ex, 1)                                          # NOOP: not journaled
    ex.set_halted(True)
    go(ex, 1, sym="MSFT")
    j = ex.orders()
    assert list(j["status"]) == ["REJECTED", "FILLED"]
