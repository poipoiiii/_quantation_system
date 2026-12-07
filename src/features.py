"""features.py — 特征工程。

红线（agents.md §5.1）：特征在行 T 只能使用 <= T 的数据；
因子计算窗口不得跨越预测起点。所有 rolling 均为「含 T 的回看窗口」，
禁止使用 center=True、负 shift 或任何右边界 > T 的运算。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def log_return(close: pd.Series, periods: int = 1) -> pd.Series:
    """对数收益：r_T = ln(close_T / close_{T-periods})，仅用 <= T 数据。"""
    if periods < 1:
        raise ValueError("periods 必须 >= 1")
    return np.log(close).diff(periods)


def rolling_zscore(close: pd.Series, window: int) -> pd.Series:
    """回看窗口 z-score：(close_T - mean(<=T)) / std(<=T)，含 T、不含未来。"""
    if window < 2:
        raise ValueError("window 必须 >= 2")
    mean = close.rolling(window, min_periods=window).mean()
    std = close.rolling(window, min_periods=window).std(ddof=0)
    return (close - mean) / std


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """真实波幅（Wilder）：max(H-L, |H-C_prev|, |L-C_prev|)，只用到 T 及之前。"""
    prev_close = close.shift(1)
    return pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14) -> pd.Series:
    """ATR：真实波幅的简单均值。止损/止盈与杠杆反推都从这里取，口径不得分叉。"""
    if window < 2:
        raise ValueError("window 必须 >= 2")
    return true_range(high, low, close).rolling(window, min_periods=window).mean()


def rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """RSI 归一到 0~1（Wilder 平滑）。单边上涨时分母为 0，结果自然为 1。"""
    if window < 2:
        raise ValueError("window 必须 >= 2")
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / window, adjust=False, min_periods=window).mean()
    avg_loss = loss.ewm(alpha=1.0 / window, adjust=False, min_periods=window).mean()
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = avg_gain / avg_loss
        return (100.0 - 100.0 / (1.0 + rs)) / 100.0


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    """在 OHLCV 上追加 feat_* 列。幂等：重复调用结果一致（覆盖写）。"""
    required = {"close"}
    missing = required - set(df.columns)
    if missing:
        raise KeyError(f"缺少必需列：{sorted(missing)}")

    out = df.copy()
    out["feat_log_ret_1"] = log_return(out["close"], periods=1)
    out["feat_log_ret_24"] = log_return(out["close"], periods=24)
    # 预登记反转假设（data/meta/pre_registration_rev24.json）：符号固定为负，
    # 定义 = ln(close_{T-24}/close_T)，评估时不得再调符号或窗口。
    out["feat_rev_24"] = -out["feat_log_ret_24"]
    out["feat_zscore_20"] = rolling_zscore(out["close"], window=20)
    out["feat_vol_20"] = out["feat_log_ret_1"].rolling(20, min_periods=20).std(ddof=0)
    # 预登记低波动假设（data/meta/pre_registration_lowvol20.json）：符号固定为负，
    # 截面方向 = 波动越低、前向收益越高；评估时不得再调符号、窗口或聚合频率。
    out["feat_lowvol_20"] = -out["feat_vol_20"]

    # 以下为波段（时序择时）层特征：只用于判断「此刻该不该持有」，不参与截面排序。
    # 全部为含 T 的回看窗口，无 center、无负 shift。
    if {"high", "low"}.issubset(out.columns):
        atr_raw = atr(out["high"], out["low"], out["close"], window=14)
        out["feat_atr_pct_14"] = atr_raw / out["close"]
        # 下影线占比：本根 (min(O,C) - L) / (H - L)，量化「跌下去被买回来」的拒绝力度。
        span = (out["high"] - out["low"]).replace(0.0, np.nan)
        body_low = np.minimum(out["open"], out["close"]) if "open" in out.columns \
            else out["close"]
        out["feat_wick_low_1"] = (body_low - out["low"]) / span
        # 距 72 根（3 天）高点的回撤：刻画 V 字左侧的深度。
        out["feat_dd_from_high_72"] = out["close"] / out["high"].rolling(
            72, min_periods=72).max() - 1.0
        # 距 24 根低点的反弹幅度：刻画第二波是否已经启动。
        out["feat_rebound_from_low_24"] = out["close"] / out["low"].rolling(
            24, min_periods=24).min() - 1.0
    out["feat_rsi_14"] = rsi(out["close"], window=14)
    ma20 = out["close"].rolling(20, min_periods=20).mean()
    sd20 = out["close"].rolling(20, min_periods=20).std(ddof=0)
    # 布林带位置：0 = 下轨，1 = 上轨；分母为 0 时留 NaN，不伪造中位。
    out["feat_bb_pos_20"] = (out["close"] - ma20) / (2.0 * sd20.replace(0.0, np.nan)) + 0.5
    if "volume" in out.columns:
        vol_ma20 = out["volume"].rolling(20, min_periods=20).mean().replace(0.0, np.nan)
        out["feat_vol_ratio_20"] = out["volume"] / vol_ma20
    return out


def run(symbol: str, freq: str, processed_dir: Path) -> pd.DataFrame:
    """读 processed Parquet → 加特征 → 覆盖写回。"""
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py 生成 {path}")
    df = pd.read_parquet(path)
    df = add_features(df)
    df.to_parquet(path)
    return df


def main() -> int:
    parser = argparse.ArgumentParser(description="特征工程（只含 T 及之前数据）")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    args = parser.parse_args()

    for symbol in args.symbols:
        df = run(symbol, args.freq, args.processed_dir)
        print(f"[{symbol}] rows={len(df)} features="
              f"{[c for c in df.columns if c.startswith('feat_')]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
