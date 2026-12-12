import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def make_ohlcv(n=1500, seed=0, drift=0.0, vol=0.01, freq="1h"):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(drift, vol, n)))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, vol / 3, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, vol / 3, n)))
    return pd.DataFrame({
        "datetime": pd.date_range("2024-01-01", periods=n, freq=freq),
        "open": o, "high": h, "low": l, "close": c, "volume": 1000.0,
    })


@pytest.fixture
def ohlcv():
    return make_ohlcv()


def bars(rows, start="2024-01-01"):
    """Build a frame from explicit (open, high, low, close) rows for hand-checked tests."""
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    df.insert(0, "datetime", pd.date_range(start, periods=len(df), freq="D"))
    df["volume"] = 1.0
    return df
