"""test_web_live_parity.py — 实盘对齐模拟盘：条件单 / 成交明细 / 对账 / 复盘列 / 卡片。

全程桩替身：不触网、不下单、不发飞书（lark-cli 不会被调用）。
执行与验收由 poi大王 本人负责（agents.md §6.0）。
"""

from __future__ import annotations

import csv
import json
import time

import pytest

from src.api_client import BinanceConfig
from src.web.app import _live_risk_items, _pnl_alert, _reconcile, _trade_source, live_state_reason
from src.web.daily import append_csv, build
from src.web.notify import FeishuNotifier, build_live_card, build_live_watch_message
from src.web.trading import (
    TradeRejected,
    algo_registry,
    expected_positions,
    open_algo_orders,
    place_algo_order,
    place_protective_stop,
    place_protective_tp,
    record_fill,
)

# 与实盘一致的最小 exchangeInfo：XAUUSDT 两位小数，用来验证触发价按 tickSize 取整
EXCHANGE_INFO = {
    "symbols": [{
        "symbol": "XAUUSDT",
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
            {"filterType": "LOT_SIZE", "stepSize": "0.001"},
        ],
    }],
}


class FakeClient:
    """条件单替身：记录 signed_post；可选返回交易所条件单列表或直接抛错。"""

    def __init__(self, dual: bool = True, algo_rows: list[dict] | None = None, raises: str | None = None) -> None:
        self.cfg = BinanceConfig(api_key="k", api_secret="s", base_url="https://testnet.binancefuture.com")
        self.dual = dual
        self.algo_rows = algo_rows
        self.raises = raises
        self.posts: list[tuple[str, dict]] = []

    def signed_get(self, path: str, params: dict | None = None) -> dict:
        if path.endswith("/positionSide/dual"):
            return {"dualSidePosition": self.dual}
        if path.endswith("/exchangeInfo"):
            return EXCHANGE_INFO
        if path.endswith("/openAlgoOrders"):
            if self.raises:
                raise RuntimeError(self.raises)
            return {"orders": self.algo_rows or []}
        raise AssertionError(f"未预期的 GET {path}")

    def signed_post(self, path: str, params: dict | None = None) -> dict:
        self.posts.append((path, params or {}))
        return {"algoId": 4242, "status": "NEW"}


def _fill(payload: dict, tmp_path) -> dict | None:
    return record_fill(payload, tmp_path)


