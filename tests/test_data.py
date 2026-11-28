import pandas as pd
import pytest

from tests.conftest import make_ohlcv
from trading import data


def test_normalize_tradingview_csv_export(tmp_path):
    # TradingView "Export chart data" uses UNIX seconds and capitalised Volume
    raw = pd.DataFrame({"time": [1700000000, 1700003600], "open": [1, 2], "high": [2, 3],
                        "low": [0.5, 1.5], "close": [1.5, 2.5], "Volume": [10, 20]})
    p = tmp_path / "export.csv"
    raw.to_csv(p, index=False)
    df = data.load_csv(p)
    assert list(df.columns) == data.OHLCV_COLUMNS
    assert df["datetime"].iloc[0] == pd.Timestamp("2023-11-14 22:13:20")
    assert df["volume"].tolist() == [10, 20]


def test_clean_drops_duplicates_and_impossible_bars():
    df = make_ohlcv(n=10)
    bad = df.copy()
    bad.loc[3, "high"] = bad.loc[3, "low"] - 1          # high below low
    bad.loc[5, "close"] = None                          # missing price
    bad = pd.concat([bad, bad.iloc[[7]]])               # duplicate timestamp
    report = data.quality_report(bad)
    assert report["duplicates"] == 1 and report["nan_rows"] == 1 and report["invalid_high_low"] >= 1
    assert report["issues"]
    cleaned = data.clean(bad)
    assert len(cleaned) == 8
    assert cleaned["datetime"].is_unique and cleaned["datetime"].is_monotonic_increasing


def test_quality_report_flags_gaps():
    df = make_ohlcv(n=50).drop(index=range(20, 25))
    assert data.quality_report(df)["gaps"] == 1


def test_load_history_caches_and_tops_up(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    full = make_ohlcv(n=500)
    calls = []

    def fake(symbol, exchange, interval, n):
        calls.append(n)
        upto = full[full["datetime"] <= now[0]]
        return upto.tail(n).reset_index(drop=True)

    now = [full["datetime"].iloc[399]]
    first = data.load_history("BTCUSDT", "BINANCE", "1h", bars=400, downloader=fake, now=now[0])
    assert len(first) == 400 and calls == [400]

    now[0] = full["datetime"].iloc[449]
    second = data.load_history("BTCUSDT", "BINANCE", "1h", bars=0, downloader=fake, now=now[0])
    assert calls[1] == 50 + data.OVERLAP_BARS   # only the missing bars plus overlap
    assert len(second) == 450 and second["datetime"].is_unique

    data.load_history("BTCUSDT", "BINANCE", "1h", bars=0, downloader=fake, now=now[0])
    assert calls[2] == data.OVERLAP_BARS        # up to date: small overlap only


def test_refetch_replaces_forming_candle(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    df = make_ohlcv(n=50)
    forming = df.copy()
    forming.loc[49, "close"] = forming.loc[49, "open"]  # snapshot taken mid-candle
    forming.loc[49, "high"] = forming.loc[49, ["open", "high"]].max()
    data.load_history("X", "BINANCE", "1h", bars=0, downloader=lambda *a: forming, now=df["datetime"].iloc[49])
    out = data.load_history("X", "BINANCE", "1h", bars=0, downloader=lambda *a: df.tail(20),
                            now=df["datetime"].iloc[49])
    assert out["close"].iloc[-1] == df["close"].iloc[-1]


def test_load_history_falls_back_to_cache_when_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    df = make_ohlcv(n=100)
    data.write_cache(df, "EURUSD", "OANDA", "1h")

    def offline(*a):
        raise ConnectionError("blocked")

    out = data.load_history("EURUSD", "OANDA", "1h", bars=0, downloader=offline,
                            now=df["datetime"].iloc[-1] + pd.Timedelta(days=3))
    assert len(out) == 100

    with pytest.raises(ConnectionError):
        data.load_history("GBPUSD", "OANDA", "1h", downloader=offline)


def test_cache_path_is_sanitised():
    p = data._cache_path("../../etc/passwd", "BINANCE", "1h")
    assert p.parent == data.CACHE_DIR and ".." not in p.name
