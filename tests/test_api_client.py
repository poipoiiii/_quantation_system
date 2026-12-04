"""test_api_client.py — 币安官方 REST 客户端单元测试（不发真实网络请求）。

覆盖：签名确定性、REST 补洞区间红线（agents.md §5.3）、
无密钥时 signed 请求必须显式报错（agents.md §4）。
"""

from __future__ import annotations

import pytest

from src.api_client import BinanceConfig, BinanceFuturesClient, DAY_MS, sign_query

NOW_MS = 1_800_000_000_000


class TestSigning:
    def test_signature_is_deterministic(self) -> None:
        query = "symbol=BTCUSDT&timestamp=1700000000000"
        s1 = sign_query(query, "secret")
        s2 = sign_query(query, "secret")
        assert s1 == s2
        assert len(s1) == 64

    def test_signature_differs_by_secret(self) -> None:
        query = "symbol=BTCUSDT"
        assert sign_query(query, "a") != sign_query(query, "b")


class _FakeKlinesResponse:
    """模拟 /fapi/v1/klines 200 响应，测试绝不打真实网络。"""

    status_code = 200
    headers: dict[str, str] = {}

    def json(self) -> list[list]:
        return [[
            "1799900000000", "100.0", "101.0", "99.0", "100.5", "10.0",
            "1799903599999", "1005.0", "5", "5.0", "502.5", "0",
        ]]


class TestPatchRangeGuard:
    def _client(self) -> BinanceFuturesClient:
        return BinanceFuturesClient(BinanceConfig(api_key="k", api_secret="s"))

    def test_rejects_range_beyond_max_patch_days(self) -> None:
        client = self._client()
        start = NOW_MS - 6 * DAY_MS  # 默认 max_patch_days=5
        with pytest.raises(ValueError, match="归档月档"):
            client.fetch_recent_klines("BTCUSDT", "1h", start, NOW_MS)

    def test_allows_range_within_max_patch_days(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = self._client()
        monkeypatch.setattr(client._session, "request", lambda *a, **kw: _FakeKlinesResponse())
        df = client.fetch_recent_klines("BTCUSDT", "1h", NOW_MS - 5 * DAY_MS, NOW_MS)
        assert len(df) == 1
        assert list(df.columns) == ["open_time", "open", "high", "low", "close", "volume"]


class TestKeyDiscipline:
    def test_signed_request_without_keys_raises_clearly(self) -> None:
        client = BinanceFuturesClient(BinanceConfig())  # 空密钥
        with pytest.raises(RuntimeError, match="BINANCE_API_KEY"):
            client.signed_get("/fapi/v2/account")

    def test_config_holds_no_secrets_in_default(self) -> None:
        cfg = BinanceConfig()
        assert cfg.api_key == "" and cfg.api_secret == ""
