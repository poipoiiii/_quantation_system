"""test_walk_forward.py — 时间切分与标签泄漏防护测试（不训练重模型、不触网）。

对应红线 agents.md §5.7（禁止随机切分）与 §5.1（禁止未来函数）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.train import (
    WalkForwardConfig,
    assert_no_label_leak,
    make_folds,
    run_walk_forward,
)

HORIZON = 4


def make_dataset(n: int = 400, horizon: int = HORIZON) -> pd.DataFrame:
    """合成带特征与标签的数据；无 NaN，保证 dropna 前后长度一致。"""
    rng = np.random.default_rng(0)
    idx = pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC")
    close = pd.Series(100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, n))), index=idx)
    df = pd.DataFrame({"close": close}, index=idx)
    df["feat_a"] = rng.normal(0.0, 1.0, n)
    df["feat_b"] = rng.normal(0.0, 1.0, n)
    df[f"label_ret_{horizon}"] = close.shift(-horizon) / close.shift(-1) - 1.0
    return df.dropna()


class TestFoldGeometry:
    def _cfg(self, embargo: int = 5) -> WalkForwardConfig:
        return WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=embargo)

    def test_folds_ordered_and_disjoint(self) -> None:
        cfg = self._cfg()
        folds = make_folds(400, cfg)
        assert folds
        for f in folds:
            assert f.train_start < f.train_end
            assert f.train_end <= f.valid_start < f.valid_end
            assert f.valid_start - f.train_end == cfg.embargo_bars
        for prev, nxt in zip(folds, folds[1:]):
            assert nxt.train_start == prev.train_start + cfg.step_bars
            assert prev.valid_end <= nxt.valid_start  # 验证窗口不重叠

    def test_folds_stay_within_sample(self) -> None:
        folds = make_folds(400, self._cfg())
        assert folds[0].train_start == 0
        assert all(f.valid_end <= 400 for f in folds)

    def test_no_folds_when_sample_too_short(self) -> None:
        assert make_folds(50, self._cfg()) == []

    @pytest.mark.parametrize("kwargs", [
        {"train_bars": 10},
        {"valid_bars": 1},
        {"step_bars": 0},
        {"embargo_bars": -1},
    ])
    def test_invalid_config_rejected(self, kwargs: dict) -> None:
        base = {"train_bars": 100, "valid_bars": 20, "step_bars": 20, "embargo_bars": 5}
        with pytest.raises(ValueError):
            WalkForwardConfig(**{**base, **kwargs})


class TestLabelLeakGuard:
    def test_rejects_embargo_smaller_than_horizon(self) -> None:
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=2)
        folds = make_folds(300, cfg)
        with pytest.raises(ValueError, match="标签泄漏"):
            assert_no_label_leak(folds, HORIZON)

    def test_accepts_embargo_equal_to_horizon(self) -> None:
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=HORIZON)
        folds = make_folds(300, cfg)
        assert_no_label_leak(folds, HORIZON)

    def test_accepts_embargo_larger_than_horizon(self) -> None:
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=50)
        make_folds(400, cfg)
        assert_no_label_leak(make_folds(400, cfg), HORIZON)


class TestOutOfSampleOnly:
    def test_predictions_exist_only_in_validation_windows(self) -> None:
        """折外预测不得出现在任何训练窗口内（否则就是自欺欺人的样本内结果）。"""
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=HORIZON)
        df = make_dataset(400)
        report, oos = run_walk_forward(df, "TESTUSDT", "1h", cfg, model_name="ridge", seed=0)

        folds = make_folds(len(df), cfg)
        assert report.n_folds == len(folds)
        assert len(oos) == sum(f.valid_end - f.valid_start for f in folds)

        valid_positions = set()
        for f in folds:
            valid_positions.update(range(f.valid_start, f.valid_end))
        oos_positions = {df.index.get_loc(ts) for ts in oos.index}
        assert oos_positions <= valid_positions

    def test_first_oos_row_not_before_first_validation(self) -> None:
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=HORIZON)
        df = make_dataset(400)
        _, oos = run_walk_forward(df, "TESTUSDT", "1h", cfg, model_name="ridge", seed=0)
        first_valid = make_folds(len(df), cfg)[0].valid_start
        assert df.index.get_loc(oos.index[0]) >= first_valid

    def test_report_records_reproducibility_fields(self) -> None:
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=HORIZON)
        report, _ = run_walk_forward(make_dataset(400), "TESTUSDT", "1h", cfg, model_name="ridge", seed=7)
        assert report.seed == 7
        assert report.git_rev
        assert report.data_start and report.data_end
        assert report.feature_cols == ("feat_a", "feat_b")
        assert report.horizon_bars == HORIZON

    def test_insufficient_sample_raises(self) -> None:
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=HORIZON)
        with pytest.raises(ValueError, match="不足以形成一折"):
            run_walk_forward(make_dataset(120), "TESTUSDT", "1h", cfg, model_name="ridge")

    def test_missing_feature_columns_raises(self) -> None:
        df = make_dataset(400).drop(columns=["feat_a", "feat_b"])
        cfg = WalkForwardConfig(train_bars=100, valid_bars=20, step_bars=20, embargo_bars=HORIZON)
        with pytest.raises(KeyError, match="feat_"):
            run_walk_forward(df, "TESTUSDT", "1h", cfg, model_name="ridge")
