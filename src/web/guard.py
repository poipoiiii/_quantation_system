"""src/web/guard.py — 保护价风控闸（只做判定，不碰账本）。

两种止损模式，由 `immediate` 开关选择：

1. **immediate（默认）**：标记价触及止损即整笔市价清仓。暴跌中拖一拍都可能多亏，
   所以不确认、不减半、不补仓；用标记价而不是最新成交价，避免插针误触。
2. **confirm**：三级递进，对付天地针——确认制（连续 N 拍越线 + 已收盘 1m K 线
   收盘价仍在越线侧）→ 首触减半 → 插针豁免（未确认的越线只观察不动作）。

止盈两种模式都即时兑现：插针打到止盈立刻落袋是好事，延迟反而把利润还回去。

判定只依赖调用方传入的标记价与已收盘 K 线收盘价，不读账本、不发请求，
因此可以单测。红线 5.2：未完结 K 线由调用方剔除，本模块只认传进来的收盘价。
"""

from __future__ import annotations

from dataclasses import dataclass, field

ACTION_NONE = "NONE"      # 价格在保护区间内
ACTION_WATCH = "WATCH"    # 已越线但未通过确认（疑似插针），继续观察
ACTION_REDUCE = "REDUCE"  # 确认越线，按比例减仓
ACTION_CLOSE = "CLOSE"    # 确认击穿且减仓次数用尽，清掉余仓

KIND_TP = "TP"
KIND_SL = "SL"


@dataclass(frozen=True)
class Verdict:
    """一次判定的结果；reason 直接用于日志与飞书消息，必须是能读懂的整句。"""

    action: str = ACTION_NONE
    kind: str = ""
    level: float | None = None
    fraction: float = 0.0
    ticks: int = 0
    reason: str = ""

    def as_dict(self, symbol: str, mark: float) -> dict[str, object]:
        return {
            "symbol": symbol,
            "action": self.action,
            "kind": self.kind,
            "level": self.level,
            "fraction": self.fraction,
            "ticks": self.ticks,
            "mark_price": mark,
            "reason": self.reason,
        }


@dataclass
class _Streak:
    """单标的当前这一轮越线的连续拍数。"""

    kind: str
    ticks: int = 0
    first_ms: int = 0


