"""test_execution.py — 执行层风守卫测试（全程桩替身，不触网、不下单）。"""

from __future__ import annotations

import pytest

from src.api_client import BinanceFuturesClient, BinanceConfig
from src.execution import ExecutionClient, RiskGuardViolation, RiskLimits

MARK_PRICE = 50_000.0  # BTC 假价格


class FakeApi:
    """替身：记录 signed_post 调用；模拟净持仓；mark_price 返回固定假价格。"""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.position_notional = 0.0

    def mark_price(self, symbol: str) -> float:
        return MARK_PRICE

    def signed_post(self, path: str, params: dict) -> dict:
        self.posts.append((path, params))
        if path == "/fapi/v1/order":
            notional = params["quantity"] * MARK_PRICE
            self.position_notional += notional if params["side"] == "BUY" else -notional
        return {"orderId": 1, "status": "NEW"}

    def signed_get(self, path: str, params: dict | None = None) -> list[dict]:
        return [{"notional": str(abs(self.position_notional))}]


@pytest.fixture()
def exec_client(tmp_path) -> tuple[ExecutionClient, FakeApi]:
    api = FakeApi()
    client = ExecutionClient(
        api=api,
        limits=RiskLimits(max_order_notional=100.0, max_position_notional=500.0, max_orders_per_minute=5),
        dry_run=True,
        trade_log_dir=tmp_path,
    )
    return client, api


class TestGuards:
    def test_oversized_order_rejected_before_any_post(self, exec_client) -> None:
        client, api = exec_client
        with pytest.raises(RiskGuardViolation, match="单笔上限"):
            client.place_order("BTCUSDT", "BUY", 0.01)  # 0.01 * 50000 = 500 USDT
        assert api.posts == []

    def test_dry_run_does_not_post(self, exec_client, tmp_path) -> None:
        client, api = exec_client
        receipt = client.place_order("BTCUSDT", "BUY", 0.001)  # 50 USDT
        assert receipt["status"] == "DRY_RUN"
        assert api.posts == []
        log = (tmp_path / "trade_log.jsonl").read_text(encoding="utf-8")
        assert '"status": "DRY_RUN"' in log

    def test_position_limit_rejected(self) -> None:
        api = FakeApi()
        client = ExecutionClient(
            api=api,
            limits=RiskLimits(max_order_notional=300.0, max_position_notional=500.0, max_orders_per_minute=10),
            dry_run=True,
        )
        client.place_order("BTCUSDT", "BUY", 0.005)   # 250 USDT
        client.place_order("BTCUSDT", "BUY", 0.005)   # 净持仓 500，贴着上限
        with pytest.raises(RiskGuardViolation, match="持仓"):
            client.place_order("BTCUSDT", "BUY", 0.001)  # 再买 600 > 500

    def test_rate_limit_rejected(self, exec_client) -> None:
        client, _ = exec_client
        for _ in range(5):
            client.place_order("BTCUSDT", "BUY", 0.001)  # 50 USDT，双向来回不破仓
        with pytest.raises(RiskGuardViolation, match="上限"):
            client.place_order("BTCUSDT", "BUY", 0.001)

    def test_sell_reduces_position(self) -> None:
        """反手 SELL 减仓不破持仓上限；频次守卫对买卖一视同仁，提高上限后放行。"""
        api = FakeApi()
        client = ExecutionClient(
            api=api,
            limits=RiskLimits(max_order_notional=100.0, max_position_notional=500.0, max_orders_per_minute=10),
            dry_run=True,
        )
        for _ in range(5):
            client.place_order("BTCUSDT", "BUY", 0.001)
        client.place_order("BTCUSDT", "SELL", 0.001)  # 减仓，应放行

    def test_invalid_inputs_rejected(self, exec_client) -> None:
        client, api = exec_client
        with pytest.raises(ValueError):
            client.place_order("BTCUSDT", "LONG", 0.001)
        with pytest.raises(ValueError):
            client.place_order("BTCUSDT", "BUY", -1)
        with pytest.raises(ValueError, match="LIMIT"):
            client.place_order("BTCUSDT", "BUY", 0.001, order_type="LIMIT")
        assert api.posts == []


class TestLiveMode:
    def test_live_mode_posts_to_exchange(self, exec_client) -> None:
        client, api = exec_client
        client.dry_run = False
        receipt = client.place_order("BTCUSDT", "BUY", 0.001)
        assert receipt["exchange_response"]["status"] == "NEW"
        assert len(api.posts) == 1
        path, params = api.posts[0]
        assert path == "/fapi/v1/order"
        assert params["symbol"] == "BTCUSDT" and params["side"] == "BUY"


class TestKeylessSafety:
    def test_live_order_without_keys_raises_from_api_layer(self, tmp_path, monkeypatch) -> None:
        api = BinanceFuturesClient(BinanceConfig())  # 无密钥
        # mark_price 是公开端点，会打真网；打桩隔离
        monkeypatch.setattr(api, "mark_price", lambda symbol: MARK_PRICE)
        client = ExecutionClient(api=api, dry_run=False, trade_log_dir=tmp_path)
        with pytest.raises(RuntimeError, match="BINANCE_API_KEY"):
            client.place_order("BTCUSDT", "BUY", 0.001)