class TestProtectiveOrders:
    def test_stop_goes_through_algo_endpoint_with_close_side(self, tmp_path) -> None:
        client = FakeClient()
        rec = place_protective_stop(client, "BTCUSDT", "BUY", 100.0, -0.03, log_dir=tmp_path)
        path, params = client.posts[0]
        assert path == "/fapi/v1/algoOrder"
        assert params["algoType"] == "CONDITIONAL"
        assert params["type"] == "STOP_MARKET"
        assert params["side"] == "SELL"          # 平多单是卖出
        assert params["positionSide"] == "LONG"  # 双向模式按持仓方向
        assert params["closePosition"] == "true"
        assert params["workingType"] == "MARK_PRICE"
        assert params["triggerPrice"] == pytest.approx(97.0)
        assert rec["kind"] == "SL"
        assert algo_registry(tmp_path)["4242"]["status"] == "NEW"

    def test_tp_for_short_closes_with_buy(self, tmp_path) -> None:
        client = FakeClient()
        place_protective_tp(client, "ETHUSDT", "SELL", 2000.0, -0.05, log_dir=tmp_path)
        params = client.posts[0][1]
        assert params["type"] == "TAKE_PROFIT_MARKET"
        assert params["side"] == "BUY"
        assert params["positionSide"] == "SHORT"
        assert params["triggerPrice"] == pytest.approx(1900.0)

    def test_one_way_account_omits_position_side(self, tmp_path) -> None:
        client = FakeClient(dual=False)
        place_protective_stop(client, "BTCUSDT", "SELL", 100.0, 0.02, log_dir=tmp_path)
        assert "positionSide" not in client.posts[0][1]

    def test_wrong_direction_is_rejected_before_any_request(self, tmp_path) -> None:
        client = FakeClient()
        with pytest.raises(TradeRejected, match="必须低于"):
            place_protective_stop(client, "BTCUSDT", "BUY", 100.0, 0.03, log_dir=tmp_path)
        with pytest.raises(TradeRejected, match="空单止盈"):
            place_protective_tp(client, "BTCUSDT", "SELL", 100.0, 0.03, log_dir=tmp_path)
        assert client.posts == []

    def test_exchange_rejection_is_logged(self, tmp_path) -> None:
        class BadClient(FakeClient):
            def signed_post(self, path: str, params: dict | None = None) -> dict:
                raise RuntimeError("-4120 Order type not supported")

        with pytest.raises(TradeRejected, match="挂单被拒"):
            place_protective_stop(BadClient(), "BTCUSDT", "BUY", 100.0, -0.02, log_dir=tmp_path)
        log = (tmp_path / "algo.jsonl").read_text(encoding="utf-8")
        assert '"status": "ERROR"' in log

    def test_registry_keeps_last_status(self, tmp_path) -> None:
        rows = [
            {"algo_id": "11", "symbol": "BTCUSDT", "kind": "SL", "status": "NEW"},
            {"algo_id": "11", "symbol": "BTCUSDT", "kind": "SL", "status": "TRIGGERED"},
        ]
        (tmp_path / "algo.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        assert algo_registry(tmp_path)["11"]["status"] == "TRIGGERED"

    def test_trigger_is_rounded_to_tick_size(self, tmp_path) -> None:
        # 实盘报错现场：3861.829575 被交易所 400 拒绝，XAUUSDT tickSize 是 0.01
        client = FakeClient()
        rec = place_algo_order(client, "XAUUSDT", "TP", "BUY", 3861.829575, log_dir=tmp_path)
        sent = client.posts[0][1]
        assert sent["triggerPrice"] == pytest.approx(3861.83)
        assert rec["trigger"] == pytest.approx(3861.83)

    def test_exchange_reason_drops_signed_url(self, tmp_path) -> None:
        class HttpError(Exception):
            def read(self) -> bytes:
                return b'{"code":-4014,"msg":"Price not increased by tick size."}'

        class BadClient(FakeClient):
            def signed_post(self, path: str, params: dict | None = None) -> dict:
                raise HttpError("400 Client Error: Bad Request for url: ...signature=SECRET")

        with pytest.raises(TradeRejected) as info:
            place_algo_order(BadClient(), "XAUUSDT", "TP", "BUY", 3861.83, log_dir=tmp_path)
        assert "-4014" in str(info.value)
        assert "signature" not in str(info.value)


class TestFillsAndReconcile:
    def test_fill_requires_executed_quantity(self, tmp_path) -> None:
        zero = {"symbol": "BTCUSDT", "side": "BUY", "ts_ms": 1,
                "exchange_response": {"executedQty": "0", "avgPrice": "0", "orderId": 1}}
        assert _fill(zero, tmp_path) is None
        assert not (tmp_path / "fills.jsonl").exists()

        ok = {"symbol": "BTCUSDT", "side": "BUY", "ts_ms": 1,
              "exchange_response": {"executedQty": "0.01", "avgPrice": "100", "cumQuote": "1",
                                     "orderId": 9, "updateTime": 2}}
        fill = _fill(ok, tmp_path)
        assert fill is not None
        assert fill["price"] == pytest.approx(100.0)
        assert fill["order_id"] == 9
        assert expected_positions(tmp_path) == {"BTCUSDT": pytest.approx(0.01)}

    def test_open_algo_orders_returns_none_when_query_fails(self) -> None:
        assert open_algo_orders(FakeClient(raises="404")) is None
        rows = [{"algoId": 7, "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_MARKET", "triggerPrice": "97"}]
        parsed = open_algo_orders(FakeClient(algo_rows=rows))
        assert parsed is not None and parsed[0]["trigger"] == pytest.approx(97.0)

    def test_reconcile_flags_direction_and_orphan_positions(self) -> None:
        positions = [{"symbol": "BTCUSDT", "side": "LONG", "qty": 0.02}]
        assert _reconcile(positions, {"BTCUSDT": 0.02}) == []
        flipped = _reconcile(positions, {"BTCUSDT": -0.02})
        assert flipped and flipped[0]["exchange"] == pytest.approx(0.02)
        orphan = _reconcile(positions, {"ETHUSDT": 1.0})
        assert [r["symbol"] for r in orphan] == ["ETHUSDT"]
        # 本地完全没有记录的标的（手工仓）不判定，避免天天误报
        assert _reconcile(positions, {}) == []


class TestLiveStates:
    def test_empty_states_are_distinguishable(self) -> None:
        assert live_state_reason({}) == "no_keys"
        assert live_state_reason({"has_keys": True, "error": "boom", "positions": []}) == "read_error"
        assert live_state_reason({"has_keys": True, "enabled": False, "positions": []}) == "locked"
        assert live_state_reason({"has_keys": True, "enabled": True, "positions": []}) == "no_positions"
        assert live_state_reason({"has_keys": True, "enabled": True, "positions": [{}]}) == "ok"


class TestMessageRouting:
    def test_send_can_target_a_specific_group(self, monkeypatch) -> None:
        captured: dict = {}

        class Proc:
            returncode = 0
            stdout = '{"ok": true}'
            stderr = ""

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            return Proc()

        monkeypatch.setattr("src.web.notify.subprocess.run", fake_run)
        # chat_id 为空也能发：只要调用方显式指定了目标群
        notifier = FeishuNotifier(chat_id="", identity="bot", cli_path="lark-cli")
        out = notifier.send("hi", "live_trade", chat_id="oc_event")
        assert out["ok"] is True
        assert "oc_event" in captured["argv"]

    def test_trade_source_only_claims_sl_tp_when_registered(self) -> None:
        local = {"1": {"symbol": "BTCUSDT", "kind": "SL", "close_side": "SELL", "status": "NEW"}}
        assert _trade_source({"symbol": "BTCUSDT", "side": "SELL"}, local) == "SL"
        assert _trade_source({"symbol": "BTCUSDT", "side": "BUY"}, local) == "manual"
        assert _trade_source({"symbol": "ETHUSDT", "side": "SELL"}, local) == "manual"


class TestLiveRisk:
    CFG = {
        "enabled": True, "position_loss_pct": 10, "liq_distance_mult": 2.0,
        "drawdown_pct": 8, "quota_alert_pct": [60, 90], "cooldown_s": 3600,
    }

    def _positions(self) -> list[dict]:
        return [{"symbol": "BTCUSDT", "qty": 0.01, "mark_price": 100.0,
                 "unrealized_usdt": -0.2, "liq_price": 99.5}]

    def _watch(self) -> list[dict]:
        return [{"symbol": "BTCUSDT", "sl": {"trigger": 95.0}}]

    def test_flags_loss_liquidation_and_quota(self) -> None:
        from src.web import app as webapp

        webapp._LIVE_RISK_SENT.clear()
        items = _live_risk_items(
            {"equity_usdt": 10.0}, self._positions(), self._watch(),
            {"date_utc": "2026-12-05", "open_margin_usdt": 9.5}, self.CFG,
        )
        keys = {i["key"] for i in items}
        assert {"loss", "liq", "quota"} <= keys
        # 冷却后同一条件不再重复推
        again = _live_risk_items(
            {"equity_usdt": 10.0}, self._positions(), self._watch(),
            {"date_utc": "2026-12-05", "open_margin_usdt": 9.5}, self.CFG,
        )
        assert again == []
        webapp._LIVE_RISK_SENT.clear()

    def test_pnl_alert_waits_for_threshold_and_resets_on_position_change(self) -> None:
        from src.web import app as webapp

        cfg = {"pnl_alert_usdt": 1.0, "pnl_cooldown_s": 0}
        webapp._LIVE_PNL_STATE.update({"signature": None, "last": None, "ts": 0.0})
        one = {"positions": [{"symbol": "BTCUSDT", "unrealized_usdt": 0.2}]}
        assert _pnl_alert(one, cfg) is None  # 第一拍只建基准
        two = {"positions": [{"symbol": "BTCUSDT", "unrealized_usdt": 1.4}]}
        card = _pnl_alert(two, cfg)
        # 提醒已改成飞书卡片，按整卡文本比对，避免绑定具体元素结构
        assert card is not None and "+1.20" in str(card)
        # 持仓集合变了：只重置基准，不推「变化」
        other = {"positions": [{"symbol": "ETHUSDT", "unrealized_usdt": 9.0}]}
        assert _pnl_alert(other, cfg) is None
        webapp._LIVE_PNL_STATE.update({"signature": None, "last": None, "ts": 0.0})


class TestLiveCard:
    def test_card_carries_income_and_protective_state(self) -> None:
        live = {
            "account": {"equity_usdt": 10.0, "available_usdt": 9.0, "unrealized_usdt": 1.0},
            "positions": [{
                "symbol": "BTCUSDT", "side": "LONG", "qty": 0.01, "entry_price": 100.0,
                "mark_price": 110.0, "unrealized_usdt": 0.1, "liq_price": 50.0,
            }],
            "today_income": {"realized": 0.5, "commission": -0.01},
            "watch": {
                "ts_ms": int(time.time() * 1000), "source": "exchange",
                "items": [{"symbol": "BTCUSDT", "sl": {"present": False},
                           "tp": {"present": True, "trigger": 150.0}}],
            },
        }
        card = build_live_card(live=live)
        assert card["header"]["template"] == "red"
        text = json.dumps(card, ensure_ascii=False)
        assert "距 SL" in text
        assert "条件单 SL 缺" in text and "TP 有" in text
        assert "+0.50" in text  # 当日已实现

    def test_watch_message_lists_missing_orders(self) -> None:
        watch = {
            "ts_ms": int(time.time() * 1000), "source": "exchange",
            "items": [{"symbol": "BTCUSDT",
                       "sl": {"present": False, "action": "已补挂 @ 97"},
                       "tp": {"present": True}}],
            "recon": [], "errors": [],
        }
        text = build_live_watch_message(watch)
        assert "BTCUSDT 止损缺失" in text and "已补挂" in text


class TestDailyLiveColumns:
    def test_live_columns_and_old_rows_stay_compatible(self, tmp_path) -> None:
        paper_dir = tmp_path / "paper"
        paper_dir.mkdir()
        live_dir = tmp_path / "live"
        live_dir.mkdir()
        now_ms = int(time.time() * 1000)
        (live_dir / "fills.jsonl").write_text(
            json.dumps({"ts_ms": now_ms, "symbol": "BTCUSDT", "side": "BUY", "qty": 0.01, "price": 100.0}) + "\n",
            encoding="utf-8",
        )
        payload = {"equity_usdt": 1000.0, "return_pct": 0.0, "cash_usdt": 1000.0,
                   "positions": [], "peak_equity_usdt": 1000.0, "drawdown_pct": 0.0}
        live = {
            "has_keys": True, "error": None,
            "positions": [{"symbol": "BTCUSDT", "side": "LONG", "qty": 0.01,
                           "entry_price": 100.0, "unrealized_usdt": 1.0}],
            "today_income": {"realized": 3.5, "commission": -0.2, "funding": -0.05},
            "watch": {"items": [{"symbol": "BTCUSDT", "sl": {"present": False}}]},
        }
        rep = build(payload, paper_dir, now_ms, live=live, live_dir=live_dir)
        assert rep["live_trades"] == 1
        assert rep["live_realized"] == pytest.approx(3.5)
        assert rep["live_fees"] == pytest.approx(-0.2)
        assert rep["live_funding"] == pytest.approx(-0.05)
        assert rep["live_positions"] == 1
        assert rep["live_missing_sl"] == 1

        csv_path = tmp_path / "daily_review.csv"
        csv_path.write_text("date,equity\n2026-01-01,1000.0\n", encoding="utf-8")
        append_csv(csv_path, rep)
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 2
        old = next(r for r in rows if r["date"] == "2026-01-01")
        assert old["live_trades"] == ""  # 旧行不重算，新列留空
        today = next(r for r in rows if r["date"] == rep["date"])
        assert today["live_trades"] == "1"

    def test_live_columns_blank_without_keys(self, tmp_path) -> None:
        paper_dir = tmp_path / "paper"
        paper_dir.mkdir()
        rep = build({"positions": []}, paper_dir, int(time.time() * 1000), live={"has_keys": False})
        assert rep["live_realized"] is None
        assert rep["live_positions"] is None
        assert rep["live_trades"] == 0
