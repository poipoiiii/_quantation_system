"""train.py — walk-forward 训练骨架。

红线对应（agents.md §5）：
- §5.7 时间切分，禁止随机切分；验证一律 walk-forward，测试集不在本模块打开；
- §5.1 标签是 T+1..T+N 的前向收益，训练段末端的标签会伸进验证段 →
  训练/验证之间必须留 embargo >= 标签跨度，否则构成标签泄漏；
- §5.11 每次实验落盘数据区间、参数、代码版本、指标，禁止只留结论。

本模块只做「训练 + 折外预测」，收益与成本归 backtest.py。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


# --------------------------------------------------------------------------
# 切分
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WalkForwardConfig:
    """滚动窗口切分配置（单位：根 K 线）。"""

    train_bars: int = 2000
    valid_bars: int = 500
    step_bars: int = 500
    embargo_bars: int = 24  # 必须 >= 标签跨度，见 assert_no_label_leak

    def __post_init__(self) -> None:
        if self.train_bars < 50:
            raise ValueError("train_bars 至少 50，否则训练无意义")
        if self.valid_bars < 10:
            raise ValueError("valid_bars 至少 10，否则折外指标不稳定")
        if self.step_bars < 1:
            raise ValueError("step_bars 必须 >= 1")
        if self.embargo_bars < 0:
            raise ValueError("embargo_bars 不能为负")


@dataclass(frozen=True)
class Fold:
    """一折的绝对位置区间，区间为左闭右开。"""

    fold: int
    train_start: int
    train_end: int
    valid_start: int
    valid_end: int


def make_folds(n_bars: int, cfg: WalkForwardConfig) -> list[Fold]:
    """生成滚动折。训练窗口随 step 前移，验证窗口永在训练窗口之后。"""
    folds: list[Fold] = []
    start = 0
    i = 0
    while True:
        train_start = start
        train_end = train_start + cfg.train_bars
        valid_start = train_end + cfg.embargo_bars
        valid_end = valid_start + cfg.valid_bars
        if valid_end > n_bars:
            break
        folds.append(Fold(i, train_start, train_end, valid_start, valid_end))
        start += cfg.step_bars
        i += 1
    return folds


def assert_no_label_leak(folds: list[Fold], horizon_bars: int) -> None:
    """校验隔离带足以覆盖标签跨度，否则训练标签会看到验证期价格。

    训练段最后一行 t = train_end-1，其标签用到 t+1..t+horizon，
    最大触及位置 = train_end-1+horizon。要求它严格早于 valid_start。
    """
    for f in folds:
        max_train_label_pos = f.train_end - 1 + horizon_bars
        if max_train_label_pos >= f.valid_start:
            raise ValueError(
                f"第 {f.fold} 折标签泄漏：训练段最后一行标签触及位置 {max_train_label_pos} "
                f">= 验证起点 {f.valid_start}；需 embargo_bars >= {horizon_bars}"
            )


# --------------------------------------------------------------------------
# 模型
# --------------------------------------------------------------------------


def build_model(name: str, seed: int) -> Any:
    """基线模型优先（agents.md §1）。返回具备 fit/predict 的 sklearn 风格对象。"""
    if name == "lightgbm":
        import lightgbm as lgb

        return lgb.LGBMRegressor(
            n_estimators=200,
            learning_rate=0.05,
            num_leaves=15,
            min_child_samples=50,
            subsample=0.8,
            subsample_freq=1,
            colsample_bytree=0.8,
            random_state=seed,
            deterministic=True,
            force_row_wise=True,
            n_jobs=1,
            verbose=-1,
        )
    if name == "ridge":
        from sklearn.linear_model import Ridge

        return Ridge(alpha=1.0)
    raise ValueError(f"未知模型 {name!r}，可选：lightgbm / ridge")


def _spearman(a: np.ndarray, b: np.ndarray) -> float:
    """折内秩相关；样本太少或方差为零时返回 NaN 而不是编造 0。"""
    if len(a) < 3:
        return float("nan")
    sa, sb = pd.Series(a), pd.Series(b)
    if sa.nunique() < 2 or sb.nunique() < 2:
        return float("nan")
    return float(sa.corr(sb, method="spearman"))


# --------------------------------------------------------------------------
# 报告
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FoldMetrics:
    fold: int
    n_train: int
    n_valid: int
    ic: float
    hit_rate: float
    train_start: str
    train_end: str
    valid_start: str
    valid_end: str


@dataclass(frozen=True)
class TrainReport:
    symbol: str
    freq: str
    model: str
    label_col: str
    feature_cols: tuple[str, ...]
    dropped_feature_cols: tuple[str, ...]
    horizon_bars: int
    seed: int
    git_rev: str
    data_start: str
    data_end: str
    n_rows: int
    n_folds: int
    ic_mean: float
    ic_ir: float
    hit_rate_mean: float
    folds: tuple[FoldMetrics, ...]


def _git_rev() -> str:
    """记录代码版本，保证实验可复现（agents.md §5.11）。"""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def run_walk_forward(
    df: pd.DataFrame,
    symbol: str,
    freq: str,
    cfg: WalkForwardConfig,
    model_name: str = "lightgbm",
    seed: int = 42,
) -> tuple[TrainReport, pd.DataFrame]:
    """逐折训练并汇总折外预测。返回 (报告, 折外 DataFrame[pred, label])。"""
    feature_cols = tuple(sorted(c for c in df.columns if c.startswith("feat_")))
    if not feature_cols:
        raise KeyError("数据中无 feat_* 列，先运行 src/features.py")
    # 全 NaN 列必须剔除：例如还没有预期值来源的 feat_news_surprise_last。
    # 留着它会让下面的 dropna 把整表清空，表现为「一行都训不了」而不是「缺一列」。
    dropped = tuple(c for c in feature_cols if not df[c].notna().any())
    feature_cols = tuple(c for c in feature_cols if c not in dropped)
    if not feature_cols:
        raise KeyError(f"所有 feat_* 列都是全 NaN（{list(dropped)}），无法训练")

    label_col = next((c for c in df.columns if c.startswith("label_ret_")), None)
    if label_col is None:
        raise KeyError("数据中无 label_ret_* 列，先运行 src/labels.py")

    horizon = int(label_col.rsplit("_", 1)[1])
    data = df.loc[:, list(feature_cols) + [label_col]].dropna()
    if len(data) == 0:
        raise ValueError("特征与标签全为 NaN，无法训练")

    folds = make_folds(len(data), cfg)
    assert_no_label_leak(folds, horizon)
    if not folds:
        raise ValueError(
            f"样本 {len(data)} 行不足以形成一折（需 >= "
            f"{cfg.train_bars + cfg.embargo_bars + cfg.valid_bars} 行）"
        )

    X = data.loc[:, list(feature_cols)].to_numpy(dtype=float)
    y = data[label_col].to_numpy(dtype=float)
    index = data.index

    oos_pred = np.full(len(data), np.nan, dtype=float)
    fold_metrics: list[FoldMetrics] = []

    for f in folds:
        model = build_model(model_name, seed)
        model.fit(X[f.train_start:f.train_end], y[f.train_start:f.train_end])
        pred = np.asarray(model.predict(X[f.valid_start:f.valid_end]), dtype=float)
        truth = y[f.valid_start:f.valid_end]
        oos_pred[f.valid_start:f.valid_end] = pred

        fold_metrics.append(FoldMetrics(
            fold=f.fold,
            n_train=f.train_end - f.train_start,
            n_valid=f.valid_end - f.valid_start,
            ic=_spearman(pred, truth),
            hit_rate=float(np.mean(np.sign(pred) == np.sign(truth))),
            train_start=str(index[f.train_start]),
            train_end=str(index[f.train_end - 1]),
            valid_start=str(index[f.valid_start]),
            valid_end=str(index[f.valid_end - 1]),
        ))

    ics = np.array([m.ic for m in fold_metrics], dtype=float)
    valid_ics = ics[~np.isnan(ics)]
    ic_mean = float(valid_ics.mean()) if len(valid_ics) else float("nan")
    ic_ir = (
        float(valid_ics.mean() / valid_ics.std(ddof=1))
        if len(valid_ics) >= 2 and valid_ics.std(ddof=1) > 0
        else float("nan")
    )

    report = TrainReport(
        symbol=symbol,
        freq=freq,
        model=model_name,
        label_col=label_col,
        feature_cols=feature_cols,
        dropped_feature_cols=dropped,
        horizon_bars=horizon,
        seed=seed,
        git_rev=_git_rev(),
        data_start=str(index[0]),
        data_end=str(index[-1]),
        n_rows=len(data),
        n_folds=len(folds),
        ic_mean=ic_mean,
        ic_ir=ic_ir,
        hit_rate_mean=float(np.mean([m.hit_rate for m in fold_metrics])),
        folds=tuple(fold_metrics),
    )

    oos = pd.DataFrame({"pred": oos_pred, "label": y}, index=index)
    return report, oos.dropna(subset=["pred"])


def run_symbol(
    symbol: str,
    freq: str,
    processed_dir: Path,
    experiments_dir: Path,
    cfg: WalkForwardConfig,
    model_name: str,
    seed: int,
) -> tuple[TrainReport, Path]:
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py + features.py + labels.py 生成 {path}")
    df = pd.read_parquet(path)

    report, oos = run_walk_forward(df, symbol, freq, cfg, model_name, seed)

    experiments_dir.mkdir(parents=True, exist_ok=True)
    (experiments_dir / f"train_{symbol}_{freq}.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    oos_path = experiments_dir / f"oos_{symbol}_{freq}.parquet"
    oos.to_parquet(oos_path)
    return report, oos_path


def main() -> int:
    parser = argparse.ArgumentParser(description="walk-forward 训练（时间切分 + embargo）")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True)
    parser.add_argument("--model", default="lightgbm", choices=("lightgbm", "ridge"))
    parser.add_argument("--train-bars", type=int, default=2000)
    parser.add_argument("--valid-bars", type=int, default=500)
    parser.add_argument("--step-bars", type=int, default=500)
    parser.add_argument("--embargo-bars", type=int, default=24,
                        help="训练与验证之间的隔离带，必须 >= 标签跨度")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    args = parser.parse_args()

    cfg = WalkForwardConfig(
        train_bars=args.train_bars,
        valid_bars=args.valid_bars,
        step_bars=args.step_bars,
        embargo_bars=args.embargo_bars,
    )
    failed = False
    for symbol in args.symbols:
        try:
            report, oos_path = run_symbol(
                symbol, args.freq, args.processed_dir, args.experiments_dir,
                cfg, args.model, args.seed,
            )
        except Exception as exc:
            print(f"[{symbol}] 失败: {exc}", file=sys.stderr)
            failed = True
            continue
        print(
            f"[{symbol}] {report.model} folds={report.n_folds} "
            f"IC={report.ic_mean:.4f} ICIR={report.ic_ir:.3f} "
            f"hit={report.hit_rate_mean:.3f} oos={oos_path}"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
