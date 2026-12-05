"""test_basis_features.py — 现货/合约基差特征口径测试。

核心断言：
1. 现货 K 线 2025 起改用微秒时间戳，必须归一到毫秒，否则与合约完全对不上；
2. 现货缺该时刻时基差记 NaN，禁止 ffill 或插值（红线 10）；
3. 基差特征在 T 只用 T 及之前的收盘价（无未来函数）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.basis import _normalize_timestamps, add_basis_features


def make_bars(n: int = 48, start: str = "2022-01-01") -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq="h", tz="UTC")
    close = 100.0 + np.arange(n, dtype=float)
    return pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": 1.0},
        index=idx,
    )


class TestNormalizeTimestamps:
    def test_milliseconds_pass_through(self) -> None:
        ms = pd.Series([1_640_995_200_000, 1_640_998_800_000])
        assert _normalize_timestamps(ms).tolist() == ms.tolist()

    def test_microseconds_are_converted(self) -> None:
        ms = pd.Series([1_735_689_600_000, 1_735_693_200_000])       # 2025-01-01
        us = ms * 1_000                                                # 同一时刻的微秒表示
        assert _normalize_timestamps(us).tolist() == ms.tolist()

    def test_mixed_units_in_one_series(self) -> None:
        ms = pd.Series([1_640_995_200_000, 1_735_689_600_000])
        mixed = pd.Series([1_640_995_200_000, 1_735_689_600_000 * 1_000])
        assert _normalize_timestamps(mixed).tolist() == ms.tolist()


class TestBasisFeatures:
    def test_basis_is_relative_spread(self) -> None:
        bars = make_bars(4)
        spot = bars["close"] * 0.99  # 合约比现货贵 1%
        out = add_basis_features(bars, spot)
        np.testing.assert_allclose(out["feat_basis"].to_numpy(), 1.0 / 0.99 - 1.0, rtol=1e-12)

    def test_missing_spot_is_nan_not_filled(self) -> None:
        bars = make_bars(48)
        spot = bars["close"].copy()
        spot.iloc[10:15] = np.nan  # 现货缺这 5 根
        out = add_basis_features(bars, spot)
        assert out["feat_basis"].iloc[10:15].isna().all()
        assert out["feat_basis"].iloc[9:16].notna().sum() == 2  # 只有两侧各 1 根有效

    def test_inverted_column_is_negative_zscore(self) -> None:
        bars = make_bars(1200)
        rng = np.random.default_rng(3)
        spot = bars["close"] * (1.0 + rng.normal(0, 1e-4, size=len(bars)))
        out = add_basis_features(bars, spot)
        z = out["feat_basis_z30d"]
        assert z.notna().sum() > 0
        np.testing.assert_allclose(
            out["feat_basis_inv"].to_numpy()[z.notna().to_numpy()],
            -z.to_numpy()[z.notna().to_numpy()],
            rtol=1e-12,
        )

    def test_no_lookahead(self) -> None:
        """截掉 T 之后的现货，T 及之前的基差必须逐位不变。"""
        bars = make_bars(72)
        rng = np.random.default_rng(11)
        spot = bars["close"] * (1.0 + rng.normal(0, 1e-4, size=len(bars)))

        full = add_basis_features(bars, spot)
        cut = 48
        truncated = add_basis_features(bars.iloc[:cut], spot.iloc[:cut])
        pd.testing.assert_series_equal(
            full["feat_basis"].iloc[:cut], truncated["feat_basis"], check_names=False
        )
