"""timing.py — 时序择时层（深度）：判断「此刻该不该持有」。

与截面层（research.py / train.py）的分工：
- 广度层回答「选哪个标的」——截面排序，输出相对强弱；
- 深度层回答「现在持不持」——单标的时序，输出 1（持多）/ 0（空仓）。

为什么不复用 train.py 的回归目标：固定前瞻收益只奖励「最终涨了多少」，
V 字里先跌 8% 再涨 20% 与一路涨 20% 得分相同，模型因此学不到「该先跑」。
这里改用 labels.triple_barrier 的净收益作目标 —— 止损/止盈/时间三个障碍
与 config.signal、config.exit 同源，训练口径与交易口径一致。

红线对应（agents.md §5）：
- §5.7 时间切分，禁止随机切分；验证一律 walk-forward + embargo >= 标签跨度；
- §5.11 每次实验落盘区间、参数、代码版本、指标。

本模块只做「训练 + 样本外信号」，资金曲线与实盘下单不在这里。
"""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
import pandas as pd

from src.train import WalkForwardConfig, assert_no_label_leak, make_folds

# 深度层专用特征白名单，不走 train.py 的「全取 feat_*」口径。
# 理由：截面层和时序层的最优输入不同，混在一起会让两层的实验结果无法归因。
TIMING_FEATURES: tuple[str, ...] = (
    "feat_log_ret_1",
    "feat_log_ret_24",
    "feat_zscore_20",
    "feat_vol_20",
    "feat_atr_pct_14",
    "feat_rsi_14",
    "feat_bb_pos_20",
    "feat_vol_ratio_20",
    "feat_wick_low_1",
    "feat_dd_from_high_72",
    "feat_rebound_from_low_24",
    "feat_fund_mean_24h",
    "feat_basis",
)


@dataclass(frozen=True)
class TimingConfig:
    """择时层配置。窗口单位是根，默认按 1h 设计。"""

    train_bars: int = 8760        # 1 年
    valid_bars: int = 1440        # 60 天
    step_bars: int = 1440
    embargo_bars: int = 24        # >= 标签跨度
    horizon: int = 24             # 最大持有根数
    enter_quantile: float = 0.5   # 只做预测最强的 50% 时间

    def __post_init__(self) -> None:
        if not 0.0 < self.enter_quantile <= 1.0:
            raise ValueError("enter_quantile 必须落在 (0, 1]")
        if self.embargo_bars < self.horizon:
            raise ValueError(
                f"embargo_bars={self.embargo_bars} < horizon={self.horizon}，训练标签会伸进验证段"
            )

    def fold_config(self) -> WalkForwardConfig:
        return WalkForwardConfig(
            train_bars=self.train_bars,
            valid_bars=self.valid_bars,
            step_bars=self.step_bars,
            embargo_bars=self.embargo_bars,
        )


def build_model(seed: int) -> object:
    """深度层基线：LightGBM 回归。样本量比截面层小，树更浅、正则更强。"""
    import lightgbm as lgb

    return lgb.LGBMRegressor(
        n_estimators=300,
        learning_rate=0.03,
        num_leaves=7,
        max_depth=3,
        min_child_samples=100,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=0.8,
        reg_lambda=1.0,
        random_state=seed,
        deterministic=True,
        force_row_wise=True,
        n_jobs=1,
        verbose=-1,
    )


def make_signal(pred: np.ndarray, threshold: float) -> np.ndarray:
    """预测 → 持仓信号：超过阈值才持多，否则空仓。不做空（波段策略只吃反弹）。"""
    return (pred > threshold).astype(float)


def non_overlapping_entries(signal: np.ndarray, horizon: int) -> np.ndarray:
    """取入场点：信号为正且距上次入场 >= horizon，避免持有期重叠重复计数。"""
    if horizon < 1:
        raise ValueError("horizon 必须 >= 1")
    out: list[int] = []
    last = -10**9
    for i in np.flatnonzero(signal > 0):
        if i - last >= horizon:
            out.append(int(i))
            last = int(i)
    return np.asarray(out, dtype=int)


def periodic_samples(n: int, horizon: int) -> np.ndarray:
    """对照组：不分信号，每 horizon 根取一根，构成同口径的无条件基准。"""
    return np.arange(0, n, max(horizon, 1), dtype=int)


