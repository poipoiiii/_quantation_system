"""test_guard.py — 止损闸两种模式（immediate 一触即平 / confirm 确认制）。"""

from __future__ import annotations

from src.web.guard import ACTION_CLOSE, ACTION_WATCH, KIND_SL, KIND_TP, ProtectiveGuard


def test_immediate_closes_long_on_first_breach() -> None:
    guard = ProtectiveGuard(immediate=True)
    verdict = guard.evaluate("BTCUSDT", 1.0, 120.0, 90.0, 89.9, 0)
    assert verdict.action == ACTION_CLOSE
    assert verdict.kind == KIND_SL
    assert verdict.fraction == 1.0
    assert "立即市价清仓" in verdict.reason


def test_immediate_closes_short_on_first_breach() -> None:
    guard = ProtectiveGuard(immediate=True)
    verdict = guard.evaluate("ETHUSDT", -1.0, 80.0, 110.0, 110.1, 0)
    assert verdict.action == ACTION_CLOSE
    assert verdict.kind == KIND_SL


def test_immediate_does_nothing_inside_the_band() -> None:
    guard = ProtectiveGuard(immediate=True)
    assert guard.evaluate("BTCUSDT", 1.0, 120.0, 90.0, 100.0, 0).action != ACTION_CLOSE


def test_take_profit_closes_in_both_modes() -> None:
    for immediate in (True, False):
        guard = ProtectiveGuard(immediate=immediate)
        verdict = guard.evaluate("BTCUSDT", 1.0, 120.0, 90.0, 120.5, 0)
        assert verdict.action == ACTION_CLOSE
        assert verdict.kind == KIND_TP


def test_confirm_mode_watches_before_acting() -> None:
    guard = ProtectiveGuard(immediate=False, confirm_ticks=3)
    first = guard.evaluate("BTCUSDT", 1.0, 120.0, 90.0, 89.0, 0)
    assert first.action == ACTION_WATCH
    assert guard.active() == {"BTCUSDT"}
