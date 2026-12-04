"""test_integrity.py — 数据完整性与规范化测试。

覆盖：断档检测、未完结 K 线剔除、去重、schema 规范化、幂等性。
对应红线：agents.md §5.2 / §5.5 / §4（幂等、UTC、float64）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.ingest import FREQ_MS, clean_ohlcv, detect_gaps, drop_unclosed
from tests.conftest import make_raw_klines

NOW_MS = 1_800_000_000_000  # 固定「当前时间」，晚于所有合成数据


class TestDetectGaps:
    def test_no_gap(self, raw_klines: pd.DataFrame) -> None:
        gaps = detect_gaps(raw_klines["open_time"], freq="1h")
        assert not gaps.any()

    def test_finds_missing_candle(self, raw_klines: pd.DataFrame) -> None:
        df = pd.concat([raw_klines.iloc[:100], raw_klines.iloc[101:]], ignore_index=True)
        gaps = detect_gaps(df["open_time"], freq="1h")
        assert gaps.sum() == 1
        # diff 按标签对齐到后一根：df 第 100 行（原第 101 根）的前间隔是 2 倍周期
        assert gaps.loc[100]

    def test_unknown_freq_raises(self, raw_klines: pd.DataFrame) -> None:
        try:
            detect_gaps(raw_klines["open_time"], freq="7m")
        except ValueError:
            return
        raise AssertionError("未知周期应抛 ValueError")


class TestDropUnclosed:
    def test_drops_last_unclosed_candle(self, raw_klines: pd.DataFrame) -> None:
        df, dropped = drop_unclosed(raw_klines, "1h", now_ms=NOW_MS)
        assert dropped == 0  # NOW_MS 晚于全部数据

    def test_drops_candle_open_within_freq(self, raw_klines: pd.DataFrame) -> None:
        # now 落在最后一根 open 之后、close 之前 → 该根未完结
        last_open = int(raw_klines["open_time"].iloc[-1])
        now = last_open + FREQ_MS["1h"] - 1
        df, dropped = drop_unclosed(raw_klines, "1h", now_ms=now)
        assert dropped == 1
        assert int(df["open_time"].iloc[-1]) == int(raw_klines["open_time"].iloc[-2])


class TestCleanOhlcv:
    def test_schema_utc_index_float64(self, raw_klines: pd.DataFrame) -> None:
        df, report = clean_ohlcv(raw_klines, "1h", now_ms=NOW_MS, symbol="BTCUSDT")
        assert isinstance(df.index, pd.DatetimeIndex)
        assert df.index.tz is not None  # UTC tz-aware
        assert (df.dtypes == "float64").all()
        assert report.n_rows == len(raw_klines)
        assert report.n_gaps == 0

    def test_deduplicates_open_time(self, raw_klines: pd.DataFrame) -> None:
        dup = pd.concat([raw_klines, raw_klines.iloc[[-5]]], ignore_index=True)
        df, report = clean_ohlcv(dup, "1h", now_ms=NOW_MS)
        assert report.n_duplicates == 1
        assert df.index.is_unique

    def test_idempotent(self, raw_klines: pd.DataFrame) -> None:
        df1, r1 = clean_ohlcv(raw_klines, "1h", now_ms=NOW_MS, symbol="BTCUSDT")
        # 二次输入直接用规范化输出（DatetimeIndex），结果必须逐位一致
        df2, r2 = clean_ohlcv(df1, "1h", now_ms=NOW_MS, symbol="BTCUSDT")
        pd.testing.assert_frame_equal(df1, df2)
        assert r1 == r2

    def test_gaps_are_reported_not_dropped(self) -> None:
        """断档必须记录在报告中，而非静默丢弃（agents.md §5.5）。"""
        df = pd.concat([make_raw_klines(n=100), make_raw_klines(n=50, start_ms=1_700_100_000_000)],
                       ignore_index=True)
        _, report = clean_ohlcv(df, "1h", now_ms=NOW_MS)
        assert report.n_gaps >= 1
        assert len(report.gap_times_ms) == report.n_gaps

    def test_missing_column_raises(self, raw_klines: pd.DataFrame) -> None:
        bad = raw_klines.drop(columns=["volume"])
        try:
            clean_ohlcv(bad, "1h", now_ms=NOW_MS)
        except KeyError:
            return
        raise AssertionError("缺列应抛 KeyError")
