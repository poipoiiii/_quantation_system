"""execution.py — 下单执行层（模拟盘优先，真盘需显式关掉 dry_run）。

纪律（agents.md）：
- 默认 dry_run=True：只生成模拟回执，绝不静默打真单；
- 任何下单先过风守卫：名义价值上限、下单频次上限、持仓上限；
- 每笔订单意图与回执追加落盘 trade_log，可审计可复盘；
- 本模块不做策略判断——信号由 research/train 产出，这里只负责执行。
"""

from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from src.api_client import BinanceFuturesClient


class RiskGuardViolation(RuntimeError):
    """风守卫拒绝下单。"""


@dataclass(frozen=True)
class RiskLimits:
    max_order_notional: float = 100.0      # 单笔名义价值上限（USDT）
    max_position_notional: float = 500.0   # 单标的净持仓名义价值上限
    max_orders_per_minute: int = 5         # 下单频次上限


@dataclass
class ExecutionClient:
    """薄执行层：api 负责传输，本类负责守卫、dry_run、审计落盘。"""

    api: BinanceFuturesClient
    limits: RiskLimits = field(default_factory=RiskLimits)
    dry_run: bool = True
    trade_log_dir: Path = Path("experiments")
    _order_times: deque[float] = field(default_factory=deque, init=False)
    _sim_position: dict[str, float] = field(default_factory=dict, init=False)  # dry_run 模拟净持仓（带符号 USDT）

    # ---- 守卫 ---------------------------------------------------------------

    def _check_rate_limit(self) -> None:
        now = time.monotonic()
        while self._order_times and now - self._order_times[0] > 60.0:
            self._order_times.popleft()
        if len(self._order_times) >= self.limits.max_orders_per_minute:
            raise RiskGuardViolation(
                f"60 秒内已下单 {len(self._order_times)} 次，超过上限 {self.limits.max_orders_per_minute}"
            )

    def _check_notional(self, quantity: float, price: float) -> None:
        notional = quantity * price
        if notional > self.limits.max_order_notional:
            raise RiskGuardViolation(
                f"订单名义价值 {notional:.2f} USDT 超过单笔上限 {self.limits.max_order_notional}"
            )

    def _check_position(self, symbol: str, side: str, quantity: float, price: float) -> None:
        current = self._current_position(symbol)
        delta = quantity * price if side == "BUY" else -quantity * price
        if abs(current + delta) > self.limits.max_position_notional:
            raise RiskGuardViolation(
                f"下单后净持仓 {abs(current + delta):.2f} USDT 超过上限 {self.limits.max_position_notional}"
            )

    def _current_position(self, symbol: str) -> float:
        """带符号净持仓（USDT）：dry_run 用内部模拟值，实盘查交易所。"""
        if self.dry_run:
            return self._sim_position.get(symbol, 0.0)
        positions = self.api.signed_get("/fapi/v2/positionRisk", {"symbol": symbol})
        return sum(float(p.get("notional", 0)) for p in positions)  # notional 带符号（多正空负）

    # ---- 执行 ---------------------------------------------------------------

    def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "MARKET",
        price: float | None = None,
        reduce_only: bool = False,
    ) -> dict:
        """下单。守卫顺序：频次 → 名义价值 → 持仓；dry_run 生成模拟回执。"""
        if side not in ("BUY", "SELL"):
            raise ValueError(f"side 必须是 BUY/SELL，收到 {side!r}")
        if quantity <= 0:
            raise ValueError("quantity 必须 > 0")

        if price is None:
            if order_type != "MARKET":
                raise ValueError("LIMIT 单必须显式传 price")
            price = self.api.mark_price(symbol)

        self._check_rate_limit()
        self._check_notional(quantity, price)
        self._check_position(symbol, side, quantity, price)

        self._order_times.append(time.monotonic())
        intent = {
            "ts_ms": int(time.time() * 1000),
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "quantity": quantity,
            "ref_price": price,
            "reduce_only": reduce_only,
            "dry_run": self.dry_run,
        }

        if self.dry_run:
            receipt = {"orderId": None, "status": "DRY_RUN", **intent}
            self._sim_position[symbol] = self._current_position(symbol) + (
                quantity * price if side == "BUY" else -quantity * price
            )
        else:
            params: dict[str, str | int | float] = {
                "symbol": symbol, "side": side, "type": order_type, "quantity": quantity,
            }
            if order_type == "LIMIT":
                params["price"] = price
                params["timeInForce"] = "GTC"
            if reduce_only:
                params["reduceOnly"] = "true"
            resp = self.api.signed_post("/fapi/v1/order", params)
            receipt = {**intent, "exchange_response": resp}

        self._append_trade_log(receipt)
        return receipt

    def test_order(self, symbol: str, side: str, quantity: float) -> dict:
        """官方 /order/test：只校验下单权限与参数，不会真正成交。"""
        return self.api.signed_post("/fapi/v1/order/test", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": quantity,
        })

    # ---- 查询与撤单 ----------------------------------------------------------

    def get_position_notional(self, symbol: str) -> float:
        positions = self.api.signed_get("/fapi/v2/positionRisk", {"symbol": symbol})
        return sum(abs(float(p.get("notional", 0))) for p in positions)

    def cancel_all(self, symbol: str) -> dict:
        """撤掉该标的全部挂单（紧急平仓通道之一）。"""
        return self.api.signed_post("/fapi/v1/allOpenOrdersCancel", {"symbol": symbol})

    # ---- 审计 ----------------------------------------------------------------

    def _append_trade_log(self, receipt: dict) -> None:
        self.trade_log_dir.mkdir(parents=True, exist_ok=True)
        with (self.trade_log_dir / "trade_log.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(receipt, ensure_ascii=False) + "\n")
