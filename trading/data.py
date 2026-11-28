"""
Historical data layer: TradingView download + local cache + quality checks.

tvdatafeed only returns the most recent N bars (max 5000), so every download
is merged into a local CSV cache. Over time the cache grows beyond what a
single TradingView request can return, and backtests become reproducible.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

OVERLAP_BARS = 20

OHLCV_COLUMNS = ["datetime", "open", "high", "low", "close", "volume"]

CACHE_DIR = Path(os.getenv("DATA_CACHE_DIR", Path(__file__).resolve().parent.parent / "data" / "cache"))

INTERVAL_DELTA: dict[str, pd.Timedelta] = {
    "1m": pd.Timedelta(minutes=1),
    "3m": pd.Timedelta(minutes=3),
    "5m": pd.Timedelta(minutes=5),
    "15m": pd.Timedelta(minutes=15),
    "30m": pd.Timedelta(minutes=30),
    "1h": pd.Timedelta(hours=1),
    "2h": pd.Timedelta(hours=2),
    "4h": pd.Timedelta(hours=4),
    "1d": pd.Timedelta(days=1),
    "1w": pd.Timedelta(weeks=1),
    "1M": pd.Timedelta(days=30),
}


def normalize(df: pd.DataFrame) -> pd.DataFrame:
    """Coerce any OHLCV frame (tvdatafeed, TradingView CSV export) to OHLCV_COLUMNS."""
    out = df.copy()
    out.columns = [str(c).strip().lower() for c in out.columns]
    if "datetime" not in out.columns:
        for alt in ("time", "date", "timestamp", "index"):
            if alt in out.columns:
                out = out.rename(columns={alt: "datetime"})
                break
    if "datetime" not in out.columns:
        raise ValueError("OHLCV data needs a datetime/time column")
    if "volume" not in out.columns:
        out["volume"] = 0.0

    dt = out["datetime"]
    if pd.api.types.is_numeric_dtype(dt):
        # TradingView's "Export chart data" writes UNIX seconds.
        out["datetime"] = pd.to_datetime(dt, unit="s", utc=True).dt.tz_localize(None)
    else:
        parsed = pd.to_datetime(dt, utc=True, format="mixed")
        out["datetime"] = parsed.dt.tz_localize(None)

    for col in ("open", "high", "low", "close", "volume"):
        out[col] = pd.to_numeric(out[col], errors="coerce").astype(float)
    return out[OHLCV_COLUMNS]


def clean(df: pd.DataFrame) -> pd.DataFrame:
    """Sort, drop duplicate timestamps and rows that cannot be real candles."""
    out = df.sort_values("datetime").drop_duplicates("datetime", keep="last")
    prices = out[["open", "high", "low", "close"]]
    valid = prices.notna().all(axis=1) & (prices > 0).all(axis=1)
    valid &= out["high"] >= out[["open", "close", "low"]].max(axis=1)
    valid &= out["low"] <= out[["open", "close", "high"]].min(axis=1)
    return out[valid].reset_index(drop=True)


def quality_report(df: pd.DataFrame) -> dict:
    """Describe data problems that would make a backtest lie. Run before `clean`."""
    issues: list[str] = []
    n = len(df)
    dupes = int(df["datetime"].duplicated().sum())
    prices = df[["open", "high", "low", "close"]]
    nan_rows = int(prices.isna().any(axis=1).sum())
    non_positive = int((prices <= 0).any(axis=1).sum())
    bad_hl = int(
        ((df["high"] < df[["open", "close"]].max(axis=1)) | (df["low"] > df[["open", "close"]].min(axis=1))).sum()
    )
    zero_vol = int((df["volume"].fillna(0) <= 0).sum())

    dts = df["datetime"].sort_values().drop_duplicates()
    diffs = dts.diff().dropna()
    gaps, largest_gap = 0, None
    if not diffs.empty:
        step = diffs.median()
        gaps = int((diffs > step * 1.5).sum())
        largest_gap = str(diffs.max())

    rng = (df["high"] - df["low"]).astype(float)
    med = float(np.nanmedian(rng)) if n else 0.0
    outlier_wicks = int((rng > 10 * med).sum()) if med > 0 else 0

    if dupes:
        issues.append(f"{dupes} duplicate timestamps")
    if nan_rows:
        issues.append(f"{nan_rows} bars with missing prices")
    if non_positive:
        issues.append(f"{non_positive} bars with non-positive prices")
    if bad_hl:
        issues.append(f"{bad_hl} bars where high/low do not contain open/close")
    if outlier_wicks:
        issues.append(f"{outlier_wicks} bars with range >10x median (bad ticks?)")
    if n and zero_vol / n > 0.2:
        issues.append(f"{zero_vol} zero-volume bars (FX/CFD feeds often have no volume)")

    return {
        "bars": n,
        "start": str(df["datetime"].min()) if n else None,
        "end": str(df["datetime"].max()) if n else None,
        "duplicates": dupes,
        "nan_rows": nan_rows,
        "invalid_high_low": bad_hl,
        "zero_volume": zero_vol,
        "gaps": gaps,
        "largest_gap": largest_gap,
        "outlier_wicks": outlier_wicks,
        "issues": issues,
    }


def _cache_path(symbol: str, exchange: str, interval: str) -> Path:
    safe = lambda s: "".join(ch for ch in s.upper() if ch.isalnum() or ch in "-_")
    iv = interval if interval == "1M" else interval.lower()
    return CACHE_DIR / f"{safe(exchange)}_{safe(symbol)}_{iv.replace('M', 'mo')}.csv.gz"


def read_cache(symbol: str, exchange: str, interval: str) -> pd.DataFrame | None:
    path = _cache_path(symbol, exchange, interval)
    if not path.exists():
        return None
    return normalize(pd.read_csv(path))


def write_cache(df: pd.DataFrame, symbol: str, exchange: str, interval: str) -> Path:
    path = _cache_path(symbol, exchange, interval)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)
    return path


def _download(symbol: str, exchange: str, interval: str, bars: int) -> pd.DataFrame:
    from dotenv import load_dotenv
    from trading.fetcher import get_ohlcv

    # Read directly rather than via config.py so research works without the bot's secrets.
    load_dotenv()
    user = os.getenv("TRADINGVIEW_USERNAME", "")
    pwd = os.getenv("TRADINGVIEW_PASSWORD", "")
    return normalize(get_ohlcv(symbol, exchange, interval, bars, user, pwd))


def load_history(
    symbol: str,
    exchange: str = "BINANCE",
    interval: str = "1h",
    bars: int = 5000,
    refresh: bool = True,
    downloader=None,
    now: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """
    Return cleaned OHLCV history, topping up the local cache from TradingView.

    With a cache present only the missing bars (+ overlap) are requested.
    If TradingView is unreachable, the cached data is returned with a warning.
    """
    download = downloader or _download
    cached = read_cache(symbol, exchange, interval)
    step = INTERVAL_DELTA.get(interval if interval == "1M" else interval.lower(), pd.Timedelta(hours=1))
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)

    fresh = None
    if refresh:
        if cached is None or cached.empty:
            need = bars or 5000
        else:
            # Always re-fetch an overlap: it replaces the cached (then still forming) last
            # candle, and tvdatafeed timestamps may not be UTC so "up to date" can't be trusted.
            missing = int((now - cached["datetime"].max()) / step)
            need = min(max(missing, 0) + OVERLAP_BARS, 5000)
        if need:
            try:
                fresh = download(symbol, exchange, interval, need)
            except Exception as exc:
                if cached is None:
                    raise
                logger.warning("TradingView download failed, using cache: %s", exc)

    frames = [f for f in (cached, fresh) if f is not None and not f.empty]
    if not frames:
        raise ValueError(f"No data for {symbol} on {exchange} ({interval})")
    merged = clean(pd.concat(frames, ignore_index=True))
    if fresh is not None:
        write_cache(merged, symbol, exchange, interval)
    return merged.tail(bars).reset_index(drop=True) if bars else merged


def load_csv(path: str | Path) -> pd.DataFrame:
    """Load a TradingView 'Export chart data' CSV (or any OHLCV CSV)."""
    return clean(normalize(pd.read_csv(path)))
