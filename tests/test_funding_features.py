"""test_funding_features.py — 资金费率特征的前向偏差与解析测试。

核心断言（agents.md §5.1 / §5.6）：
1. 结算时点晚于某根 K 线收线时，不允许出现在该根特征里；
2. 篡改未来结算不影响历史行特征；
3. 归档 CSV 带表头 / 不带表头都能解析；
4. 结算缺档必须被审计记录，不能静默当作完整。
"""

from __future__ import annotations

import pandas as pd

from src.funding import add_funding_features, audit, parse_funding_csv

START = "2024-01-01"


def make_bars(n: int = 24) -> pd.DataFrame:
    idx = pd.date_range(START, periods=n, freq="1h", tz="UTC")
    idx.name = "open_time_utc"
    return pd.DataFrame({"close": [100.0 + i for i in range(n)]}, index=idx)


def make_funding(rows: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "calc_time": [_ms(ts) for ts, _ in rows],
            "funding_interval_hours": [8.0] * len(rows),
            "last_funding_rate": [rate for _, rate in rows],
        }
    )


def _ms(ts: str) -> int:
    return int(pd.Timestamp(ts, tz="UTC").timestamp() * 1000)


class TestFundingPit:
    def test_settlement_after_close_not_visible(self) -> None:
        """08:00:00.005 的结算不得出现在 07:00 那根（收线 08:00）的特征里。"""
        bars = make_bars(12)
        funding = make_funding([
            ("2024-01-01 00:00:00.005", 0.0001),
            ("2024-01-01 08:00:00.005", 0.0002),
        ])
        out = add_funding_features(bars, funding)
        assert out.loc[pd.Timestamp("2024-01-01 07:00", tz="UTC"), "feat_fund_last"] == 0.0001
        assert out.loc[pd.Timestamp("2024-01-01 08:00", tz="UTC"), "feat_fund_last"] == 0.0002

    def test_future_settlement_does_not_change_past(self) -> None:
        bars = make_bars(24)
        base = make_funding([
            ("2024-01-01 00:00:00.005", 0.0001),
            ("2024-01-01 08:00:00.005", 0.0002),
            ("2024-01-01 16:00:00.005", 0.0003),
        ])
        perturbed = base.copy()
        perturbed.loc[perturbed.index[-1], "last_funding_rate"] = 0.05
        a = add_funding_features(bars, base, cum_window_h=3, zscore_window_h=24)
        b = add_funding_features(bars, perturbed, cum_window_h=3, zscore_window_h=24)
        cut = pd.Timestamp("2024-01-01 08:00", tz="UTC")
        cols = [c for c in a.columns if c.startswith("feat_fund_")]
        pd.testing.assert_frame_equal(a.loc[:cut, cols], b.loc[:cut, cols])

    def test_cum_window_sums_only_known_settlements(self) -> None:
        """cum_3h 在第三笔结算所在根之前必须是 NaN，之后等于三笔之和。"""
        bars = make_bars(24)
        funding = make_funding([
            ("2024-01-01 00:00:00.005", 0.0001),
            ("2024-01-01 01:00:00.005", 0.0002),
            ("2024-01-01 02:00:00.005", 0.0004),
        ])
        out = add_funding_features(bars, funding, cum_window_h=3, zscore_window_h=24)
        col = "feat_fund_cum_3h"
        assert pd.isna(out[col].iloc[1])
        assert abs(out[col].iloc[2] - 0.0007) < 1e-12
        assert out[col].iloc[5] == 0.0  # 最近 3 根内没有新结算，累计成本回到 0

    def test_empty_funding_gives_nan_not_zero(self) -> None:
        """没有费率数据时如实给 NaN，不得用 0 冒充「费率为零」。"""
        out = add_funding_features(make_bars(6), pd.DataFrame())
        cols = [c for c in out.columns if c.startswith("feat_fund_")]
        assert cols
        assert out[cols].isna().all().all()


class TestFundingParsing:
    def test_header_csv(self) -> None:
        raw = (
            b"calc_time,funding_interval_hours,last_funding_rate\n"
            b"1640995200006,8,0.00010000\n"
            b"1641024000009,8,-0.00020000\n"
        )
        df = parse_funding_csv(raw)
        assert len(df) == 2
        assert df["calc_time"].tolist() == [1640995200006, 1641024000009]
        assert df["last_funding_rate"].iloc[1] == -0.0002

    def test_headerless_csv(self) -> None:
        raw = b"1640995200006,8,0.00010000\n1641024000009,8,0.00020000\n"
        df = parse_funding_csv(raw)
        assert list(df.columns) == ["calc_time", "funding_interval_hours", "last_funding_rate"]
        assert len(df) == 2

    def test_audit_detects_missing_settlement(self, tmp_path) -> None:
        """缺失一笔 8h 结算时 n_gaps 必须大于 0，不能被静默跳过。"""
        funding = make_funding([
            ("2024-01-01 00:00:00", 0.0001),
            ("2024-01-01 08:00:00", 0.0001),
            ("2024-01-02 00:00:00", 0.0001),
        ])
        report = audit(funding, "BTCUSDT", tmp_path)
        assert report["n_gaps"] == 1
        assert report["median_interval_hours"] == 8.0
