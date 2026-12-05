"""test_exit_rules.py — 持仓复核轨的档位、回吐兜底与节流（纯判定，不碰账本、不触网）。"""

from __future__ import annotations

from src.web.exit_rules import (
    ACTION_CLOSE,
    ACTION_HOLD,
    ACTION_TRAIL,
    ACTION_TRIM,
    ExitReviewer,
)

EVAL_MS = 60_000


def _reviewer(**kwargs) -> ExitReviewer:
    base = {"eval_s": 60, "action_cooldown_s": 0, "ladder_r": [1.0, 2.0, 3.0]}
    base.update(kwargs)
    return ExitReviewer(**base)


def test_long_ladder_trail_trim_close() -> None:
    rv = _reviewer()
    entry, sl = 100.0, 90.0  # R = 10

    trail = rv.evaluate("BTCUSDT", 1.0, entry, sl, 110.0, 0)
    assert trail.action == ACTION_TRAIL
    assert trail.sl_price == entry

    hold = rv.evaluate("BTCUSDT", 1.0, entry, sl, 110.0, EVAL_MS)
    assert hold.action == ACTION_HOLD

    # 保本移损后账本里的 sl_price 已等于 entry：R 仍按建仓时的 90 算，后续档位照常触发
    trim = rv.evaluate("BTCUSDT", 1.0, entry, entry, 120.0, 2 * EVAL_MS)
    assert trim.action == ACTION_TRIM
    assert trim.fraction == 0.5

    close = rv.evaluate("BTCUSDT", 1.0, entry, entry, 130.0, 3 * EVAL_MS)
    assert close.action == ACTION_CLOSE
    assert close.fraction == 1.0


def test_short_ladder_is_symmetric() -> None:
    rv = _reviewer()
    entry, sl = 100.0, 110.0  # R = 10

    trail = rv.evaluate("ETHUSDT", -1.0, entry, sl, 90.0, 0)
    assert trail.action == ACTION_TRAIL
    assert trail.sl_price == entry

    trim = rv.evaluate("ETHUSDT", -1.0, entry, sl, 80.0, EVAL_MS)
    assert trim.action == ACTION_TRIM


def test_giveback_triggers_next_stage_before_ladder() -> None:
    rv = _reviewer(giveback_r=0.5)
    entry, sl = 100.0, 90.0

    assert rv.evaluate("SOLUSDT", 1.0, entry, sl, 118.0, 0).action == ACTION_TRAIL
    # 峰值 1.8R，回吐 0.6R 到 1.2R：未到 +2R 档位，但兜底先触发减半
    trim = rv.evaluate("SOLUSDT", 1.0, entry, sl, 112.0, EVAL_MS)
    assert trim.action == ACTION_TRIM
    assert "回吐" in trim.reason


def test_giveback_needs_a_peak_above_one_r() -> None:
    rv = _reviewer(giveback_r=0.5)
    entry, sl = 100.0, 90.0

    assert rv.evaluate("XRPUSDT", 1.0, entry, sl, 106.0, 0).action == ACTION_HOLD
    # 峰值只有 0.6R，回吐 0.5R 不算兜底，不动作
    assert rv.evaluate("XRPUSDT", 1.0, entry, sl, 101.0, EVAL_MS).action == ACTION_HOLD


def test_action_cooldown_blocks_second_action() -> None:
    rv = _reviewer(action_cooldown_s=300)
    entry, sl = 100.0, 90.0

    assert rv.evaluate("ADAUSDT", 1.0, entry, sl, 110.0, 0).action == ACTION_TRAIL
    blocked = rv.evaluate("ADAUSDT", 1.0, entry, sl, 120.0, EVAL_MS)
    assert blocked.action == ACTION_HOLD
    assert "暂不执行" in blocked.reason
    assert rv.evaluate("ADAUSDT", 1.0, entry, sl, 120.0, 301_000).action == ACTION_TRIM


def test_evaluation_throttled_to_eval_interval() -> None:
    rv = _reviewer()
    entry, sl = 100.0, 90.0

    assert rv.evaluate("DOGEUSDT", 1.0, entry, sl, 105.0, 0).action == ACTION_HOLD
    # 10 秒后再调：尚未到 60 秒复核间隔，即使已到 +2R 也不判
    assert rv.evaluate("DOGEUSDT", 1.0, entry, sl, 120.0, 10_000).action == ACTION_HOLD
    # 一拍只走一档：这一拍先移损，下一拍才减半
    assert rv.evaluate("DOGEUSDT", 1.0, entry, sl, 120.0, EVAL_MS).action == ACTION_TRAIL
    assert rv.evaluate("DOGEUSDT", 1.0, entry, sl, 120.0, 2 * EVAL_MS).action == ACTION_TRIM


def test_missing_stop_skips_review() -> None:
    rv = _reviewer()
    verdict = rv.evaluate("LTCUSDT", 1.0, 100.0, None, 120.0, 0)
    assert verdict.action == ACTION_HOLD
    assert "无法定义 R" in verdict.reason


def test_time_stop_closes_position_that_never_reached_one_r() -> None:
    rv = _reviewer(time_stop_days=3)
    entry, sl = 100.0, 90.0
    verdict = rv.evaluate(
        "BTCUSDT", 1.0, entry, sl, 103.0, int(3.1 * 86_400_000), opened_ms=0,
    )
    assert verdict.action == ACTION_CLOSE
    assert "时间止损" in verdict.reason


def test_time_stop_skips_position_that_has_been_above_one_r() -> None:
    rv = _reviewer(time_stop_days=3)
    entry, sl = 100.0, 90.0
    # 先走到 +1.5R，说明趋势来过，不再算"磨洋工"
    assert rv.evaluate("ETHUSDT", 1.0, entry, sl, 115.0, 0, opened_ms=0).action == ACTION_TRAIL
    verdict = rv.evaluate("ETHUSDT", 1.0, entry, sl, 102.0, int(3.5 * 86_400_000), opened_ms=0)
    assert "时间止损" not in verdict.reason


def test_time_stop_disabled_by_zero() -> None:
    rv = _reviewer(time_stop_days=0)
    verdict = rv.evaluate("SOLUSDT", 1.0, 100.0, 90.0, 101.0, int(10 * 86_400_000), opened_ms=0)
    assert verdict.action == ACTION_HOLD


def test_release_resets_ladder() -> None:
    rv = _reviewer()
    entry, sl = 100.0, 90.0

    assert rv.evaluate("LINKUSDT", 1.0, entry, sl, 110.0, 0).action == ACTION_TRAIL
    rv.release("LINKUSDT")
    # 重新建仓后从第一档重新算
    assert rv.evaluate("LINKUSDT", 1.0, entry, sl, 110.0, EVAL_MS).action == ACTION_TRAIL