@dataclass
class ProtectiveGuard:
    """止损判定：immediate 模式一触即平；confirm 模式按越线拍数决定观察/减仓/清仓。"""

    immediate: bool = True          # True：触达止损即市价清仓，不等 K 线确认、不减半
    confirm_ticks: int = 3          # 连续越线多少拍才开始要 K 线确认
    first_reduce: float = 0.5       # 确认后首次平掉的比例
    max_reduce_times: int = 2       # 累计减仓次数；用尽后确认越线即清余仓
    step_cooldown_s: float = 60.0   # 两次动作之间的最小间隔，避免同一分钟内连环减

    _streak: dict[str, _Streak] = field(default_factory=dict)
    _reduces: dict[str, int] = field(default_factory=dict)
    _acted_ms: dict[str, int] = field(default_factory=dict)

    # ---- 状态查询 ---------------------------------------------------------

    def active(self) -> set[str]:
        """正在越线、尚未确认的标的；这些标的禁止在再对齐时回补。"""
        return set(self._streak)

    def reduce_count(self, symbol: str) -> int:
        return self._reduces.get(symbol, 0)

    def release(self, symbol: str) -> None:
        """仓位已离场：清掉该标的的全部状态，下次建仓从第一拍重新算。"""
        self._streak.pop(symbol, None)
        self._reduces.pop(symbol, None)
        self._acted_ms.pop(symbol, None)

    def prune(self, held: set[str]) -> None:
        """账本里已经没有的标的，状态一并清掉，避免长跑后字典无限增长。"""
        for symbol in list(self._streak):
            if symbol not in held:
                self._streak.pop(symbol, None)
        for symbol in list(self._reduces):
            if symbol not in held:
                self._reduces.pop(symbol, None)
        for symbol in list(self._acted_ms):
            if symbol not in held:
                self._acted_ms.pop(symbol, None)

    # ---- 判定 -------------------------------------------------------------

    @staticmethod
    def _breach(qty: float, tp: float | None, sl: float | None, mark: float) -> tuple[str, float] | None:
        if qty > 0:
            if sl is not None and mark <= float(sl):
                return KIND_SL, float(sl)
            if tp is not None and mark >= float(tp):
                return KIND_TP, float(tp)
        elif qty < 0:
            if sl is not None and mark >= float(sl):
                return KIND_SL, float(sl)
            if tp is not None and mark <= float(tp):
                return KIND_TP, float(tp)
        return None

    @staticmethod
    def _beyond(qty: float, kind: str, price: float, level: float) -> bool:
        """price 是否仍在 kind 这一侧的越线区间里。"""
        if kind == KIND_SL:
            return price <= level if qty > 0 else price >= level
        return price >= level if qty > 0 else price <= level

    def evaluate(
        self,
        symbol: str,
        qty: float,
        tp: float | None,
        sl: float | None,
        mark: float,
        now_ms: int,
        bar_close_getter=None,
    ) -> Verdict:
        """判定一次。`bar_close_getter` 是「取最近已收盘 K 线收盘价」的惰性回调，
        只在真正需要确认时才调用，避免每拍都给每个标的发 klines 请求（红线 5.4）。"""
        hit = self._breach(qty, tp, sl, mark)
        if hit is None:
            self._streak.pop(symbol, None)
            return Verdict()
        kind, level = hit

        if kind == KIND_TP:
            self._streak.pop(symbol, None)
            return Verdict(
                ACTION_CLOSE, KIND_TP, level, 1.0, 0,
                f"标记价 {mark:g} 触及止盈 {level:g}，立即兑现",
            )

        if self.immediate:
            # 冷血执行：标记价越线即整笔市价离场。不确认、不减半、不补仓，
            # 避免暴跌中拖到下一拍才走、滑点扩大。
            self._streak.pop(symbol, None)
            return Verdict(
                ACTION_CLOSE, KIND_SL, level, 1.0, 1,
                f"标记价 {mark:g} 触及止损 {level:g}，立即市价清仓",
            )

        streak = self._streak.get(symbol)
        if streak is None or streak.kind != KIND_SL:
            self._streak[symbol] = _Streak(KIND_SL, 1, now_ms)
            return Verdict(
                ACTION_WATCH, KIND_SL, level, 0.0, 1,
                f"标记价 {mark:g} 跌破止损 {level:g}（第 1 拍），等 K 线确认，暂不动作",
            )

        acted = self._acted_ms.get(symbol)
        if acted and now_ms - acted < self.step_cooldown_s * 1000:
            return Verdict(
                ACTION_WATCH, KIND_SL, level, 0.0, streak.ticks,
                f"止损 {level:g} 仍在越线侧，上次动作未到冷却期，继续持有",
            )

        streak.ticks += 1
        bar_close = None
        if streak.ticks >= self.confirm_ticks and bar_close_getter is not None:
            try:
                bar_close = bar_close_getter()
            except Exception:  # 取数失败按「无 K 线确认」处理，走下面的拍数兜底
                bar_close = None

        confirmed = bar_close is not None and self._beyond(qty, KIND_SL, float(bar_close), level)
        # K 线取数连续失败时不能永远不动作，按拍数兜底（约 confirm_ticks 倍时长）。
        fallback = bar_close is None and streak.ticks >= self.confirm_ticks * 3
        if not confirmed and not fallback:
            tail = "1m 收盘未确认，疑似插针" if bar_close is not None else "K 线取数失败，继续等"
            return Verdict(
                ACTION_WATCH, KIND_SL, level, 0.0, streak.ticks,
                f"止损 {level:g} 越线 {streak.ticks} 拍，{tail}",
            )

        done = self._reduces.get(symbol, 0)
        evidence = (
            f"已收盘 {bar_close:g} 确认击穿" if confirmed else f"连续 {streak.ticks} 拍越线（K 线不可用兜底）"
        )
        self._acted_ms[symbol] = now_ms
        if done < self.max_reduce_times:
            self._reduces[symbol] = done + 1
            return Verdict(
                ACTION_REDUCE, KIND_SL, level, self.first_reduce, streak.ticks,
                f"止损 {level:g} 被{evidence}，第 {done + 1} 次减仓 {self.first_reduce:.0%}，余仓保留原止损",
            )
        self._streak.pop(symbol, None)
        return Verdict(
            ACTION_CLOSE, KIND_SL, level, 1.0, streak.ticks,
            f"止损 {level:g} 被{evidence}且已减仓 {done} 次，清掉余仓",
        )
