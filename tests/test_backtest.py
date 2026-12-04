"""test_backtest.py — 回测的成本与对齐测试（不触网）。

对应红线 agents.md §5.9（必须计成本）与 §5.1（禁止当根吃当根收益）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.backtest import (
    CostModel,
    bars_per_year_from_index,
    positions_from_signal,
    simulate,
)

COSTS = CostModel(taker_fee_bps=5.0, slippage_bps=2.0, funding_bps_per_8h=1.0)


def hourly_index(n: int) -> pd.DatetimeIndex:
    return pd.date_range("2024-01-01 00:00", periods=n, freq="h", tz="UTC")


def flat_prices(n: int = 24) -> pd.Series:
    return pd.Series(100.0, index=hourly_index(n))


class TestPositionMapping:
    def test_sign_mapping(self) -> None:
        pred = pd.Series([0.5, -0.2, 0.0, np.nan])
        pos = positions_from_signal(pred)
        assert list(pos) == [1.0, -1.0, 0.0, 0.0]

    def test_cap_applied(self) -> None:
        pos = positions_from_signal(pd.Series([1.0, -1.0]), max_position=0.5)
        assert list(pos) == [0.5, -0.5]

    def test_invalid_max_position_rejected(self) -> None:
        with pytest.raises(ValueError):
            positions_from_signal(pd.Series([1.0]), max_position=0.0)


class TestNoSameBarLookahead:
    def test_signal_cannot_capture_same_bar_jump(self) -> None:
        """第 1 根暴涨 100%；第 0、1 根信号都为多，第 0 根收益必须为 0。"""
        idx = hourly_index(4)
        prices = pd.Series([100.0, 200.0, 200.0, 200.0], index=idx)
        pred = pd.Series([1.0, 1.0, 1.0, 1.0], index=idx)
        _, detail = simulate(prices, pred, COSTS)

        assert detail["gross_ret"].iloc[0] == 0.0          # 第 0 根无持仓，拿不到收益
        assert detail["held"].iloc[0] == 0.0
        assert detail["held"].iloc[1] == 1.0               # 第 1 根持仓来自第 0 根信号
        assert detail["gross_ret"].iloc[1] == pytest.approx(1.0)

    def test_held_is_previous_bar_position(self) -> None:
        idx = hourly_index(3)
        prices = pd.Series([100.0, 100.0, 100.0], index=idx)
        pred = pd.Series([-1.0, 1.0, 1.0], index=idx)
        _, detail = simulate(prices, pred, COSTS)
        assert list(detail["pos"]) == [-1.0, 1.0, 1.0]
        assert list(detail["held"]) == [0.0, -1.0, 1.0]


class TestCostAccounting:
    def test_constant_position_trades_once(self) -> None:
        pred = pd.Series(1.0, index=hourly_index(24))
        result, detail = simulate(flat_prices(24), pred, COSTS)
        assert result.n_trades == 1
        assert detail["cost"].iloc[0] == pytest.approx(1.0 * COSTS.per_side_bps / 1e4)
        assert detail["cost"].iloc[1:].sum() == pytest.approx(0.0)

    def test_flip_charges_full_turnover(self) -> None:
        """从 +1 翻到 -1 换手为 2，成本翻倍。"""
        pred = pd.Series([1.0, -1.0, 1.0, -1.0], index=hourly_index(4))
        _, detail = simulate(flat_prices(4), pred, COSTS)
        expected = 2.0 * COSTS.per_side_bps / 1e4
        assert detail["cost"].iloc[1] == pytest.approx(expected)
        assert detail["cost"].iloc[2] == pytest.approx(expected)

    def test_total_cost_matches_turnover(self) -> None:
        pred = pd.Series([1.0, -1.0, 1.0], index=hourly_index(3))
        result, detail = simulate(flat_prices(3), pred, COSTS)
        assert detail["cost"].sum() == pytest.approx(
            result.turnover * COSTS.per_side_bps / 1e4
        )
        assert result.cost_drag == pytest.approx(detail["cost"].sum())

    def test_negative_cost_rejected(self) -> None:
        with pytest.raises(ValueError):
            CostModel(taker_fee_bps=-1.0)


class TestFundingAccounting:
    def test_charged_at_eight_hour_boundaries_only(self) -> None:
        """24 根小时线覆盖 00:00/08:00/16:00 三个边界；首根无持仓，实际计 2 次。"""
        pred = pd.Series(1.0, index=hourly_index(24))
        result, detail = simulate(flat_prices(24), pred, COSTS)

        charged_hours = list(detail.index[detail["funding"] > 0].hour)
        assert charged_hours == [8, 16]
        assert result.funding_drag == pytest.approx(
            2 * 1.0 * COSTS.funding_bps_per_8h / 1e4
        )

    def test_no_funding_when_flat(self) -> None:
        pred = pd.Series(0.0, index=hourly_index(24))
        result, _ = simulate(flat_prices(24), pred, COSTS)
        assert result.funding_drag == pytest.approx(0.0)
        assert result.turnover == pytest.approx(0.0)


class TestMetrics:
    def test_equity_compounds_net_returns(self) -> None:
        idx = hourly_index(5)
        prices = pd.Series([100.0, 101.0, 102.0, 101.0, 103.0], index=idx)
        pred = pd.Series([1.0] * 5, index=idx)
        result, detail = simulate(prices, pred, COSTS)
        expected_final = float((1.0 + detail["net_ret"]).prod())
        assert detail["equity"].iloc[-1] == pytest.approx(expected_final)
        assert result.total_return == pytest.approx(expected_final - 1.0)

    def test_drawdown_non_positive(self) -> None:
        idx = hourly_index(6)
        prices = pd.Series([100.0, 110.0, 90.0, 95.0, 85.0, 100.0], index=idx)
        pred = pd.Series([1.0] * 6, index=idx)
        result, _ = simulate(prices, pred, COSTS)
        assert result.max_drawdown <= 0.0

    def test_bars_per_year_hourly(self) -> None:
        assert bars_per_year_from_index(hourly_index(10)) == pytest.approx(365 * 24, rel=1e-6)

    def test_insufficient_overlap_raises(self) -> None:
        prices = flat_prices(2)
        pred = pd.Series(1.0, index=hourly_index(2))
        with pytest.raises(ValueError):
            simulate(prices, pred, COSTS)
