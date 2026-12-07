"""src/web/trading.py — 看板的下单通道：模拟盘本地账本 + 实盘硬额度闸门。

纪律（agents.md）：
- 模拟盘不接交易所撮合：本地按标记价立即成交，手续费照扣，逐笔记账落盘；
- 实盘默认关闭：必须同时满足「.env 打开 LIVE_TRADING_ENABLED」与「请求携带
  精确确认串」两道闸，再叠加单笔保证金、同时占用保证金、每分钟频次三道额度闸；
- 实盘只允许 MARKET（不挂单、不留未成交名义），每笔意图与回执都落盘；
- 两个账本互不相通：模拟盘数据绝不写入实盘流水，反之亦然。

账本位置：data/paper/{state.json,fills.jsonl}、data/live/orders.jsonl
（均已在 .gitignore 排除，属于本机运行态数据，不入库。）
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from pathlib import Path
from typing import Any

from src.api_client import BinanceFuturesClient

# ---- 常量：额度上限写死在代码里，改额度必须改代码并重新启动，不能从请求传入 ----

PAPER_START_CASH = 100.0             # 模拟盘初始现金（USDT）
# 从 10000 降到 100：模拟盘存在的意义是给实盘当对照组，两边资金量级必须接近。
# 用 10000 的模拟盘去对标 10 USDT 的实盘，胜率、手续费占比、单笔波动全都不同量级，
# 比出来的差异没有信息量。实盘起始资金也将按 100 USDT 规划。
PAPER_FEE_RATE = 0.0005              # 与币安 UM 吃单档同量级，仅用于演练
MIN_ORDER_NOTIONAL = 5.0             # 币安 UM 最小名义价值（USDT）

# 实盘额度改为「保证金口径」：名义 = 保证金 × 杠杆，10 USDT 的账户用 90% 保证金
# 在 10 倍下就是约 90 USDT 名义。数值由 config.yaml 的 live_limits 覆盖。
LIVE_MAX_ORDER_MARGIN = 3.0          # 单笔保证金上限（USDT）
LIVE_MAX_DAILY_MARGIN = 10.0         # 同时占用保证金上限（USDT）：平仓即释放，可反复周转
LIVE_MAX_ORDERS_PER_MINUTE = 3       # 实盘每分钟下单次数上限

SYMBOL_RE = re.compile(r"^[A-Z0-9]{5,20}$")
# 杠杆上限：模型按波动给倍数，10 倍是硬顶（再高强平距离会吞掉止损）。
MAX_LEVERAGE = 10.0
SIDES = ("BUY", "SELL")

_lock = threading.Lock()


class TradeRejected(RuntimeError):
    """下单被守卫拒绝；消息直接展示给用户。"""


def _utc_day(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def _now_ms() -> int:
    return int(time.time() * 1000)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    # Windows 上并发读盘偶尔会让 replace 报 PermissionError（共享冲突），
    # 无人值守跑一整晚时不能因此丢掉一次落盘，短重试即可。
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # 损坏行跳过，不猜测补值
    return rows


def validate_order(symbol: str, side: str, quantity: float) -> None:
    if not SYMBOL_RE.match(symbol or ""):
        raise TradeRejected(f"标的名不合法：{symbol!r}（示例 BTCUSDT）")
    if side not in SIDES:
        raise TradeRejected(f"方向必须是 BUY/SELL，收到 {side!r}")
    if not (quantity > 0):
        raise TradeRejected("数量必须大于 0")


# ---------------------------------------------------------------- 模拟盘


@dataclass(frozen=True)
class PaperLedger:
    """本地模拟盘账本：现金 + 带符号持仓，按标记价逐笔重估。"""

    dir: Path
    start_cash: float = PAPER_START_CASH
    fee_rate: float = PAPER_FEE_RATE

    @property
    def state_path(self) -> Path:
        return self.dir / "state.json"

    @property
    def fills_path(self) -> Path:
        return self.dir / "fills.jsonl"

    def _default_state(self) -> dict[str, Any]:
        now = _now_ms()
        return {
            "created_ms": now,
            "updated_ms": now,
            "start_cash_usdt": self.start_cash,
            "cash_usdt": self.start_cash,
            "realized_pnl": 0.0,
            "fees_paid": 0.0,
            # 峰值权益：组合层回撤降档的分母。只增不减，重置账本时回到起始现金。
            "peak_equity": self.start_cash,
            "positions": {},
        }

    def load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return self._default_state()
        for key, value in self._default_state().items():
            state.setdefault(key, value)
        state.setdefault("positions", {})
        return state

    def save(self, state: dict[str, Any]) -> None:
        state["updated_ms"] = _now_ms()
        _atomic_write(self.state_path, json.dumps(state, ensure_ascii=False, indent=2))

    def reset(self, cash: float | None = None, reason: str = "") -> dict[str, Any]:
        """重置账本；cash 给定时以它作为起始现金（含峰值权益基准）。

        reason 写进 RESET 流水，用来回答「这一轮为什么重开」。
        没有它的时候，多次重置之后没人能说清每轮的起点和动机，
        跨轮统计就没法解释——这正是模拟盘胜率长期不可信的一个来源。
        """
        with _lock:
            state = self._default_state()
            if cash is not None and float(cash) > 0:
                state["cash_usdt"] = float(cash)
                state["start_cash_usdt"] = float(cash)
                state["peak_equity"] = float(cash)
            self.save(state)
            _append_jsonl(self.fills_path, {
                "ts_ms": _now_ms(),
                "event": "RESET",
                "cash_usdt": state["cash_usdt"],
                "reason": reason.strip(),
            })
            return state

    # -- 撮合 ---------------------------------------------------------------

    def place_order(
        self,
        client: BinanceFuturesClient,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "MARKET",
        limit_price: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
        leverage: float = 1.0,
        reason: str | None = None,
        base_qty: float | None = None,
        base_sl: float | None = None,
    ) -> dict[str, Any]:
        """即时成交演练：市价按标记价；限价只在可立即成交时接受。

        tp_price / sl_price 是保护价位，只挂在本账本上，由 src/web/guard.py 的
        风控闸按标记价判定；不影响本次成交价，也不会真的向交易所发单。

        reason：成交类型（TP/SL/WICK）。缺省沿用 order_type，让风控平仓在流水里
        与人工市价单可区分，同时保持历史记录里 `type in ("TP","SL")` 的读取口径。
        base_qty：建仓时的目标数量。部分减仓后据此回补到原仓位规模，不受价格漂移影响。
        base_sl：建仓时的初始止损。持仓复核轨按它算 R，保本移损后仍能继续分档止盈。
        """
        validate_order(symbol, side, quantity)
        order_type = (order_type or "MARKET").upper()
        if order_type not in ("MARKET", "LIMIT"):
            raise TradeRejected(f"模拟盘只支持 MARKET/LIMIT，收到 {order_type!r}")

        mark = client.mark_price(symbol)
        if order_type == "MARKET":
            price = mark
        else:
            if limit_price is None or limit_price <= 0:
                raise TradeRejected("限价单必须给出正的限价")
            price = float(limit_price)
            crossing = (side == "BUY" and price >= mark) or (side == "SELL" and price <= mark)
            if not crossing:
                raise TradeRejected(
                    f"限价 {price} 相对标记价 {mark} 不可立即成交；模拟盘没有挂单簿，"
                    "不接受挂单（避免假装已成交）"
                )

        notional = quantity * price
        if notional < MIN_ORDER_NOTIONAL:
            raise TradeRejected(
                f"名义价值 {notional:.2f} USDT 低于交易所最小 {MIN_ORDER_NOTIONAL:.0f} USDT"
            )

        for name, level in (("止盈", tp_price), ("止损", sl_price)):
            if level is not None and level <= 0:
                raise TradeRejected(f"{name}价必须为正")
        if side == "BUY":
            if tp_price is not None and tp_price <= price:
                raise TradeRejected(f"多单止盈 {tp_price} 必须高于成交价 {price}")
            if sl_price is not None and sl_price >= price:
                raise TradeRejected(f"多单止损 {sl_price} 必须低于成交价 {price}")
        else:
            if tp_price is not None and tp_price >= price:
                raise TradeRejected(f"空单止盈 {tp_price} 必须低于成交价 {price}")
            if sl_price is not None and sl_price <= price:
                raise TradeRejected(f"空单止损 {sl_price} 必须高于成交价 {price}")

        leverage = float(leverage)
        if not 1 <= leverage <= MAX_LEVERAGE:
            raise TradeRejected(f"杠杆必须在 1–{MAX_LEVERAGE} 倍之间，收到 {leverage}")

        with _lock:
            state = self.load()
            used_margin = sum(
                abs(float(p.get("qty", 0))) * float(p.get("entry_price", 0)) / max(float(p.get("leverage", 1)), 1)
                for p in state["positions"].values()
            )
            prev = state["positions"].get(symbol)
            if prev is not None:  # 同标的加仓时先释放旧保证金
                used_margin -= abs(float(prev.get("qty", 0))) * float(prev.get("entry_price", 0)) / max(
                    float(prev.get("leverage", 1)), 1
                )
            available = float(state["cash_usdt"]) - used_margin
            # 只有「增加敞口」的那部分需要新保证金：平仓/减仓单必须放行，
            # 否则一次行情翻转（先平后开）会被自己的保证金校验锁死。
            prev_qty = abs(float(prev.get("qty", 0))) if prev is not None else 0.0
            same_side = prev is not None and (float(prev.get("qty", 0)) > 0) == (side == "BUY")
            increase = quantity if same_side else max(0.0, quantity - prev_qty)
            required_margin = increase * price / leverage
            if required_margin > available + 1e-9:
                raise TradeRejected(
                    f"保证金不足：本单需 {required_margin:.2f}，可用 {available:.2f} USDT"
                )
            fee = notional * self.fee_rate
            opened_before = prev is not None and float(prev.get("qty", 0)) != 0
            realized = self._apply_fill(state, symbol, side, quantity, price)
            pos = state["positions"].get(symbol)
            if pos is not None:
                pos["leverage"] = leverage
                if not opened_before:
                    pos["opened_ms"] = _now_ms()  # 时间止损的计时起点
                if tp_price is not None:
                    pos["tp_price"] = round(float(tp_price), 8)
                if sl_price is not None:
                    pos["sl_price"] = round(float(sl_price), 8)
                if base_qty is not None:
                    pos["base_qty"] = round(abs(float(base_qty)), 8)
                if base_sl is not None:
                    pos["base_sl"] = round(float(base_sl), 8)
            state["cash_usdt"] += realized - fee
            state["realized_pnl"] += realized
            state["fees_paid"] += fee
            self.save(state)

            receipt = {
                "ts_ms": _now_ms(),
                "event": "FILL",
                "mode": "PAPER",
                "symbol": symbol,
                "side": side,
                "type": reason or order_type,
                "quantity": round(quantity, 8),
                "price": round(price, 8),
                "notional_usdt": round(notional, 4),
                "fee_usdt": round(fee, 6),
                "realized_pnl_usdt": round(realized, 6),
                "mark_price": round(mark, 8),
                "cash_after_usdt": round(state["cash_usdt"], 6),
                "tp_price": (pos or {}).get("tp_price"),
                "sl_price": (pos or {}).get("sl_price"),
                "leverage": (pos or {}).get("leverage", 1.0),
            }
            _append_jsonl(self.fills_path, receipt)
            return {**receipt, "state": self._public_state(state)}

    @staticmethod
    def _apply_fill(state: dict[str, Any], symbol: str, side: str, quantity: float, price: float) -> float:
        """带符号持仓的加权开仓 / 减仓实现，返回本笔已实现盈亏。"""
        signed = quantity if side == "BUY" else -quantity
        pos = state["positions"].get(symbol)
        if not pos or float(pos.get("qty", 0)) == 0:
            state["positions"][symbol] = {"qty": signed, "entry_price": price}
            return 0.0

        old_qty = float(pos["qty"])
        entry = float(pos["entry_price"])
        if old_qty * signed > 0:  # 同向加仓：加权平均成本
            total = old_qty + signed
            pos["entry_price"] = (entry * abs(old_qty) + price * abs(signed)) / abs(total)
            pos["qty"] = total
            return 0.0

        closed = min(abs(signed), abs(old_qty))
        direction = 1.0 if old_qty > 0 else -1.0
        realized = (price - entry) * closed * direction
        remaining = old_qty + signed
        if abs(remaining) < 1e-12:
            del state["positions"][symbol]
        else:
            pos["qty"] = remaining
            if remaining * old_qty < 0:  # 反手：新仓成本按本次成交价
                pos["entry_price"] = price
        return realized

    def _public_state(self, state: dict[str, Any]) -> dict[str, Any]:
        return {
            "cash_usdt": round(state["cash_usdt"], 6),
            "realized_pnl": round(state["realized_pnl"], 6),
            "fees_paid": round(state["fees_paid"], 6),
        }

    # -- 查询 ---------------------------------------------------------------

    def set_protective(self, symbol: str, tp_price: float | None = None, sl_price: float | None = None) -> None:
        """给已有持仓补/改保护价，不动仓位与现金。"""
        with _lock:
            state = self.load()
            pos = state["positions"].get(symbol)
            if pos is None or float(pos.get("qty", 0)) == 0:
                raise TradeRejected(f"{symbol} 没有持仓，无法设置止盈止损")
            if tp_price is not None:
                pos["tp_price"] = round(float(tp_price), 8)
            if sl_price is not None:
                pos["sl_price"] = round(float(sl_price), 8)
            state["updated_ms"] = _now_ms()
            self.save(state)

    def mark_peak(self, equity_usdt: float, tolerance: float = 0.01) -> float:
        """记录权益峰值并返回当前峰值；只有抬升超过 tolerance 才落盘，避免每拍写账本。"""
        with _lock:
            state = self.load()
            peak = float(state.get("peak_equity") or 0.0)
            if peak <= 0:
                peak = float(equity_usdt)
                state["peak_equity"] = round(peak, 6)
                state["updated_ms"] = _now_ms()
                self.save(state)
                return peak
            if float(equity_usdt) > peak * (1 + tolerance):
                peak = float(equity_usdt)
                state["peak_equity"] = round(peak, 6)
                state["updated_ms"] = _now_ms()
                self.save(state)
            return peak

    def set_opened(self, symbol: str, ts_ms: int) -> None:
        """补记建仓时间（老仓位没有 opened_ms 时用），供时间止损计时。"""
        with _lock:
            state = self.load()
            pos = state["positions"].get(symbol)
            if pos is None or pos.get("opened_ms"):
                return
            pos["opened_ms"] = int(ts_ms)
            state["updated_ms"] = _now_ms()
            self.save(state)

    def set_trimmed(self, symbol: str, ts_ms: int) -> None:
        """记录「按阶梯止盈减过仓」，落盘是为了重启后不再被 rebalance 自动补回。

        减仓锁只存在内存里，进程一重启就丢；没有这个标记的话，重启后第一拍
        会把 +2R 减掉的半仓按 base_qty 原样买回来，等于把止盈动作撤销。
        """
        with _lock:
            state = self.load()
            pos = state["positions"].get(symbol)
            if pos is None:
                return
            pos["trimmed_ms"] = int(ts_ms)
            state["updated_ms"] = _now_ms()
            self.save(state)

    def snapshot(self, client: BinanceFuturesClient | None) -> dict[str, Any]:
        state = self.load()

        marks: dict[str, float] = {}
        if client is not None:
            for symbol, pos in state["positions"].items():
                if float(pos.get("qty", 0)) == 0:
                    continue
                try:
                    marks[symbol] = client.mark_price(symbol)
                except Exception:
                    continue  # 取不到就不重估，下面按成本价展示并标缺口

        positions: list[dict[str, Any]] = []
        unrealized = 0.0
        for symbol, pos in state["positions"].items():
            qty = float(pos.get("qty", 0))
            entry = float(pos.get("entry_price", 0))
            if qty == 0:
                continue
            mark = marks.get(symbol, entry)
            repriced = symbol in marks
            upl = (mark - entry) * qty
            unrealized += upl
            lev = max(float(pos.get("leverage", 1.0)), 1.0)
            notional = abs(qty * mark)
            positions.append({
                "symbol": symbol,
                "qty": round(qty, 8),
                "side": "多" if qty > 0 else "空",
                "entry_price": round(entry, 8),
                "mark_price": round(mark, 8),
                "notional_usdt": round(notional, 4),
                "unrealized_usdt": round(upl, 6),
                "repriced": repriced,
                "tp_price": pos.get("tp_price"),
                "sl_price": pos.get("sl_price"),
                "opened_ms": pos.get("opened_ms"),
                "leverage": lev,
                "margin_usdt": round(notional / lev, 4),
                # 简化强平价：忽略维持保证金与逐仓/全仓差异，只用 1/杠杆 估距离
                "liq_price": round(entry * (1 - 1 / lev) if qty > 0 else entry * (1 + 1 / lev), 8),
            })

        margin_used = sum(p["margin_usdt"] for p in positions)
        gross_notional = sum(p["notional_usdt"] for p in positions)

        cash = float(state["cash_usdt"])
        equity = cash + unrealized
        # 峰值只报存量，不在读路径上写盘：抬升由 risk_context 统一处理。
        peak = max(float(state.get("peak_equity") or 0.0), equity)
        fills = _read_jsonl(self.fills_path)
        # 重置之后现金与持仓归零，成交笔数也要跟着归零，否则「成交 N 笔」与账本对不上；
        # 流水本身不删，重置记录仍留在底账里。
        last_reset = max((i for i, f in enumerate(fills) if f.get("event") == "RESET"), default=-1)
        start_cash = float(state.get("start_cash_usdt") or self.start_cash)
        return {
            "start_cash_usdt": round(start_cash, 6),
            "cash_usdt": round(cash, 6),
            "realized_pnl": round(float(state["realized_pnl"]), 6),
            "fees_paid": round(float(state["fees_paid"]), 6),
            "unrealized_usdt": round(unrealized, 6),
            "equity_usdt": round(cash + unrealized, 6),
            "peak_equity_usdt": round(peak, 6),
            "drawdown_pct": round((peak - equity) / peak, 6) if peak > 0 else 0.0,
            "margin_used_usdt": round(margin_used, 4),
            "gross_notional_usdt": round(gross_notional, 4),
            "available_margin_usdt": round(cash + unrealized - margin_used, 4),
            "account_leverage": round(gross_notional / (cash + unrealized), 4) if cash + unrealized > 0 else None,
            "max_leverage": MAX_LEVERAGE,
            "return_pct": round((cash + unrealized - start_cash) / start_cash, 6),
            "positions": positions,
            "marks": {k: round(v, 8) for k, v in marks.items()},
            "fills": list(reversed(fills[-40:])),
            "fill_count": sum(1 for f in fills[last_reset + 1:] if f.get("event") == "FILL"),
            "fee_rate": self.fee_rate,
            "created_ms": int(state.get("created_ms") or 0),
            "updated_ms": int(state.get("updated_ms") or 0),
        }


# ---------------------------------------------------------------- 实盘


_LEV_CACHE: dict[str, Any] = {"ts": 0.0, "base": "", "map": {}}


def leverage_map(client: BinanceFuturesClient, ttl_s: float = 60.0) -> dict[str, float]:
    """每个标的在交易所的当前杠杆（positionRisk 自带 leverage）。

    保证金口径必须用交易所的真实杠杆算，不能用模型假设的倍数；
    查不到就沿用上次的映射（空表时调用方按 1 倍保守处理）。
    """
    now = time.time()
    base = getattr(getattr(client, "cfg", None), "base_url", "")
    if _LEV_CACHE["base"] == base and now - float(_LEV_CACHE["ts"]) < ttl_s:
        return dict(_LEV_CACHE["map"])
    try:
        rows = client.signed_get("/fapi/v2/positionRisk")
    except Exception:
        return dict(_LEV_CACHE["map"])
    table: dict[str, float] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("symbol"):
            continue
        try:
            table[str(row["symbol"])] = float(row.get("leverage") or 1)
        except (TypeError, ValueError):
            continue
    _LEV_CACHE.update({"ts": now, "base": base, "map": table})
    return dict(table)


def set_leverage(client: BinanceFuturesClient, symbol: str, leverage: int) -> float:
    """把交易所侧杠杆设成指定倍数，返回设置后交易所的实际读数。

    历史坑（2026-12-06 实测）：代码只用 leverage_map 的读数算手数，却从不改交易所
    杠杆，ETHUSDT 在交易所是逐仓 150x —— 名义按 12x 算（52.9 USDT），交易所只收
    0.35 USDT 保证金，强平价离成本价 0.3%，止损（-4.8%）还没碰到就先被强平。
    设完必须重新读一遍，调用方拿返回值做校验，不能假设设置一定生效。
    """
    lev = int(max(1, min(int(leverage), 125)))
    client.signed_post("/fapi/v1/leverage", {"symbol": symbol, "leverage": lev})
    _LEV_CACHE["ts"] = 0.0  # 让 leverage_map 重新拉一遍，别拿到旧读数
    return float(leverage_map(client, ttl_s=0).get(symbol) or 0.0)


_MARGIN_CACHE: dict[str, Any] = {"ts": 0.0, "base": "", "value": 0.0}

def positions_margin(client: BinanceFuturesClient, ttl_s: float = 2.0) -> float:
    """当前持仓占用的保证金合计：Σ(|名义| ÷ 该标的交易所杠杆)。

    日额度按「同时占用」计而不是「当天累计开出去多少」：平仓即释放，10 USDT
    的账户才能在一天里反复周转。这里读 positionRisk，与 leverage_map 同源，
    但缓存更短——名义额要跟着标记价走，60 秒前的占用可能已经差出半个仓位。
    """
    now = time.time()
    base = getattr(getattr(client, "cfg", None), "base_url", "")
    if _MARGIN_CACHE["base"] == base and now - float(_MARGIN_CACHE["ts"]) < ttl_s:
        return float(_MARGIN_CACHE["value"])
    rows = client.signed_get("/fapi/v2/positionRisk")
    if isinstance(rows, dict):  # 出错时币安返回 {"code":..,"msg":..}
        raise TradeRejected(f"持仓读取失败：{rows.get('msg') or rows}")
    total = 0.0
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            notional = abs(float(row.get("notional") or 0))
            if notional <= 0:
                continue
            total += notional / max(float(row.get("leverage") or 1.0), 1.0)
        except (TypeError, ValueError):
            continue
    _MARGIN_CACHE.update({"ts": now, "base": base, "value": total})
    return total


@dataclass
class LiveBroker:
    """实盘通道：默认关闭，双重开闸 + 三道额度闸，只允许市价单。

    额度按保证金计（名义 ÷ 该标的在交易所的杠杆），因为 10 USDT 的账户真正
    能拿出来的就是钱包里的钱，杠杆只是把保证金放大成名义。
    """

    client: BinanceFuturesClient
    log_dir: Path
    limits: dict[str, Any] = field(default_factory=dict)

    def lim(self, key: str, default: float) -> float:
        value = self.limits.get(key)
        try:
            return float(default if value is None else value)
        except (TypeError, ValueError):
            return float(default)

    @property
    def log_path(self) -> Path:
        return self.log_dir / "orders.jsonl"

    def enabled(self) -> bool:
        return os.environ.get("LIVE_TRADING_ENABLED", "").strip().lower() in {"1", "true", "yes"}

    def _orders(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.log_path)

    def leverage(self, symbol: str) -> float:
        return float(leverage_map(self.client).get(symbol) or 1.0)

    def _today_usage(self) -> tuple[float, float, int]:
        """返回 (已用保证金, 已用名义, 单数)。

        老流水没有 margin_usdt 字段，按「名义 / 杠杆上限」折算——宁可少算，
        也不能因为换口径把当天整段时间的历史单当成压满。
        """
        today = _utc_day(_now_ms())
        margin = 0.0
        notional = 0.0
        count = 0
        for row in self._orders():
            if _utc_day(int(row.get("ts_ms") or 0)) != today:
                continue
            if row.get("status") in ("SENT", "ERROR"):
                count += 1
                if row.get("status") == "SENT":
                    used = float(row.get("notional_usdt") or 0)
                    notional += used
                    stored = row.get("margin_usdt")
                    margin += float(stored) if stored is not None else used / max(MAX_LEVERAGE, 1.0)
        return margin, notional, count

    def _minute_orders(self) -> int:
        since = _now_ms() - 60_000
        return sum(1 for row in self._orders() if int(row.get("ts_ms") or 0) >= since)

    def state(self, open_margin: float | None = None) -> dict[str, Any]:
        margin, notional, count = self._today_usage()
        base = self.client.cfg.base_url
        daily_cap = self.lim("max_daily_margin", LIVE_MAX_DAILY_MARGIN)
        if open_margin is None:
            try:
                open_margin = positions_margin(self.client)
            except Exception:
                open_margin = margin  # 读不到持仓就退回累计口径：只会更保守，不会放大
        return {
            "enabled": self.enabled(),
            "base_url": base,
            "is_mainnet": "testnet" not in base.lower(),
            "has_keys": bool(self.client.cfg.api_key and self.client.cfg.api_secret),
            "limits": {
                "max_order_margin": self.lim("max_order_margin", LIVE_MAX_ORDER_MARGIN),
                "max_daily_margin": daily_cap,
                "max_orders_per_minute": int(self.lim("max_orders_per_minute", LIVE_MAX_ORDERS_PER_MINUTE)),
                "max_leverage": self.lim("max_leverage", MAX_LEVERAGE),
                "min_notional": MIN_ORDER_NOTIONAL,
                "order_types": ["MARKET"],
            },
            "today": {
                "date_utc": _utc_day(_now_ms()),
                "margin_usdt": round(margin, 4),            # 当日累计开出（复盘/对账用）
                "open_margin_usdt": round(open_margin, 4),  # 当前占用（额度闸用）
                "notional_usdt": round(notional, 4),
                "orders": count,
                "remaining_margin_usdt": round(max(0.0, daily_cap - open_margin), 4),
            },
            "recent": list(reversed(self._orders()[-25:])),
            "confirm_hint": "确认串格式：标的:方向，例如 BTCUSDT:BUY",
        }

    def place_market_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        confirm: str,
        reduce_only: bool = False,
        gate: dict[str, Any] | None = None,
        origin: str = "manual",
        leverage: float | None = None,
        open_margin: float | None = None,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        validate_order(symbol, side, quantity)
        if not self.enabled():
            raise TradeRejected("实盘通道关闭：需在 .env 设置 LIVE_TRADING_ENABLED=1 并重启看板")
        expected = f"{symbol}:{side}"
        if (confirm or "").strip().upper() != expected:
            raise TradeRejected(f"确认串不匹配：需精确输入 {expected}")

        mark = self.client.mark_price(symbol)
        # 限价单按挂单价算名义（逆势挂单比标记价更差，用更差的价格校验额度才是保守的）
        ref = float(limit_price) if limit_price else mark
        notional = quantity * ref
        if notional < MIN_ORDER_NOTIONAL:
            raise TradeRejected(
                f"名义价值 {notional:.2f} USDT 低于交易所最小 {MIN_ORDER_NOTIONAL:.0f} USDT"
            )
        floor_notional = symbol_min_notional(self.client, symbol)
        if notional < floor_notional:
            raise TradeRejected(
                f"{symbol} 名义 {notional:.2f} USDT 低于该标的最小 {floor_notional:g} USDT"
            )
        lev = float(leverage or self.leverage(symbol) or 1.0)
        margin = notional / max(lev, 1.0)
        order_cap = self.lim("max_order_margin", LIVE_MAX_ORDER_MARGIN)
        if margin > order_cap:
            raise TradeRejected(
                f"单笔保证金 {margin:.2f} USDT（名义 {notional:.2f} ÷ {lev:g}×）超过上限 {order_cap:g} USDT"
            )
        # 日额度按「同时占用」判定：平仓即释放，否则一天里第一次止损之后就再也开不出
        # 第二笔（当前持仓已计入 open_margin，加仓时加的是增量，不会被重复计算）。
        # 平仓单是减少敞口的，不占额度。
        if not reduce_only:
            used = positions_margin(self.client) if open_margin is None else float(open_margin)
            daily_cap = self.lim("max_daily_margin", LIVE_MAX_DAILY_MARGIN)
            if used + margin > daily_cap:
                raise TradeRejected(
                    f"当前占用保证金 {used:.2f} + 本笔 {margin:.2f} 超过上限 {daily_cap:g} USDT"
                )
        per_minute = int(self.lim("max_orders_per_minute", LIVE_MAX_ORDERS_PER_MINUTE))
        if self._minute_orders() >= per_minute:
            raise TradeRejected(f"60 秒内下单次数已达上限 {per_minute}")

        intent = {
            "ts_ms": _now_ms(),
            "mode": "LIVE",
            "origin": origin,
            "symbol": symbol,
            "side": side,
            "type": "LIMIT" if limit_price else "MARKET",
            "quantity": quantity,
            "mark_price": round(mark, 8),
            "limit_price": round(float(limit_price), 8) if limit_price else None,
            "notional_usdt": round(notional, 4),
            "margin_usdt": round(margin, 4),
            "leverage": lev,
            "reduce_only": bool(reduce_only),
            "base_url": self.client.cfg.base_url,
        }
        if gate is not None:
            # 新闻闸门结论随本单一起落盘：手工单不拦，但事后要能核对「这笔为什么逆势开」
            intent["gate"] = {
                "score": gate.get("score"),
                "confidence": gate.get("confidence"),
                "reason": gate.get("reason"),
                "opposed": bool(gate.get("opposed")),
                "action": gate.get("action") or "",
                "items": gate.get("items") or 0,
                "ts_ms": gate.get("ts_ms"),
            }
        params: dict[str, str | int | float] = {
            "symbol": symbol, "side": side,
            "type": "LIMIT" if limit_price else "MARKET",
            "quantity": quantity,
        }
        if limit_price:
            # GTX = 只做挂单方：价格已被打穿就直接拒单，不会变成追价市价单
            params["price"] = round(float(limit_price), 8)
            params["timeInForce"] = "GTX"
        else:
            # RESULT 才回 avgPrice / executedQty：没有成交价就无法落 fills.jsonl，
            # 只能拿标记价冒充成交价，那等于编数据（红线 5.10）。
            params["newOrderRespType"] = "RESULT"
        # 账户是双向持仓模式时必须指定 positionSide，否则交易所按 BOTH 拒单（-4061）。
        # 单向模式传 positionSide 反而报错，所以先问一次账户模式。
        try:
            dual = bool((self.client.signed_get("/fapi/v1/positionSide/dual") or {}).get("dualSidePosition"))
        except Exception:
            dual = False
        if dual:
            params["positionSide"] = "LONG" if side == "BUY" else "SHORT"
            intent["position_side"] = params["positionSide"]
        if reduce_only:
            params["reduceOnly"] = "true"

        try:
            resp = self.client.signed_post("/fapi/v1/order", params)
        except Exception as exc:
            # 不要把 str(exc) 写进去：HTTPError 的文本里带完整签名 URL
            reason = _exchange_error(exc)
            record = {**intent, "status": "ERROR", "error": reason}
            _append_jsonl(self.log_path, record)
            raise TradeRejected(f"交易所拒单：{reason}") from exc

        record = {**intent, "status": "SENT", "exchange_response": resp}
        _append_jsonl(self.log_path, record)
        fill = record_fill(record, self.log_dir)
        return {**record, "fill": fill}


# ---------------------------------------------------------------- 实盘：成交明细与条件单
# 两条流水分工：
#   fills.jsonl —— 只有交易所真回了 executedQty > 0 才落一行（成交事实，用于对账）；
#   algo.jsonl  —— 条件单登记/状态变更，只追加，同一 algo_id 以最后一行状态为准。
# 两者都走追加式，不重写整文件，避免 Windows 上并发写把流水改坏。


LIVE_FILLS_FILE = "fills.jsonl"
LIVE_ALGO_FILE = "algo.jsonl"
LIVE_TRADES_FILE = "trades.jsonl"
LIVE_FUNDING_FILE = "funding.jsonl"
ALGO_TYPES = {"SL": "STOP_MARKET", "TP": "TAKE_PROFIT_MARKET"}


def live_fills_path(log_dir: Path) -> Path:
    return log_dir / LIVE_FILLS_FILE


def live_algo_path(log_dir: Path) -> Path:
    return log_dir / LIVE_ALGO_FILE


def live_trades_path(log_dir: Path) -> Path:
    """交易所成交留档（去重用）：一行一笔，append-only。"""
    return log_dir / LIVE_TRADES_FILE


def live_funding_path(log_dir: Path) -> Path:
    return log_dir / LIVE_FUNDING_FILE


def record_fill(record: dict[str, Any], log_dir: Path) -> dict[str, Any] | None:
    """把一条 SENT 回执里的成交事实落进 fills.jsonl；交易所没报成交量时返回 None。"""
    resp = record.get("exchange_response") or {}
    if not isinstance(resp, dict):
        return None
    try:
        executed = float(resp.get("executedQty") or 0)
    except (TypeError, ValueError):
        return None
    if executed <= 0:  # 没有成交量就不是成交，不拿下单量顶替
        return None
    try:
        avg = float(resp.get("avgPrice") or 0)
    except (TypeError, ValueError):
        avg = 0.0
    fill = {
        "ts_ms": int(resp.get("updateTime") or record.get("ts_ms") or _now_ms()),
        "symbol": record.get("symbol"),
        "side": record.get("side"),
        "qty": round(executed, 8),
        "price": round(avg, 8) if avg > 0 else None,
        "order_id": resp.get("orderId"),
        "notional_usdt": round(float(resp.get("cumQuote") or 0), 4) or None,
        "reduce_only": bool(record.get("reduce_only")),
        "gate_opposed": (record.get("gate") or {}).get("opposed"),
    }
    _append_jsonl(live_fills_path(log_dir), fill)
    return fill


def recent_user_trades(
    client: BinanceFuturesClient,
    symbol: str,
    since_ms: int,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """交易所侧成交明细（/fapi/v1/userTrades）：条件单触发后的平仓成交也在里面。

    与 fills.jsonl 的区别：这边是交易所的账，包含手工单和条件单触发的成交；
    fills.jsonl 只记看板下的单。两者用 order_id 对齐。
    """
    rows = client.signed_get(
        "/fapi/v1/userTrades",
        {"symbol": symbol, "startTime": int(since_ms), "limit": int(limit)},
    )
    out: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        out.append({
            "id": str(row.get("id")),
            "symbol": str(row.get("symbol") or symbol).upper(),
            "side": str(row.get("side") or "").upper(),
            "price": float(row.get("price") or 0),
            "qty": float(row.get("qty") or 0),
            "realized": float(row.get("realizedPnl") or 0),
            "commission": float(row.get("commission") or 0),
            "order_id": row.get("orderId"),
            "ts_ms": int(row.get("time") or 0),
        })
    return out


def recent_funding(client: BinanceFuturesClient, since_ms: int, limit: int = 100) -> list[dict[str, Any]]:
    """资金费流水（income?incomeType=FUNDING_FEE）：每 8 小时一条，金额可正可负。"""
    rows = client.signed_get(
        "/fapi/v1/income",
        {"incomeType": "FUNDING_FEE", "startTime": int(since_ms), "limit": int(limit)},
    )
    out: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        out.append({
            "id": str(row.get("tranId")),
            "symbol": str(row.get("symbol") or ""),
            "income": float(row.get("income") or 0),
            "asset": row.get("asset") or "USDT",
            "ts_ms": int(row.get("time") or 0),
        })
    return out


def expected_positions(log_dir: Path) -> dict[str, float]:
    """按成交流水累加出的本地净持仓；只统计有成交量的行，缺口留给对账报出来。"""
    net: dict[str, float] = {}
    for fill in _read_jsonl(live_fills_path(log_dir)):
        symbol = str(fill.get("symbol") or "")
        try:
            qty = float(fill.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if not symbol or qty == 0:
            continue
        signed = qty if str(fill.get("side") or "").upper() == "BUY" else -qty
        net[symbol] = net.get(symbol, 0.0) + signed
    return {s: q for s, q in net.items() if abs(q) > 1e-12}


def algo_registry(log_dir: Path) -> dict[str, dict[str, Any]]:
    """本地条件单登记：同一 algo_id 以最后一行为准（触发/撤销都是追加一行状态）。"""
    latest: dict[str, dict[str, Any]] = {}
    for rec in _read_jsonl(live_algo_path(log_dir)):
        algo_id = str(rec.get("algo_id") or "")
        if not algo_id:
            continue
        latest[algo_id] = {**latest.get(algo_id, {}), **rec}
    return latest


def open_algo_orders(client: BinanceFuturesClient, symbol: str | None = None) -> list[dict[str, Any]] | None:
    """交易所侧仍在挂的条件单；查询失败返回 None（由调用方退回本地登记对账）。

    不做异常吞掉后的「当作没有」：None 与 [] 的含义完全不同，前者是不知道，
    后者是确定没有；把不知道当成没有会误补一张重复止损单。
    """
    params = {"symbol": symbol} if symbol else None
    try:
        data = client.signed_get("/fapi/v1/openAlgoOrders", params)
    except Exception:
        return None
    rows = data.get("orders") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            trigger = float(row.get("triggerPrice") or 0)
        except (TypeError, ValueError):
            trigger = 0.0
        out.append({
            "algo_id": str(row.get("algoId") or row.get("clientAlgoId") or ""),
            "symbol": str(row.get("symbol") or "").upper(),
            "side": str(row.get("side") or "").upper(),
            "position_side": row.get("positionSide"),
            "type": str(row.get("orderType") or row.get("type") or "").upper(),
            "trigger": trigger if trigger > 0 else None,
        })
    return out


def _close_side(side: str) -> str:
    return "SELL" if side == "BUY" else "BUY"


def _algo_trigger(kind: str, side: str, entry: float, pct: float) -> float:
    """由建仓价与带符号的 ATR 比例换算触发价，并校验方向没写反。"""
    price = float(entry) * (1 + float(pct))
    if price <= 0:
        raise TradeRejected(f"{kind} 触发价必须为正，算出来是 {price}")
    if side == "BUY":
        if kind == "SL" and price >= float(entry):
            raise TradeRejected(f"多单止损 {price} 必须低于建仓价 {entry}")
        if kind == "TP" and price <= float(entry):
            raise TradeRejected(f"多单止盈 {price} 必须高于建仓价 {entry}")
    else:
        if kind == "SL" and price <= float(entry):
            raise TradeRejected(f"空单止损 {price} 必须高于建仓价 {entry}")
        if kind == "TP" and price >= float(entry):
            raise TradeRejected(f"空单止盈 {price} 必须低于建仓价 {entry}")
    return round(price, 8)


def _exchange_error(exc: Exception) -> str:
    """只留交易所的 code/msg，绝不把带签名的完整 URL 带进日志和群里。

    项目用的是 requests：响应体在 exc.response 里，不是 urllib 的 exc.read()。
    之前只按 urllib 读，导致真实原因全被吞成一句「HTTPError」。
    """
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            data = resp.json()
        except Exception:
            data = None
        if isinstance(data, dict) and data.get("code") is not None:
            return f"{data.get('code')} {data.get('msg') or ''}".strip()
        text = str(getattr(resp, "text", "") or "")
        if text:
            return text[:160]
    body = ""
    reader = getattr(exc, "read", None)  # urllib 形态的异常，留作兼容
    if callable(reader):
        try:
            raw = reader()
            body = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        except Exception:
            body = ""
    if body:
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and obj.get("code") is not None:
            return f"{obj.get('code')} {obj.get('msg') or ''}".strip()
        return body[:160]
    # HTTPError 的 str() 会带完整 URL（含 signature），只能退到异常类型；
    # 其他异常（网络/代理/自定义）文本里没有签名，原样保留便于排查。
    if "HTTPError" in type(exc).__name__ or getattr(exc, "url", None):
        return type(exc).__name__
    return f"{type(exc).__name__}: {exc}"


# tickSize / stepSize 每个进程问一次就够：交易所改精度会重启，不需要热更
_SYMBOL_FILTERS: dict[str, dict[str, dict[str, float]]] = {}


def _exchange_filters(client: BinanceFuturesClient) -> dict[str, dict[str, float]]:
    """一次 exchangeInfo 换整张精度表（按 base_url 缓存；取不到不缓存，下次再试）。"""
    base = str(getattr(client.cfg, "base_url", ""))
    cached = _SYMBOL_FILTERS.get(base)
    if cached is not None:
        return cached
    try:
        data = client.signed_get("/fapi/v1/exchangeInfo")
    except Exception:
        return {}
    table: dict[str, dict[str, float]] = {}
    rows = (data or {}).get("symbols") if isinstance(data, dict) else None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        got = {"tick": 0.0, "step": 0.0, "min_notional": 0.0}
        for flt in row.get("filters") or []:
            kind = str(flt.get("filterType") or "")
            if kind == "PRICE_FILTER":
                got["tick"] = float(flt.get("tickSize") or 0)
            elif kind == "LOT_SIZE":
                got["step"] = float(flt.get("stepSize") or 0)
            elif kind == "MIN_NOTIONAL":
                got["min_notional"] = float(flt.get("notional") or 0)
        table[str(row.get("symbol", "")).upper()] = got
    if table:
        _SYMBOL_FILTERS[base] = table
    return table


def _symbol_filters(client: BinanceFuturesClient, symbol: str) -> dict[str, float]:
    """取该标的的 tickSize / stepSize / minNotional；取不到返回 0，由调用方原样发（让交易所报错）。"""
    return _exchange_filters(client).get(symbol.upper()) or {"tick": 0.0, "step": 0.0, "min_notional": 0.0}


def symbol_min_notional(client: BinanceFuturesClient, symbol: str) -> float:
    """该标的的交易所最小下单名义（USDT）。

    各标的差很大：XAUUSDT/TQQQUSDT 是 5，BTCUSDT 是 50。
    统一按 5 判断会出现「本地放行、交易所 400」的假通过。
    """
    return max(MIN_ORDER_NOTIONAL, float(_symbol_filters(client, symbol).get("min_notional") or 0))


def _round_to_step(value: float, step: float) -> float:
    """按交易所步长取整；用 Decimal 避免 3861.83 变成 3861.8299999 又被拒。"""
    if step <= 0:
        return float(value)
    steps = Decimal(str(value)) / Decimal(str(step))
    return float(steps.quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal(str(step)))


def round_qty(client: BinanceFuturesClient, symbol: str, qty: float) -> float:
    """按 LOT_SIZE 步长取整数量（自动开仓算出来的手数必须落到交易所网格上）。"""
    return _round_to_step(qty, float(_symbol_filters(client, symbol).get("step") or 0))


def round_price(client: BinanceFuturesClient, symbol: str, price: float) -> float:
    """按 PRICE_FILTER.tickSize 取整价格（保本止损重挂时必须落在网格上）。"""
    return _round_to_step(price, float(_symbol_filters(client, symbol).get("tick") or 0))


def cancel_algo_order(client: BinanceFuturesClient, algo_id: int | str) -> dict[str, Any]:
    """撤掉一张条件单（保本止损：先撤旧、再挂新，失败由巡检补回）。"""
    resp = client.signed_delete("/fapi/v1/algoOrder", {"algoId": int(algo_id)})
    return resp if isinstance(resp, dict) else {}


exchange_error = _exchange_error  # 对外别名：看板/巡检要复用同一套「只留 code+msg」的脱敏


def floor_qty(client: BinanceFuturesClient, symbol: str, qty: float) -> float:
    """按步长向下取整。

    自动开仓必须用这个：四舍五入会把 0.00067 手抬成 0.001 手，
    在 BTC 这种步长很粗的标的上等于把 30 USDT 的预算放大成 44.68，直接撞穿额度闸。
    """
    step = float(_symbol_filters(client, symbol).get("step") or 0)
    if step <= 0:
        return float(qty)
    steps = (Decimal(str(qty)) / Decimal(str(step))).to_integral_value(rounding=ROUND_DOWN)
    return float(steps * Decimal(str(step)))


def ceil_qty(client: BinanceFuturesClient, symbol: str, qty: float) -> float:
    """按步长向上取整（用来算「够到交易所最小名义」需要几手）。"""
    step = float(_symbol_filters(client, symbol).get("step") or 0)
    if step <= 0:
        return float(qty)
    steps = (Decimal(str(qty)) / Decimal(str(step))).to_integral_value(rounding=ROUND_UP)
    return float(steps * Decimal(str(step)))


def place_algo_order(
    client: BinanceFuturesClient,
    symbol: str,
    kind: str,
    entry_side: str,
    trigger_price: float,
    *,
    log_dir: Path,
    entry_price: float | None = None,
) -> dict[str, Any]:
    """挂一张只平仓的条件单（/fapi/v1/algoOrder，STOP_MARKET / TAKE_PROFIT_MARKET）。

    为什么不走 /fapi/v1/order：部分标的会被拒 -4120，实盘止损只能用 algo 通道。
    closePosition=true 表示「触发即全平」，不预设数量，减仓后不需要改单。
    """
    kind = kind.upper()
    if kind not in ALGO_TYPES:
        raise TradeRejected(f"条件单类型必须是 SL/TP，收到 {kind!r}")
    if entry_side not in ("BUY", "SELL"):
        raise TradeRejected(f"建仓方向必须是 BUY/SELL，收到 {entry_side!r}")
    close_side = _close_side(entry_side)
    # 条件单价必须落在 tickSize 网格上，否则交易所直接 400（-4014）。
    # 加密货币 tick 常是 0.1/0.01，XAU/TQQQ 这类 token 化标的同样是两位小数，
    # 用 1.5×ATR 算出来的 3861.829575 一定被拒。
    tick = _symbol_filters(client, symbol)["tick"]
    trigger = _round_to_step(trigger_price, tick) if tick else round(float(trigger_price), 8)
    params: dict[str, str | int | float] = {
        "algoType": "CONDITIONAL",
        "symbol": symbol,
        "side": close_side,
        "type": ALGO_TYPES[kind],
        "triggerPrice": trigger,
        "closePosition": "true",
        "workingType": "MARK_PRICE",
    }
    # 双向持仓必须带 positionSide，且是多头(LONG)/空头(SHORT)而不是买卖方向
    try:
        dual = bool((client.signed_get("/fapi/v1/positionSide/dual") or {}).get("dualSidePosition"))
    except Exception:
        dual = False
    if dual:
        params["positionSide"] = "LONG" if entry_side == "BUY" else "SHORT"
    intent = {
        "ts_ms": _now_ms(),
        "mode": "LIVE",
        "kind": kind,
        "symbol": symbol,
        "entry_side": entry_side,
        "entry_price": None if entry_price is None else round(float(entry_price), 8),
        "trigger": trigger,
        "type": ALGO_TYPES[kind],
        "close_side": close_side,
        "params": dict(params),
    }
    try:
        resp = client.signed_post("/fapi/v1/algoOrder", params)
    except Exception as exc:
        reason = _exchange_error(exc)
        _append_jsonl(live_algo_path(log_dir), {**intent, "status": "ERROR", "error": reason})
        raise TradeRejected(f"{kind} 挂单被拒：{reason}") from exc
    algo_id = ""
    if isinstance(resp, dict):
        algo_id = str(resp.get("algoId") or resp.get("clientAlgoId") or "")
    record = {**intent, "algo_id": algo_id, "status": "NEW", "exchange_response": resp}
    _append_jsonl(live_algo_path(log_dir), record)
    return record


def place_protective_stop(
    client: BinanceFuturesClient,
    symbol: str,
    side: str,
    entry: float,
    sl_pct: float,
    *,
    log_dir: Path,
) -> dict[str, Any]:
    """SL = 1.5×ATR（sl_pct 由 signal_targets 给出，带符号：多负空正）。"""
    trigger = _algo_trigger("SL", side, entry, sl_pct)
    return place_algo_order(client, symbol, "SL", side, trigger, log_dir=log_dir, entry_price=entry)


def place_protective_tp(
    client: BinanceFuturesClient,
    symbol: str,
    side: str,
    entry: float,
    tp_pct: float,
    *,
    log_dir: Path,
) -> dict[str, Any]:
    """TP = 5×ATR（tp_pct 带符号：多正空负）。"""
    trigger = _algo_trigger("TP", side, entry, tp_pct)
    return place_algo_order(client, symbol, "TP", side, trigger, log_dir=log_dir, entry_price=entry)
