"""test_research_cross_section.py — 截面 IC 口径测试（agents.md §5.8 红线 8）。

核心断言：
1. 完全单调的横截面关系必须得到 IC ≈ ±1，符号不得被自动取反；
2. 有效标的数 < min_symbols 的截面必须被剔除并计数，不得降级为少标的截面；
3. 面板对齐只按时间外连接，缺失保持 NaN，不插值；
4. 逐截面 IC 降频到日频后，门槛判定与 IC 正负占比门槛生效。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.research import (
    aggregate_ic,
    build_panel,
    build_tradable_panel,
    cross_sectional_ic,
    evaluate_cross_section,
    run_cross_section,
)

THRESHOLDS = {"ic_min": 0.03, "ir_min": 0.5, "ic_positive_ratio_min": 0.55}
SYMBOLS = ("A", "B", "C", "D", "E", "F")


def make_panel(
    n: int = 48,
    symbols: tuple[str, ...] = SYMBOLS,
    sign: float = 1.0,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """合成 time × symbol 面板：label 与 feature 在每截面内严格同序（或反序）。"""
    idx = pd.date_range("2022-01-01", periods=n, freq="h", tz="UTC")
    base = np.tile(np.arange(len(symbols), dtype=float), (n, 1))
    feat = pd.DataFrame(base, index=idx, columns=list(symbols))
    label = pd.DataFrame(sign * base, index=idx, columns=list(symbols))
    return feat, label


class TestCrossSectionalIC:
    def test_monotone_section_gives_unit_ic(self) -> None:
        feat, label = make_panel()
        ic, dropped = cross_sectional_ic(feat, label, min_symbols=5)
        assert dropped == 0
        assert len(ic) == 48
        np.testing.assert_allclose(ic.to_numpy(), 1.0, atol=1e-12)

    def test_negative_relationship_keeps_sign(self) -> None:
        feat, label = make_panel(sign=-1.0)
        ic, _ = cross_sectional_ic(feat, label, min_symbols=5)
        np.testing.assert_allclose(ic.to_numpy(), -1.0, atol=1e-12)

    def test_insufficient_symbols_dropped_and_counted(self) -> None:
        feat, label = make_panel(n=10)
        label.iloc[:4, 0] = np.nan  # 前 4 个截面只剩 4 个有效标的（< 5）
        label.iloc[:4, 1] = np.nan
        ic, dropped = cross_sectional_ic(feat, label, min_symbols=5)
        assert dropped == 4
        assert len(ic) == 6
        assert ic.notna().all()

    def test_rejects_universe_below_minimum(self) -> None:
        feat, label = make_panel(symbols=("A", "B", "C"))
        with pytest.raises(ValueError):
            cross_sectional_ic(feat, label, min_symbols=5)

    def test_zero_volume_symbols_drop_section(self) -> None:
        """已退市的零成交量标的必须被剔除；24 根回看窗口内全无成交才算退市。

        E、F 从第 24 根起零成交，但窗口仍有更早的成交，要到第 47 根窗口才全为 0，
        因此第 47~71 根只剩 4 个有效标的，整段剔除。
        """
        feat, label = make_panel(n=72)
        volume = pd.DataFrame(1.0, index=feat.index, columns=feat.columns)
        volume.loc[volume.index[24]:, ["E", "F"]] = 0.0
        tradable = build_tradable_panel(volume)

        assert tradable.loc[volume.index[46], "E"]
        assert not tradable.loc[volume.index[47], "E"]

        ic, dropped = cross_sectional_ic(feat, label, min_symbols=5, tradable=tradable)
        assert dropped == 25
        assert len(ic) == 47

    def test_tradable_panel_ignores_untraded_rows(self) -> None:
        volume = pd.DataFrame(
            {"A": [0.0, 3.0, 0.0], "B": [0.0, 0.0, 0.0]},
            index=pd.date_range("2022-01-01", periods=3, freq="h", tz="UTC"),
        )
        tradable = build_tradable_panel(volume, window=24)
        assert not tradable["A"].iloc[0]   # 尚未成交
        assert tradable["A"].iloc[1]       # 24 根窗口内有成交
        assert not tradable["B"].any()     # 全程零成交 = 僵尸标的

    def test_tradable_panel_has_no_lookahead(self) -> None:
        """截掉 T 之后的成交量，T 及之前的有效标志必须逐位不变（前视偏差检查）。"""
        rng = np.random.default_rng(7)
        idx = pd.date_range("2022-01-01", periods=120, freq="h", tz="UTC")
        volume = pd.DataFrame(rng.uniform(0.0, 10.0, size=(120, 3)), index=idx, columns=list("ABC"))
        cut = 80

        full = build_tradable_panel(volume)
        truncated = build_tradable_panel(volume.iloc[:cut])
        pd.testing.assert_frame_equal(full.iloc[:cut], truncated)

        # 反向检查：把未来改成零成交，也不得影响过去的有效标志
        perturbed = volume.copy()
        perturbed.iloc[cut:] = 0.0
        pd.testing.assert_frame_equal(build_tradable_panel(perturbed).iloc[:cut], truncated)


class TestPanelAndAggregation:
    def test_build_panel_keeps_nan_without_interpolation(self) -> None:
        idx_a = pd.date_range("2022-01-01", periods=3, freq="h", tz="UTC")
        idx_b = pd.date_range("2022-01-01 01:00", periods=3, freq="h", tz="UTC")
        frames = {
            "A": pd.DataFrame({"feat_x": [1.0, 2.0, 3.0]}, index=idx_a),
            "B": pd.DataFrame({"feat_x": [10.0, 20.0, 30.0]}, index=idx_b),
        }
        panel = build_panel(frames, "feat_x")
        assert len(panel) == 4
        assert np.isnan(panel.loc[idx_a[0], "B"])
        assert np.isnan(panel.loc[idx_b[-1], "A"])
        assert panel.loc[idx_a[1], "A"] == 2.0

    def test_aggregate_ic_daily_mean(self) -> None:
        idx = pd.date_range("2022-01-01", periods=48, freq="h", tz="UTC")
        ic = pd.Series(np.arange(48, dtype=float), index=idx)
        daily = aggregate_ic(ic, "1D")
        assert len(daily) == 2
        assert daily.iloc[0] == pytest.approx(np.mean(np.arange(24)))

    def test_aggregate_ic_drops_empty_bins(self) -> None:
        idx = pd.to_datetime(["2022-01-01 00:00", "2022-01-03 00:00"], utc=True)
        daily = aggregate_ic(pd.Series([0.1, 0.2], index=idx), "1D")
        assert len(daily) == 2  # 中间无数据的空 bin 必须丢弃，不当作 0


class TestGating:
    def test_passing_series(self) -> None:
        idx = pd.date_range("2022-01-01", periods=100, freq="D", tz="UTC")
        ic = pd.Series(np.linspace(0.02, 0.08, 100), index=idx, name="label_ret_24")
        report = evaluate_cross_section("feat_x", ic, "1D", 5, SYMBOLS, 0, THRESHOLDS)
        assert report.ic_mean == pytest.approx(0.05)
        assert report.ic_ir > 0.5
        assert report.passed is True

    def test_positive_ratio_gate_blocks(self) -> None:
        idx = pd.date_range("2022-01-01", periods=100, freq="D", tz="UTC")
        values = np.concatenate([np.full(55, 0.10), np.full(45, -0.02)])
        ic = pd.Series(values, index=idx, name="label_ret_24")
        report = evaluate_cross_section("feat_x", ic, "1D", 5, SYMBOLS, 0, THRESHOLDS)
        assert report.ic_mean > 0.03          # 均值过门槛
        assert report.ic_positive_ratio == pytest.approx(0.55)  # 恰好 55%，未超过
        assert report.passed is False

    def test_negative_ic_never_passes(self) -> None:
        idx = pd.date_range("2022-01-01", periods=100, freq="D", tz="UTC")
        ic = pd.Series(np.linspace(-0.08, -0.02, 100), index=idx, name="label_ret_24")
        report = evaluate_cross_section("feat_x", ic, "1D", 5, SYMBOLS, 0, THRESHOLDS)
        assert report.ic_ir < 0
        assert report.passed is False


def test_run_cross_section_writes_report(tmp_path) -> None:
    symbols = ["A", "B", "C", "D", "E"]
    idx = pd.date_range("2022-01-01", periods=48, freq="h", tz="UTC")
    out_dir = tmp_path / "processed" / "1h"
    out_dir.mkdir(parents=True)
    for i, symbol in enumerate(symbols):
        scale = float(i + 1)
        pd.DataFrame(
            {
                # 从 1 起：若从 0 起，首行各标的值全为 0 → 截面秩序全并列 → IC 记 NaN
                "feat_x": np.arange(1, 49, dtype=float) * scale,
                "label_ret_24": np.arange(1, 49, dtype=float) * scale,
            },
            index=idx,
        ).to_parquet(out_dir / f"{symbol}.parquet")

    reports = run_cross_section(
        symbols, "1h", "1D", 5, THRESHOLDS,
        tmp_path / "processed", tmp_path / "experiments",
    )
    assert len(reports) == 1
    assert reports[0].n_symbols == 5
    assert reports[0].n_cross_sections == 48
    assert reports[0].n_periods == 2
    assert (tmp_path / "experiments" / "research_cs_1h.json").exists()
