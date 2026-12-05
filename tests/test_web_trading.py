"""test_web_trading.py — 看板模拟盘账本与实盘闸门（全程桩替身，不触网、不下单）。

执行由 poi大王 本人负责（agents.md §6.0）；本文件只提供测试代码。
"""

from __future__ import annotations

import pytest

from src.api_client import BinanceConfig
from src.web.trading import (
    LIVE_MAX_DAILY_MARGIN,
    PAPER_FEE_RATE,
    LiveBroker,
    PaperLedger,
    TradeRejected,
)


def clear_leverage_cache() -> None:
    """leverage_map 按 base_url 进程级缓存，测试之间要清掉，否则串用上一例的杠杆。"""
    from src.web.trading import _LEV_CACHE

    _LEV_CACHE.update({"ts": 0.0, "base": "", "map": {}})


def clear_margin_cache() -> None:
    """positions_margin 也是进程级 2 秒缓存，用例之间必须清，否则沿用上一例的占用。"""
    from src.web.trading import _MARGIN_CACHE

    _MARGIN_CACHE.update({"ts": 0.0, "base": "", "value": 0.0})


def test_floor_qty_never_rounds_up() -> None:
    """自动开仓的手数只能向下取整：0.00067 手向上进成 0.001 会把 30 USDT 预算放大到 44.68。"""
    from src.web.trading import floor_qty, round_qty

    client = FakeClient(100.0, base_url="https://floor-test.example")
    assert round_qty(client, "BTCUSDT", 0.00067) == pytest.approx(0.001)
    assert floor_qty(client, "BTCUSDT", 0.00067) == 0.0
    assert floor_qty(client, "BTCUSDT", 0.0029) == pytest.approx(0.002)

FEE = PAPER_FEE_RATE
# 老用例按「单笔 20 / 日 50」的名义口径写，改成显式传额度，顺便验证额度可配
LEGACY_LIMITS = {"max_order_margin": 20.0, "max_daily_margin": 50.0, "max_orders_per_minute": 3}


class FakeClient:
    """替身：固定标记价；可让交易所调用失败；记录 signed_post。"""

    def __init__(
        self,
        price: float = 100.0,
        base_url: str = "https://testnet.binancefuture.com",
        leverage: float = 1.0,
        open_notional: float = 0.0,
    ) -> None:
        self.cfg = BinanceConfig(api_key="k", api_secret="s", base_url=base_url)
        self.price = price
        self.leverage = leverage
        self.open_notional = open_notional  # 当前持仓名义（额度闸按它折算保证金占用）
        self.posts: list[tuple[str, dict]] = []
        self.fail: str | None = None

    def mark_price(self, symbol: str) -> float:
        return self.price

    def signed_get(self, path: str, params: dict | None = None):
        if path == "/fapi/v2/positionRisk":
            amt = self.open_notional / self.price if self.price else 0.0
            return [{
                "symbol": "BTCUSDT",
                "leverage": str(self.leverage),
                "positionAmt": str(amt),
                "notional": str(self.open_notional),
            }]
        if path == "/fapi/v1/exchangeInfo":
            return {"symbols": [{
                "symbol": "BTCUSDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001"},
                ],
            }]}
        return {}

    def signed_post(self, path: str, params: dict | None = None) -> dict:
        if self.fail:
            raise RuntimeError(self.fail)
        self.posts.append((path, params or {}))
        return {"orderId": 7, "status": "FILLED"}


@pytest.fixture()
def ledger(tmp_path) -> PaperLedger:
    return PaperLedger(tmp_path / "paper")


