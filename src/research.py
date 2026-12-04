"""research.py — 因子研究：IC / IR / 分层评估骨架。

红线（agents.md §5.8）门槛：IC > 0.03 且 IR > 0.5，IC 正负比例 > 55%
才允许进入组合；样本每截面至少 5 个有效标的。

纪律（agents.md §5.7）：train/valid/test 按时间先后切分，禁止随机切分。
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class FactorReport:
    """单因子评估结果，落盘 experiments/，禁止只留结论。"""

    feature: str
    label: str
    ic_window: int
    ic_mean: float
    ic_ir: float
    ic_positive_ratio: float
    n_obs: int
    passed: bool


def rolling_ic(
    feature: pd.Series,
    label: pd.Series,
    window: int,
    method: str = "spearman",
) -> pd.Series:
    """单标的时序 IC：在滚动窗口内计算 feature 与 label 的秩相关。

    窗口含 T 回看，feature 与 label 均为已对齐的行级数据
    （label 本身是 T+1 起算的前向收益，不构成未来函数）。
    """
    if window < 2:
        raise ValueError("window 必须 >= 2")
    if method == "spearman":
        f = feature.rank()
        l = label.rank()
    elif method == "pearson":
        f, l = feature, label
    else:
        raise ValueError(f"未知 method {method!r}")
    return f.rolling(window, min_periods=window).corr(l)


def information_ratio(ic: pd.Series) -> float:
    """IR = mean(IC) / std(IC)（样本 std，ddof=1）。"""
    ic = ic.dropna()
    if len(ic) < 2:
        return float("nan")
    std = float(ic.std(ddof=1))
    if std == 0.0 or np.isnan(std):
        return float("nan")
    return float(ic.mean() / std)


def evaluate_factor(
    feature: pd.Series,
    label: pd.Series,
    ic_window: int,
    thresholds: dict[str, float],
) -> FactorReport:
    """按 agents.md §5.8 门槛评估单因子。"""
    ic = rolling_ic(feature, label, ic_window)
    ic_mean = float(ic.dropna().mean()) if ic.notna().any() else float("nan")
    ic_ir = information_ratio(ic)
    ic_valid = ic.dropna()
    pos_ratio = float((ic_valid > 0).mean()) if len(ic_valid) else float("nan")

    passed = (
        not np.isnan(ic_mean) and not np.isnan(ic_ir) and not np.isnan(pos_ratio)
        and ic_mean > thresholds["ic_min"]
        and ic_ir > thresholds["ir_min"]
        and pos_ratio > thresholds["ic_positive_ratio_min"]
    )
    return FactorReport(
        feature=str(feature.name or "feature"),
        label=str(label.name or "label"),
        ic_window=ic_window,
        ic_mean=ic_mean,
        ic_ir=ic_ir,
        ic_positive_ratio=pos_ratio,
        n_obs=int(ic.notna().sum()),
        passed=bool(passed),
    )


def run(
    symbol: str,
    freq: str,
    ic_window: int,
    thresholds: dict[str, float],
    processed_dir: Path,
    experiments_dir: Path,
) -> list[FactorReport]:
    """读含特征与标签的 Parquet，逐因子评估并落盘实验记录。"""
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py + features.py + labels.py 生成 {path}")
    df = pd.read_parquet(path)

    label_col = next((c for c in df.columns if c.startswith("label_ret_")), None)
    if label_col is None:
        raise KeyError("数据中无 label_ret_* 列，先运行 src/labels.py")

    reports = [
        evaluate_factor(df[c], df[label_col], ic_window, thresholds)
        for c in df.columns if c.startswith("feat_")
    ]

    experiments_dir.mkdir(parents=True, exist_ok=True)
    out = experiments_dir / f"research_{symbol}_{freq}.json"
    out.write_text(json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2), encoding="utf-8")
    return reports


def main() -> int:
    parser = argparse.ArgumentParser(description="IC/IR 因子评估")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True)
    parser.add_argument("--ic-window", type=int, default=720)
    parser.add_argument("--ic-min", type=float, default=0.03)
    parser.add_argument("--ir-min", type=float, default=0.5)
    parser.add_argument("--pos-ratio-min", type=float, default=0.55)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    args = parser.parse_args()

    thresholds = {
        "ic_min": args.ic_min,
        "ir_min": args.ir_min,
        "ic_positive_ratio_min": args.pos_ratio_min,
    }
    for symbol in args.symbols:
        for r in run(symbol, args.freq, args.ic_window, thresholds, args.processed_dir, args.experiments_dir):
            verdict = "PASS" if r.passed else "REJECT"
            print(f"[{symbol}] {r.feature}: IC={r.ic_mean:.4f} IR={r.ic_ir:.3f} "
                  f"pos%={r.ic_positive_ratio:.2f} -> {verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