@dataclass(frozen=True)
class EntryStats:
    """交易级统计。样本太少时 t 统计没有意义，这里照样算但不解读。"""

    n: int
    mean_ret: float
    win_rate: float
    mean_win: float
    mean_loss: float
    t_stat: float


def entry_stats(ret: np.ndarray) -> EntryStats:
    ret = ret[np.isfinite(ret)]
    n = len(ret)
    if n == 0:
        return EntryStats(0, float("nan"), float("nan"), float("nan"), float("nan"), float("nan"))
    wins = ret[ret > 0]
    losses = ret[ret <= 0]
    mean = float(ret.mean())
    std = float(ret.std(ddof=1)) if n >= 2 else float("nan")
    t = float(mean / (std / np.sqrt(n))) if np.isfinite(std) and std > 0 else float("nan")
    return EntryStats(
        n=n,
        mean_ret=mean,
        win_rate=float((ret > 0).mean()),
        mean_win=float(wins.mean()) if wins.size else 0.0,
        mean_loss=float(losses.mean()) if losses.size else 0.0,
        t_stat=t,
    )


@dataclass(frozen=True)
class TimingReport:
    symbol: str
    freq: str
    label_col: str
    feature_cols: tuple[str, ...]
    missing_features: tuple[str, ...]
    seed: int
    git_rev: str
    data_start: str
    data_end: str
    n_rows: int
    n_folds: int
    cfg: dict
    in_position_ratio: float
    signal: EntryStats
    baseline: EntryStats
    ic_spearman: float
    daily_ic_mean: float
    daily_ic_ir: float
    folds: tuple[dict, ...]


def _git_rev() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def run_timing(
    df: pd.DataFrame,
    symbol: str,
    freq: str,
    cfg: TimingConfig,
    seed: int = 42,
    label_col: str = "label_tb_ret",
) -> tuple[TimingReport, pd.DataFrame]:
    """逐折训练，汇总折外预测与样本外信号。"""
    if label_col not in df.columns:
        raise KeyError(
            f"缺少 {label_col}，先运行 `python -m src.labels --symbols {symbol} "
            f"--freq {freq} --horizon {cfg.horizon} --tb`"
        )
    missing = tuple(c for c in TIMING_FEATURES if c not in df.columns)
    feature_cols = tuple(c for c in TIMING_FEATURES if c in df.columns)
    if not feature_cols:
        raise KeyError("深度层特征一个都不存在，先运行 src.features")

    data = df.loc[:, list(feature_cols) + [label_col]].dropna()
    if len(data) < cfg.train_bars + cfg.embargo_bars + cfg.valid_bars:
        raise ValueError(
            f"样本 {len(data)} 行不足以形成一折（需 >= "
            f"{cfg.train_bars + cfg.embargo_bars + cfg.valid_bars}）"
        )

    folds = make_folds(len(data), cfg.fold_config())
    assert_no_label_leak(folds, cfg.horizon)
    if not folds:
        raise ValueError("没有形成任何折，检查 train/valid/step 配置")

    X = data.loc[:, list(feature_cols)].to_numpy(dtype=float)
    y = data[label_col].to_numpy(dtype=float)

    oos_pred = np.full(len(data), np.nan, dtype=float)
    oos_signal = np.full(len(data), np.nan, dtype=float)
    fold_rows: list[dict] = []

    for f in folds:
        model = build_model(seed)
        model.fit(X[f.train_start:f.train_end], y[f.train_start:f.train_end])
        train_pred = np.asarray(model.predict(X[f.train_start:f.train_end]), dtype=float)
        # 阈值只在训练段定：用训练段预测分位，验证段一律盲用。
        threshold = float(np.quantile(train_pred, cfg.enter_quantile))
        pred = np.asarray(model.predict(X[f.valid_start:f.valid_end]), dtype=float)
        oos_pred[f.valid_start:f.valid_end] = pred
        oos_signal[f.valid_start:f.valid_end] = make_signal(pred, threshold)

        fold_rows.append({
            "fold": f.fold,
            "train_start": str(data.index[f.train_start]),
            "valid_start": str(data.index[f.valid_start]),
            "valid_end": str(data.index[f.valid_end - 1]),
            "threshold": threshold,
            "in_position_ratio": float((pred > threshold).mean()),
            "pred_mean": float(pred.mean()),
        })

    oos = pd.DataFrame(
        {"pred": oos_pred, "signal": oos_signal, "label": y},
        index=data.index,
    ).dropna(subset=["pred"])

    entries = non_overlapping_entries(oos["signal"].to_numpy(), cfg.horizon)
    base = periodic_samples(len(oos), cfg.horizon)
    signal_stats = entry_stats(oos["label"].to_numpy()[entries])
    base_stats = entry_stats(oos["label"].to_numpy()[base])

    ic = oos["pred"].corr(oos["label"], method="spearman")
    daily = oos.groupby(oos.index.floor("1D")).apply(
        lambda g: g["pred"].corr(g["label"], method="spearman") if len(g) >= 5 else np.nan,
        include_groups=False,
    ).dropna()
    daily_mean = float(daily.mean()) if len(daily) else float("nan")
    daily_ir = (
        float(daily.mean() / daily.std(ddof=1))
        if len(daily) >= 2 and daily.std(ddof=1) > 0 else float("nan")
    )

    report = TimingReport(
        symbol=symbol,
        freq=freq,
        label_col=label_col,
        feature_cols=feature_cols,
        missing_features=missing,
        seed=seed,
        git_rev=_git_rev(),
        data_start=str(data.index[0]),
        data_end=str(data.index[-1]),
        n_rows=len(data),
        n_folds=len(folds),
        cfg=asdict(cfg),
        in_position_ratio=float(oos["signal"].mean()),
        signal=signal_stats,
        baseline=base_stats,
        ic_spearman=float(ic) if np.isfinite(ic) else float("nan"),
        daily_ic_mean=daily_mean,
        daily_ic_ir=daily_ir,
        folds=tuple(fold_rows),
    )
    return report, oos


