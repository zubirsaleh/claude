"""Pure helpers for the dashboard (kept out of app.py so they can be unit-tested)."""
from __future__ import annotations

import json
import re

TV_INTERVAL = {"1m": "1", "3m": "3", "5m": "5", "15m": "15", "30m": "30", "1h": "60", "2h": "120",
               "4h": "240", "1d": "D", "1w": "W", "1M": "M"}


def tradingview_widget(symbol: str, interval: str) -> str:
    """TradingView's embeddable chart. Inputs are validated and JSON-encoded, never interpolated raw."""
    if not re.fullmatch(r"[A-Z0-9._!-]{1,30}:[A-Z0-9._!-]{1,30}", symbol):
        raise ValueError("Invalid symbol")
    cfg = json.dumps({"autosize": True, "symbol": symbol, "interval": TV_INTERVAL.get(interval, "60"),
                      "theme": "dark", "style": "1", "container_id": "tv_chart",
                      "studies": ["RSI@tv-basicstudies", "MAExp@tv-basicstudies"]})
    return ('<div id="tv_chart" style="height:560px"></div>'
            '<script src="https://s3.tradingview.com/tv.js"></script>'
            f"<script>new TradingView.widget({cfg});</script>")
