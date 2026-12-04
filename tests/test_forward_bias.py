"""test_forward_bias.py — 前向偏差检测（agents.md §5.1 / §4 红线）。

核心断言：
1. 特征在行 T 只依赖 <= T 的数据：截断未来数据后，历史行特征逐位不变。
2. 标签从 T+1 起算，且只依赖 T+1..T+h：修改 T+h 之后的数据不影响其标签。
3. 最后 h 行标签必须为 NaN，禁止回填。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.features import add_features
from src.labels import add_labels, forward_return
from tests.conftest import make_raw_klines

CUT = 200   # 截断点
H = 5       # 标签前瞻根数


def make_labeled(n: int = 300) -> pd.DataFrame:
    return add_labels(add_features(make_raw_klines(n=n)), [H])


class TestFeatureForwardBias:
    def test_features_invariant_to_future_data(self) -> None:
        """截掉 CUT 之后的数据再算特征，前 CUT 行必须与全量计算逐位一致。"""
        full = add_features(make_raw_klines(n=300))
        trunc = add_features(make_raw_klines(n=CUT))
        cols = [c for c in full.columns if c.startswith("feat_")]
        pd.testing.assert_frame_equal(full[cols].iloc[:CUT], trunc[cols])

    def test_features_invariant_to_perturbed_future(self) -> None:
        """篡改 T 之后的 close，行 T 的特征不变。"""
        df = make_raw_klines(n=300)
        base = add_features(df)
        perturbed = df.copy()
        perturbed.loc[perturbed.index[CUT + 1:], "close"] *= 3.0
        after = add_features(perturbed)
        cols = [c for c in base.columns if c.startswith("feat_")]
        pd.testing.assert_frame_equal(base[cols].iloc[:CUT + 1], after[cols].iloc[:CUT + 1])


class TestLabelDefinition:
    def test_label_starts_from_t_plus_1(self) -> None:
        """label_T 必须等于 close_{T+h}/close_{T+1} - 1，而非用 close_T。"""
        close = pd.Series([100.0, 110.0, 120.0, 130.0, 140.0, 150.0])
        label = forward_return(close, horizon=2)
        # T=0: close_2 / close_1 - 1 = 120/110 - 1（T+1 进场）
        assert label.iloc[0] == 120.0 / 110.0 - 1
        # T=1: close_3 / close_2 - 1 = 130/120 - 1
        assert label.iloc[1] == 130.0 / 120.0 - 1

    def test_label_uses_only_t_plus_1_to_t_plus_h(self) -> None:
        """修改 T+h 之后的行，label_T 不变。"""
        df = make_raw_klines(n=300)
        base = add_labels(df, [H])
        perturbed = df.copy()
        perturbed.loc[perturbed.index[CUT + H + 1:], "close"] *= 5.0
        after = add_labels(perturbed, [H])
        col = f"label_ret_{H}"
        # label_T 依赖 close_{T+1..T+h} <= close_{CUT+h}，未被篡改区间覆盖
        pd.testing.assert_series_equal(base[col].iloc[:CUT + 1], after[col].iloc[:CUT + 1])

    def test_tail_labels_are_nan(self) -> None:
        """最后 h 行无完整未来数据，必须是 NaN——禁止回填。"""
        labeled = make_labeled()
        col = f"label_ret_{H}"
        tail = labeled[col].iloc[-H:]
        assert tail.isna().all()
        assert labeled[col].iloc[: -H].notna().all()

    def test_invalid_horizon_raises(self) -> None:
        try:
            forward_return(pd.Series([1.0, 2.0]), horizon=0)
        except ValueError:
            return
        raise AssertionError("horizon=0 应抛 ValueError（标签必须从 T+1 起算）")


class TestPipelineSanity:
    def test_feature_label_overlap_is_allowed_but_ordered(self) -> None:
        """特征用 <=T，标签用 T+1..T+h：两者拼在同一天不构成泄漏。

        形式化检查：对每行，特征的最大依赖索引 <= T < 标签的最小依赖索引。
        通过构造数据直接验证「特征对 T+1 的扰动不敏感」+「标签对 <=T 的扰动不敏感」。
        """
        df = make_raw_klines(n=300)
        base_feat = add_features(df)
        base_label = add_labels(df, [H])

        # 扰动 T（含）之前的数据 → 标签不变。用加法扰动：
        # 乘法扰动对 log-return 类特征是尺度不变的，无法验证特征确实变化
        perturbed = df.copy()
        perturbed.loc[perturbed.index[:CUT + 1], "close"] += 50.0
        after_feat = add_features(perturbed)
        after_label = add_labels(perturbed, [H])

        # 标签在 >= CUT+h+1 的行不受 <=CUT 扰动影响（label_{CUT+h+1} 依赖 CUT+h+2..CUT+2h）
        col = f"label_ret_{H}"
        tail = slice(CUT + H + 1, None)
        assert np.allclose(
            base_label[col].iloc[tail].to_numpy(),
            after_label[col].iloc[tail].to_numpy(),
            equal_nan=True,
        )
        # 特征在被扰动区间内当然变化（ sanity：扰动确实生效）
        assert not np.allclose(
            base_feat["feat_log_ret_1"].iloc[:CUT].to_numpy(),
            after_feat["feat_log_ret_1"].iloc[:CUT].to_numpy(),
            equal_nan=True,
        )