class TestPaperLedger:
    def test_round_trip_realizes_pnl_and_fees(self, ledger: PaperLedger) -> None:
        client = FakeClient(100.0)
        first = ledger.place_order(client, "BTCUSDT", "BUY", 1.0)
        assert first["price"] == pytest.approx(100.0)

        client.price = 110.0
        second = ledger.place_order(client, "BTCUSDT", "SELL", 1.0)
        assert second["realized_pnl_usdt"] == pytest.approx(10.0)

        snap = ledger.snapshot(client)
        assert snap["positions"] == []
        expected_cash = 10_000.0 - 100.0 * FEE + 10.0 - 110.0 * FEE
        assert snap["cash_usdt"] == pytest.approx(expected_cash)
        assert snap["realized_pnl"] == pytest.approx(10.0)
        assert snap["fees_paid"] == pytest.approx(210.0 * FEE)
        assert snap["equity_usdt"] == pytest.approx(expected_cash)

    def test_weighted_entry_on_same_direction_adds(self, ledger: PaperLedger) -> None:
        client = FakeClient(100.0)
        ledger.place_order(client, "BTCUSDT", "BUY", 1.0)
        client.price = 120.0
        ledger.place_order(client, "BTCUSDT", "BUY", 1.0)

        pos = ledger.snapshot(client)["positions"][0]
        assert pos["qty"] == pytest.approx(2.0)
        assert pos["entry_price"] == pytest.approx(110.0)

        client.price = 130.0
        receipt = ledger.place_order(client, "BTCUSDT", "SELL", 2.0)
        assert receipt["realized_pnl_usdt"] == pytest.approx(40.0)

    def test_base_sl_survives_partial_close(self, ledger: PaperLedger) -> None:
        """初始止损必须留在账本上：保本移损后复核轨还要靠它算 R。"""
        client = FakeClient(100.0)
        ledger.place_order(
            client, "BTCUSDT", "BUY", 2.0, "MARKET", None, 120.0, 90.0, 1.0,
            base_qty=2.0, base_sl=90.0,
        )
        client.price = 110.0
        ledger.place_order(client, "BTCUSDT", "SELL", 1.0, "MARKET", leverage=1.0)
        ledger.set_protective("BTCUSDT", None, 100.0)  # 保本移损

        state = ledger.load()["positions"]["BTCUSDT"]
        assert state["base_sl"] == pytest.approx(90.0)
        assert state["sl_price"] == pytest.approx(100.0)
        assert state["qty"] == pytest.approx(1.0)

    def test_opened_ms_stamped_once_and_kept_after_partial_close(self, ledger: PaperLedger) -> None:
        """时间止损靠 opened_ms 计时：加仓/减仓都不能把它重置。"""
        client = FakeClient(100.0)
        ledger.place_order(client, "BTCUSDT", "BUY", 2.0, "MARKET", leverage=1.0)
        opened = ledger.load()["positions"]["BTCUSDT"]["opened_ms"]
        assert opened > 0

        client.price = 110.0
        ledger.place_order(client, "BTCUSDT", "BUY", 1.0, "MARKET", leverage=1.0)
        ledger.place_order(client, "BTCUSDT", "SELL", 1.0, "MARKET", leverage=1.0)
        assert ledger.load()["positions"]["BTCUSDT"]["opened_ms"] == opened

    def test_flip_reverses_position_with_new_entry(self, ledger: PaperLedger) -> None:
        client = FakeClient(100.0)
        ledger.place_order(client, "BTCUSDT", "BUY", 0.5)
        client.price = 90.0
        receipt = ledger.place_order(client, "BTCUSDT", "SELL", 1.0)
        assert receipt["realized_pnl_usdt"] == pytest.approx(-5.0)

        pos = ledger.snapshot(client)["positions"][0]
        assert pos["qty"] == pytest.approx(-0.5)
        assert pos["side"] == "空"
        assert pos["entry_price"] == pytest.approx(90.0)

    def test_rejects_below_min_notional(self, ledger: PaperLedger) -> None:
        with pytest.raises(TradeRejected, match="最小"):
            ledger.place_order(FakeClient(100.0), "BTCUSDT", "BUY", 0.01)

    def test_rejects_non_marketable_limit(self, ledger: PaperLedger) -> None:
        with pytest.raises(TradeRejected, match="不可立即成交"):
            ledger.place_order(FakeClient(100.0), "BTCUSDT", "BUY", 1.0, order_type="LIMIT", limit_price=90.0)

    def test_snapshot_without_client_marks_position_unrepriced(self, ledger: PaperLedger) -> None:
        ledger.place_order(FakeClient(100.0), "BTCUSDT", "BUY", 1.0)
        snap = ledger.snapshot(None)
        assert snap["positions"][0]["repriced"] is False
        assert snap["unrealized_usdt"] == pytest.approx(0.0)

    def test_reset_restores_cash_and_keeps_reset_marker(self, ledger: PaperLedger) -> None:
        ledger.place_order(FakeClient(100.0), "BTCUSDT", "BUY", 1.0)
        state = ledger.reset()
        assert state["cash_usdt"] == pytest.approx(10_000.0)
        assert state["positions"] == {}
        snap = ledger.snapshot(None)
        assert snap["positions"] == []
        assert snap["fills"][0]["event"] == "RESET"


