"""Fetches OHLCV data from TradingView via tvdatafeed."""
from __future__ import annotations

import logging
import pandas as pd

logger = logging.getLogger(__name__)

INTERVAL_KEYS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d", "1w", "1M")

# TradingView's WebSocket serves at most this many bars per request.
MAX_BARS = 5000

_client = None


def _tv_module():
    # The maintained fork installs as `tvDatafeed`; older builds use `tvdatafeed`.
    try:
        import tvDatafeed as mod  # type: ignore
    except ImportError:
        try:
            import tvdatafeed as mod  # type: ignore
        except ImportError:
            raise ImportError(
                "tvdatafeed is not installed: run `pip install -r requirements.txt`, "
                "or use a TradingView 'Export chart data' CSV instead"
            ) from None
    return mod


def _interval(key: str):
    iv = _tv_module().Interval
    return {
        "1m":  iv.in_1_minute,
        "3m":  iv.in_3_minute,
        "5m":  iv.in_5_minute,
        "15m": iv.in_15_minute,
        "30m": iv.in_30_minute,
        "1h":  iv.in_1_hour,
        "2h":  iv.in_2_hour,
        "4h":  iv.in_4_hour,
        "1d":  iv.in_daily,
        "1w":  iv.in_weekly,
        "1M":  iv.in_monthly,
    }.get(key if key == "1M" else key.lower(), iv.in_1_hour)


def _get_client(username: str = "", password: str = ""):
    global _client
    if _client is None:
        _client = _tv_module().TvDatafeed(username or None, password or None)
    return _client


def get_ohlcv(
    symbol: str,
    exchange: str = "BINANCE",
    interval: str = "1h",
    bars: int = 100,
    username: str = "",
    password: str = "",
) -> pd.DataFrame:
    """Return a DataFrame with columns: datetime, open, high, low, close, volume."""
    tv = _get_client(username, password)
    df = tv.get_hist(
        symbol=symbol.upper(),
        exchange=exchange.upper(),
        interval=_interval(interval),
        n_bars=min(int(bars), MAX_BARS),
    )
    if df is None or df.empty:
        raise ValueError(f"No data for {symbol} on {exchange} ({interval})")
    return df.reset_index()
