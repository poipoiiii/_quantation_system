"""test_web_market.py — 看板行情快照：单次请求、未闭合剔除、TTL 缓存（不触网）。

执行由 poi大王 本人负责（agents.md §6.0）。
"""

from __future__ import annotations

import pandas as pd
import pytest

from src.api_client import BinanceConfig, BinanceFuturesClient
from src.web import app as web

SERVER_MS = 1_700_000_000_000
HOUR_MS = 3_600_000


class FakeResponse:
    def __init__(self, rows: list[list]) -> None:
        self._rows = rows

    def json(self) -> list[list]:
        return self._rows


class FakeMarketClient:
    """替身：最后一次 K 线未闭合，用于验证红线 5.2 的剔除。"""

    def __init__(self, rows: int = 5) -> None:
        open_times = [SERVER_MS - HOUR_MS * (rows - i) for i in range(rows)]
        open_times[-1] = SERVER_MS - 1_000  # 未闭合（open_time + 1h > server）
        self.df = pd.DataFrame({
            "open_time": open_times,
            "open": [100.0] * rows,
            "high": [101.0] * rows,
            "low": [99.0] * rows,
            "close": [100.5] * rows,
            "volume": [10.0] * rows,
        })
        self.fetches = 0

    def get_server_time(self) -> int:
        return SERVER_MS

    def fetch_latest_klines(self, symbol: str, interval: str, limit: int) -> pd.DataFrame:
        self.fetches += 1
        return self.df

    def premium_index(self, symbol: str) -> dict:
        return {
            "markPrice": "100.5",
            "indexPrice": "100.0",
            "lastFundingRate": "0.0001",
            "nextFundingTime": str(SERVER_MS + 8 * HOUR_MS),
        }

    def ticker_24h(self, symbol: str) -> dict:
        return {
            "priceChangePercent": "2.5",
            "quoteVolume": "1234567.0",
            "highPrice": "110.0",
            "lowPrice": "90.0",
        }


@pytest.fixture(autouse=True)
def clear_cache():
    web._market_cache.clear()
    yield
    web._market_cache.clear()


def test_fetch_latest_klines_is_single_request_and_projects_columns() -> None:
    client = BinanceFuturesClient(BinanceConfig())
    calls: list[dict] = []
    rows = [[i * HOUR_MS, 1.0, 2.0, 0.5, 1.5, 10.0, 0, 0, 0, 0, 0, 0] for i in range(3)]

    def fake_request(method, path, params=None, signed=False):
        calls.append(params or {})
        return FakeResponse(rows)

    client._request = fake_request  # type: ignore[method-assign]
    df = client.fetch_latest_klines("BTCUSDT", "1h", 3)
    assert list(df.columns) == ["open_time", "open", "high", "low", "close", "volume"]
    assert len(calls) == 1
    assert calls[0]["limit"] == 3

    with pytest.raises(ValueError, match="1..500"):
        client.fetch_latest_klines("BTCUSDT", "1h", 501)


def test_market_snapshot_drops_unclosed_candle(monkeypatch) -> None:
    fake = FakeMarketClient()
    monkeypatch.setattr(web, "new_client", lambda: fake)

    payload = web.market_snapshot("BTCUSDT", "1h", 5)
    assert payload["dropped_unclosed"] == 1
    assert len(payload["candles"]) == 4
    assert payload["candles"][-1][0] == SERVER_MS - 2 * HOUR_MS
    assert payload["mark_price"] == pytest.approx(100.5)
    assert payload["change_24h_pct"] == pytest.approx(0.025)
    assert payload["ref"] == "M-01"


def test_market_snapshot_hits_ttl_cache(monkeypatch) -> None:
    fake = FakeMarketClient()
    monkeypatch.setattr(web, "new_client", lambda: fake)

    first = web.market_snapshot("BTCUSDT", "1h", 5)
    second = web.market_snapshot("BTCUSDT", "1h", 5)
    assert fake.fetches == 1
    assert first["cached"] is False
    assert second["cached"] is True


def test_market_snapshot_rejects_bad_params(monkeypatch) -> None:
    monkeypatch.setattr(web, "new_client", lambda: FakeMarketClient())
    with pytest.raises(ValueError, match="周期"):
        web.market_snapshot("BTCUSDT", "7m", 5)
    with pytest.raises(ValueError, match="标的名"):
        web.market_snapshot("btc/usdt", "1h", 5)
