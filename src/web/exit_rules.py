"""src/web/exit_rules.py — 持仓复核轨：每 60 秒重判「继续持有 / 移动止损 / 部分止盈 / 清仓」。

与 guard.py 的分工（两者都只判定、不碰账本）：

- guard.py 管「保护价被打穿」：止损三拍确认、插针豁免、止盈即刻兑现，10 秒/拍；
- 本模块管「浮盈怎么落地」：保本移损、按 R 阶梯止盈、峰值回吐兜底。

**不改截面排名**。排名按每小时已收盘的 1h bar 更新（红线 5.2：未完结 K 线不得参与
排序），这里只回答「手上这一笔现在该不该减、该不该移损」。

R = |建仓价 - 建仓时的止损价|，这笔仓位愿意承担的一个风险单位：

- 阶梯：+1R 把止损上移到保本位；+2R 平掉 trim_fraction；+3R 清余仓；
- 回吐兜底：峰值浮盈到过 +1R 之后，从峰值回吐 giveback_r 个 R 就提前执行下一档；
- 时间止损：建仓 time_stop_days 天仍没走到 +1R、也没被止损，直接平仓释放资金。

状态（峰值、档位、冷却）只存在内存里，与 GUARD 同口径：重启后按当前价重新起步，
不会拿过期状态做判断。判定只依赖调用方传入的标记价与仓位字段，不读账本、不发请求，
因此可以单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field

ACTION_HOLD = "HOLD"    # 继续持有
ACTION_TRAIL = "TRAIL"  # 止损上移到保本位（不动仓位）
ACTION_TRIM = "TRIM"    # 部分止盈
ACTION_CLOSE = "CLOSE"  # 止盈清仓

_STAGE_ACTIONS = (ACTION_TRAIL, ACTION_TRIM, ACTION_CLOSE)


@dataclass(frozen=True)
class Verdict:
    """一次复核的结果；reason 直接进日志与飞书，必须能读懂。"""

    action: str = ACTION_HOLD
    reason: str = ""
    stage: int = 0
    fraction: float = 0.0
    sl_price: float | None = None
    r: float = 0.0
    peak_r: float = 0.0

    def as_dict(self, symbol: str, mark: float) -> dict[str, object]:
        return {
            "symbol": symbol,
            "action": self.action,
            "reason": self.reason,
            "stage": self.stage,
            "fraction": self.fraction,
            "sl_price": None if self.sl_price is None else round(self.sl_price, 8),
            "mark_price": mark,
            "r": round(self.r, 4),
            "peak_r": round(self.peak_r, 4),
        }


@dataclass
class _Track:
    """单标的的复核状态：初始风险距离、峰值浮盈、已执行到第几档、冷却时间戳。"""

    sl0: float
    peak_r: float = 0.0
    stage: int = 0
    last_eval_ms: int = 0
    last_action_ms: int = -1


@dataclass
class ExitReviewer:
    """按 R 阶梯 + 峰值回吐判定每笔持仓该不该落袋。"""

    enabled: bool = True
    eval_s: float = 60.0            # 单标的复核间隔（秒）
    action_cooldown_s: float = 300.0  # 同标的两次动作的最小间隔（秒）
    ladder_r: list[float] = field(default_factory=lambda: [1.0, 2.0, 3.0])
    trim_fraction: float = 0.5      # +2R 时平掉当前仓位的比例
    giveback_r: float = 0.5         # 峰值浮盈回吐多少个 R 就提前执行下一档
    time_stop_days: float = 3.0     # 建仓 N 天仍未走到 +1R 也没止损 → 时间止损；0 = 关闭

    _tracks: dict[str, _Track] = field(default_factory=dict)

    # ---- 状态维护 ---------------------------------------------------------

    def release(self, symbol: str) -> None:
        """仓位已离场：清掉该标的的状态，下次建仓从第一拍重新算。"""
        self._tracks.pop(symbol, None)

    def prune(self, held: set[str]) -> None:
        for symbol in list(self._tracks):
            if symbol not in held:
                self._tracks.pop(symbol, None)

    # ---- 判定 -------------------------------------------------------------

    def evaluate(
        self,
        symbol: str,
        qty: float,
        entry: float,
        sl: float | None,
        mark: float,
        now_ms: int,
        opened_ms: int | None = None,
    ) -> Verdict:
        """复核一次。调用方可以每 10 秒调一次，节流与冷却由本方法自己守。"""
        if not self.enabled or qty == 0:
            return Verdict()
        track = self._tracks.get(symbol)
        if track is not None and now_ms - track.last_eval_ms < self.eval_s * 1000:
            return Verdict()
        if entry <= 0:
            return Verdict(reason="缺建仓价，无法定义 R，跳过复核")

        # R 一律按**建仓时**的止损算：保本移损会把 sl_price 改成 entry，
        # 若拿现值算 R 会变成 0，后续档位永远触发不了。
        if track is None:
            if sl is None:
                return Verdict(reason="缺止损价，无法定义 R，跳过复核")
            risk = (entry - float(sl)) if qty > 0 else (float(sl) - entry)
            if risk <= 0:
                return Verdict(reason="止损价不在成本价的亏损侧，无法定义 R，跳过复核")
            track = _Track(sl0=float(sl))
            self._tracks[symbol] = track
        else:
            risk = (entry - track.sl0) if qty > 0 else (track.sl0 - entry)
            if risk <= 0:
                return Verdict(reason="初始止损不在成本价的亏损侧，无法定义 R，跳过复核")
        track.last_eval_ms = now_ms

        r = ((mark - entry) if qty > 0 else (entry - mark)) / risk
        track.peak_r = max(track.peak_r, r)

        # 时间止损先判：低波动策略赚的是「趋势启动」的钱，几天不动说明信号失效，
        # 继续占着保证金没有意义。一次性动作，不受 action_cooldown 限制。
        if self.time_stop_days > 0 and opened_ms is not None and track.peak_r < self.ladder_r[0]:
            held_ms = now_ms - int(opened_ms)
            if held_ms >= self.time_stop_days * 86_400_000:
                track.stage = len(self.ladder_r)
                track.last_action_ms = now_ms
                return Verdict(
                    action=ACTION_CLOSE, stage=track.stage - 1, fraction=1.0,
                    r=r, peak_r=track.peak_r,
                    reason=(
                        f"建仓已 {held_ms / 86_400_000:.1f} 天仍未走到 +1R"
                        f"（峰值 {track.peak_r:+.2f}R），时间止损离场、释放资金"
                    ),
                )

        if track.stage >= len(self.ladder_r):
            return Verdict(stage=track.stage, r=r, peak_r=track.peak_r)

        need = self.ladder_r[track.stage]
        if r >= need:
            why = f"浮盈 {r:+.2f}R 达到 +{need:g}R 档位"
        elif track.peak_r >= self.ladder_r[0] and track.peak_r - r >= self.giveback_r:
            why = (
                f"浮盈从峰值 {track.peak_r:+.2f}R 回吐 {track.peak_r - r:.2f}R"
                f"（现 {r:+.2f}R），触发兜底"
            )
        else:
            return Verdict(stage=track.stage, r=r, peak_r=track.peak_r)

        if track.last_action_ms >= 0 and now_ms - track.last_action_ms < self.action_cooldown_s * 1000:
            return Verdict(
                stage=track.stage, r=r, peak_r=track.peak_r,
                reason=f"{why}，但距上次动作未满 {self.action_cooldown_s:.0f} 秒，暂不执行",
            )

        action = _STAGE_ACTIONS[min(track.stage, len(_STAGE_ACTIONS) - 1)]
        stage_now = track.stage
        track.stage += 1
        track.last_action_ms = now_ms
        if action == ACTION_TRAIL:
            return Verdict(
                action=action, stage=stage_now, sl_price=entry,
                r=r, peak_r=track.peak_r,
                reason=f"{why}，止损上移到保本 {entry:g}",
            )
        if action == ACTION_TRIM:
            return Verdict(
                action=action, stage=stage_now, fraction=self.trim_fraction,
                r=r, peak_r=track.peak_r,
                reason=f"{why}，平掉 {self.trim_fraction:.0%} 落袋，余仓继续跟",
            )
        return Verdict(
            action=ACTION_CLOSE, stage=stage_now, fraction=1.0,
            r=r, peak_r=track.peak_r,
            reason=f"{why}，清掉余仓",
        )
