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
