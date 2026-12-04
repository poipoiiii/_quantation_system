"""tests/conftest.py — 合成 OHLCV 数据工厂。

测试数据只存在于内存；pytest 缓存已定向到 .cache/pytest（agents.md §2）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

import pytest

from src.ingest import FREQ_MS

BASE_MS = 1_700_000_000_000  # 固定起点，保证测试可复现


def make_raw_klines(
    n: int = 300,
    freq: str = "1h",
    seed: int = 42,
    start_ms: int = BASE_MS,
) -> pd.DataFrame:
    """生成无断档、全闭合的原始 K 线（列同 Binance 归档 klines 子集）。"""
    rng = np.random.default_rng(seed)
    open_time = start_ms + np.arange(n) * FREQ_MS[freq]
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, size=n)))
    open_ = np.concatenate([[100.0], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.002, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.002, n))
    volume = rng.uniform(10, 100, n)
    return pd.DataFrame({
        "open_time": open_time,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    })


@pytest.fixture()
def raw_klines() -> pd.DataFrame:
    return make_raw_klines()