class TestLiveGates:
    def test_locked_by_default(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)
        broker = LiveBroker(FakeClient(), tmp_path / "live", limits=LEGACY_LIMITS)
        assert broker.state()["enabled"] is False
        with pytest.raises(TradeRejected, match="关闭"):
            broker.place_market_order("BTCUSDT", "BUY", 1.0, "BTCUSDT:BUY")

    def test_confirm_string_must_match(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        client = FakeClient(10.0)
        broker = LiveBroker(client, tmp_path / "live", limits=LEGACY_LIMITS)
        with pytest.raises(TradeRejected, match="确认串"):
            broker.place_market_order("BTCUSDT", "BUY", 1.0, "BTCUSDT:SELL")
        assert client.posts == []

    def test_per_order_margin_cap(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        client = FakeClient(1_000.0, leverage=1.0)
        broker = LiveBroker(client, tmp_path / "live", limits=LEGACY_LIMITS)
        with pytest.raises(TradeRejected, match="单笔"):
            broker.place_market_order("BTCUSDT", "BUY", 0.05, "BTCUSDT:BUY")  # 50 USDT 名义 = 50 保证金
        assert client.posts == []

    def test_margin_cap_uses_exchange_leverage(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        clear_leverage_cache()
        client = FakeClient(100.0, leverage=10.0)
        broker = LiveBroker(client, tmp_path / "live", limits={"max_order_margin": 3.0, "max_daily_margin": 10.0})
        # 名义 25 USDT ÷ 10 倍 = 2.5 保证金，过闸；名义 35 → 3.5，被拒
        broker.place_market_order("BTCUSDT", "BUY", 0.25, "BTCUSDT:BUY")
        with pytest.raises(TradeRejected, match="单笔保证金"):
            broker.place_market_order("BTCUSDT", "BUY", 0.35, "BTCUSDT:BUY")

    def test_daily_gate_counts_open_margin_not_cumulative(self, tmp_path, monkeypatch) -> None:
        """额度按「同时占用」算：平仓即释放，当天可以反复周转。

        旧口径是「当天累计开出多少」，第一次止损之后当天就再也开不出第二笔，
        与「每天要把 10u 用出去」直接冲突。
        """
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        clear_leverage_cache()
        clear_margin_cache()
        client = FakeClient(
            100.0, leverage=10.0, open_notional=60.0, base_url="https://daily-gate.example",
        )
        broker = LiveBroker(client, tmp_path / "live", limits={"max_order_margin": 4.0, "max_daily_margin": 10.0})
        # 已有 60 名义 = 6 保证金；再来 50 名义 = 5 保证金，6+5 > 10 → 拒
        with pytest.raises(TradeRejected, match="占用保证金"):
            broker.place_market_order("BTCUSDT", "BUY", 0.5, "BTCUSDT:BUY")
        assert client.posts == []

        client.open_notional = 0.0  # 平仓：占用释放
        clear_margin_cache()
        broker.place_market_order("BTCUSDT", "BUY", 0.5, "BTCUSDT:BUY")
        assert len(client.posts) == 1
        assert LIVE_MAX_DAILY_MARGIN == 10.0

    def test_reduce_only_is_not_gated_by_quota(self, tmp_path, monkeypatch) -> None:
        """平仓单是减少敞口的：占用已经满了也必须放行，否则连止损都出不去。"""
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        clear_leverage_cache()
        clear_margin_cache()
        client = FakeClient(
            100.0, leverage=10.0, open_notional=100.0, base_url="https://reduce-gate.example",
        )
        broker = LiveBroker(client, tmp_path / "live", limits={"max_order_margin": 20.0, "max_daily_margin": 10.0})
        broker.place_market_order("BTCUSDT", "SELL", 0.5, "BTCUSDT:SELL", reduce_only=True)
        assert len(client.posts) == 1

    def test_rate_limit_counts_across_restart(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        client = FakeClient(10.0)
        broker = LiveBroker(client, tmp_path / "live", limits=LEGACY_LIMITS)
        for _ in range(3):
            broker.place_market_order("BTCUSDT", "BUY", 0.5, "BTCUSDT:BUY")  # 每笔 5 USDT
        restarted = LiveBroker(client, tmp_path / "live", limits=LEGACY_LIMITS)  # 新实例，仍读同一流水
        with pytest.raises(TradeRejected, match="60 秒"):
            restarted.place_market_order("BTCUSDT", "BUY", 0.5, "BTCUSDT:BUY")

    def test_exchange_error_is_logged_and_raised(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        client = FakeClient(10.0)
        client.fail = "insufficient margin"
        broker = LiveBroker(client, tmp_path / "live", limits=LEGACY_LIMITS)
        with pytest.raises(TradeRejected, match="拒单"):
            broker.place_market_order("BTCUSDT", "BUY", 1.0, "BTCUSDT:BUY")
        log = (tmp_path / "live" / "orders.jsonl").read_text(encoding="utf-8")
        assert '"status": "ERROR"' in log
        assert "insufficient margin" in log

    def test_success_records_receipt_and_usage(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
        client = FakeClient(10.0)
        broker = LiveBroker(client, tmp_path / "live", limits=LEGACY_LIMITS)
        record = broker.place_market_order("BTCUSDT", "BUY", 1.0, "BTCUSDT:BUY")
        assert record["status"] == "SENT"
        assert record["exchange_response"]["status"] == "FILLED"
        state = broker.state()
        assert state["today"]["orders"] == 1
        assert state["today"]["notional_usdt"] == pytest.approx(10.0)
        assert state["is_mainnet"] is False
