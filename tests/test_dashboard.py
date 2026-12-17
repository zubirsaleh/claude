import json
import math
import threading
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from dashboard import api
from dashboard.server import make_handler, resolve_static
from scalper.data import BarStore
from scalper.journal import Journal
from scalper.manual_desk import ManualDesk
from scalper.risk import OrderRequest, RiskEngine
from tests.conftest import make_bars

NOW = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)  # Wednesday, London session


@pytest.fixture
def src(tmp_path):
    s = api.Sources(store=tmp_path / "store", state=tmp_path / "state", reports=tmp_path / "reports")
    BarStore(s.store).merge(make_bars(start="2026-11-16 23:10", n=2000, seed=3))
    return s


def _desk(src):
    return ManualDesk(src.state / "desk.json", RiskEngine(src.state / "risk.json"),
                      Journal(src.state / "journal.jsonl"))


def test_clean_makes_payload_strict_json():
    out = api.clean({"a": float("nan"), "b": [float("inf"), 1.5], "t": NOW})
    assert out == {"a": None, "b": [None, 1.5], "t": NOW.isoformat()}
    json.dumps(out, allow_nan=False)


def test_status_without_state_shows_fresh_account(src):
    s = api.status(src, NOW)
    assert s["equity"] == 40000.0 and s["day_pnl"] == 0.0 and s["drawdown_pct"] == 0.0
    assert s["kill_switch"] is False and s["active"] == [] and s["closed"] == []
    assert s["session"] == "LONDON" and s["entries_allowed"] is True
    assert s["limits"]["risk_per_trade"] == 400.0 and s["limits"]["daily_loss"] == 1200.0


def test_status_reflects_desk_trades_and_kill_switch(src):
    desk = _desk(src)
    _, t = desk.propose(OrderRequest("BUY", 40, 3992.0, 4012.0), 4000.0, NOW, NOW)
    assert t is not None
    s = api.status(src, NOW)
    assert [a["id"] for a in s["active"]] == [t.id] and s["active"][0]["status"] == "ALERTED"
    desk.taken(t.id, NOW, 4000.5)
    desk.close(t.id, 3995.5, NOW)
    desk.kill("test")
    s = api.status(src, NOW)
    assert s["active"] == []
    assert s["closed"][0]["pnl"] == pytest.approx(-200.0)
    assert s["equity"] == pytest.approx(39800.0)
    assert s["kill_switch"] is True and s["kill_reason"] == "test"


def test_bars_payload_is_bounded_and_aligned(src):
    b = api.bars(src, 120)
    assert len(b["bars"]) == len(b["regimes"]) == 120
    times = [c["time"] for c in b["bars"]]
    assert times == sorted(times) and times == [r["time"] for r in b["regimes"]]
    assert set(b["bars"][0]) == {"time", "open", "high", "low", "close"}
    assert b["last"]["regime"] in {"TREND", "RANGE", "VOLATILE_CHOP", "NEWS_SHOCK", "UNKNOWN"}
    assert len(api.bars(src, 10)["bars"]) == 30          # floor
    assert len(api.bars(src, 10**6)["bars"]) == 2000     # all we have, capped at MAX_BARS
    json.dumps(b, allow_nan=False)


def test_vwap_line_breaks_at_session_start(src):
    b = api.bars(src, 2000)
    gaps = [p for p in b["lines"]["vwap"] if "value" not in p]
    assert gaps, "expected a break at each session change"
    # Synthetic bars start Mon 23:10 UTC (ASIA); London opens 08:00 London = 08:00 UTC in Nov.
    london_open = int(datetime(2026, 11, 17, 8, 0, tzinfo=timezone.utc).timestamp())
    assert london_open in {p["time"] for p in gaps}


def test_bars_empty_store(tmp_path):
    s = api.Sources(store=tmp_path / "none", state=tmp_path, reports=tmp_path)
    assert api.bars(s, 100)["bars"] == []


def test_health_counts_price_vs_volume_revisions(src):
    store = BarStore(src.store)
    bars = store.load().iloc[-3:].copy()
    bars.iloc[0, bars.columns.get_loc("volume")] += 1          # volume-only
    bars.iloc[1, bars.columns.get_loc("close")] += 0.25         # price
    store.merge(bars)
    h = api.data_health(src)
    assert h["bars"] == 2000
    assert h["revisions"]["total"] == 2
    assert h["revisions"]["price"] == 1 and h["revisions"]["volume_only"] == 1
    r = h["revisions"]["recent_price"][0]
    assert r["new_close"] == pytest.approx(r["old_close"] + 0.25)


def test_backtest_report_missing_and_present(src):
    assert api.backtest(src) == {"available": False}
    src.reports.mkdir()
    (src.reports / "backtest_latest.json").write_text(json.dumps({"rows": [{"strategy": "x"}]}))
    assert api.backtest(src)["rows"][0]["strategy"] == "x"


def test_journal_records_dataclasses_as_objects(src):
    desk = _desk(src)
    desk.propose(OrderRequest("BUY", 40, 3992.0, 4012.0), 4000.0, NOW, NOW)
    entries = {e["event"]: e for e in api.journal(src, 10)}
    assert entries["risk_check"]["decision"]["allowed"] is True
    assert entries["risk_check"]["market"]["quote_time"] == NOW.isoformat()
    assert entries["alert_sent"]["trade"]["side"] == "BUY"


def test_journal_newest_first_skips_bad_lines(src):
    j = Journal(src.state / "journal.jsonl")
    j.log("a")
    with (src.state / "journal.jsonl").open("a") as f:
        f.write("not json\n")
    j.log("b")
    assert [e["event"] for e in api.journal(src, 10)] == ["b", "a"]
    assert [e["event"] for e in api.journal(src, 1)] == ["b"]


def test_static_paths_cannot_escape():
    assert resolve_static("/") is not None
    assert resolve_static("/app.js") is not None
    assert resolve_static("/../server.py") is None
    assert resolve_static("/%2e%2e/server.py") is None
    assert resolve_static("/../../scalper/settings.py") is None
    assert resolve_static("/nope.css") is None


def test_server_serves_api_and_static(src):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(src))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(f"{base}/api/bars?minutes=60") as r:
            assert r.headers["Content-Type"] == "application/json"
            assert len(json.load(r)["bars"]) == 60
        with urllib.request.urlopen(f"{base}/") as r:
            assert b"XAUUSD 1M Desk" in r.read()
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{base}/api/bars?minutes=abc")
        assert e.value.code == 400
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{base}/../scalper/settings.py")
        assert e.value.code == 404
    finally:
        server.shutdown()