def run_symbol(
    symbol: str,
    freq: str,
    processed_dir: Path,
    experiments_dir: Path,
    cfg: TimingConfig,
    seed: int,
    tag: str = "",
) -> tuple[TimingReport, Path, Path]:
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"缺少 {path}")
    df = pd.read_parquet(path)
    report, oos = run_timing(df, symbol, freq, cfg, seed)

    experiments_dir.mkdir(parents=True, exist_ok=True)
    stem = f"timing_{symbol}_{freq}{tag}"
    (experiments_dir / f"{stem}.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    oos_path = experiments_dir / f"{stem}_oos.parquet"
    oos.to_parquet(oos_path)
    return report, experiments_dir / f"{stem}.json", oos_path


def main() -> int:
    parser = argparse.ArgumentParser(description="时序择时层：walk-forward 训练，输出持多/空仓信号")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", default="1h")
    parser.add_argument("--train-bars", type=int, default=8760)
    parser.add_argument("--valid-bars", type=int, default=1440)
    parser.add_argument("--step-bars", type=int, default=1440)
    parser.add_argument("--embargo-bars", type=int, default=24)
    parser.add_argument("--horizon", type=int, default=24)
    parser.add_argument("--enter-quantile", type=float, default=0.5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    parser.add_argument("--tag", default="", help="产物后缀，避免覆盖同名实验")
    args = parser.parse_args()

    cfg = TimingConfig(
        train_bars=args.train_bars,
        valid_bars=args.valid_bars,
        step_bars=args.step_bars,
        embargo_bars=args.embargo_bars,
        horizon=args.horizon,
        enter_quantile=args.enter_quantile,
    )
    for symbol in args.symbols:
        report, json_path, oos_path = run_symbol(
            symbol, args.freq, args.processed_dir, args.experiments_dir,
            cfg, args.seed, args.tag,
        )
        s, b = report.signal, report.baseline
        print(
            f"[{symbol}] folds={report.n_folds} rows={report.n_rows} "
            f"in_pos={report.in_position_ratio:.1%} "
            f"IC={report.ic_spearman:+.4f} dIC={report.daily_ic_mean:+.4f} "
            f"dIR={report.daily_ic_ir:+.2f}\n"
            f"    signal : n={s.n} mean={s.mean_ret:+.4%} win={s.win_rate:.1%} "
            f"avgW={s.mean_win:+.3%} avgL={s.mean_loss:+.3%} t={s.t_stat:+.2f}\n"
            f"    baseline: n={b.n} mean={b.mean_ret:+.4%} win={b.win_rate:.1%} "
            f"t={b.t_stat:+.2f}\n"
            f"    -> {json_path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
