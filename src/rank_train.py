"""rank_train.py — 截面排序基线（LambdaRank）。

广度层的正式检验：多因子排序能否超过单因子 feat_lowvol_20 的日频截面 IC。

与 train.py 的区别（不能混用）：
- train.py 是「单标的时序回归」，评价是单标的时序 IC；
- 本模块是「多标的截面排序」，评价是逐日截面 IC 再聚合，与红线 8 同口径。

红线（agents.md §5）：
- §5.7 按日期 walk-forward，禁止随机切分；embargo >= 标签跨度；
- §5.11 落盘区间、参数、代码版本、指标。

预登记：data/meta/pre_registration_rank_baseline.json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
import pandas as pd

from src.research import DEFAULT_IC_MIN, DEFAULT_IR_MIN, DEFAULT_POS_RATIO_MIN

LABEL_COL = "label_ret_24"
EXCLUDE_PREFIX = ("feat_fund_",)   # 预登记：资金费类特征实测 IC 0.002~0.004，属噪声
COVERAGE_MIN = 0.80                # 预登记：标的覆盖率低于此值的特征剔除
N_LEVELS = 5                       # relevance 档数
MIN_SYMBOLS_PER_DAY = 5            # 与 research.DEFAULT_MIN_SYMBOLS 一致

# 镜像/高度冗余特征：与保留列一一对应，留着只会让线性模型系数互相抵消，
# 让树模型在训练段多记一层噪声。对应预登记 pre_registration_rank_ridge.json。
REDUNDANT_FEATURES = frozenset({
    "feat_rev_24",       # = -feat_log_ret_24
    "feat_lowvol_20",    # = -feat_vol_20
    "feat_basis_z30d",   # 与 feat_basis 高度相关
    "feat_basis_inv",    # 与 feat_basis 高度相关
})


@dataclass(frozen=True)
class Thresholds:
    """判定门槛。必须来自预登记或 research.py 的红线 8 常量，不得就地写字面量。"""

    ic_min: float
    ir_min: float
    pos_min: float
    source: str

    def describe(self) -> str:
        return (
            f"IC>{self.ic_min:.4f} 且 IR>{self.ir_min:.2f} 且 正比例>{self.pos_min:.1%}"
            f"（来源：{self.source}）"
        )


# 预登记 pass_criteria 的键 → Thresholds 字段。键名固定，值才是每次实验可变的。
_PREREG_KEYS = {
    "ic_mean_gt": "ic_min",
    "ic_ir_gt": "ir_min",
    "ic_positive_ratio_gt": "pos_min",
}


def load_thresholds(prereg: Path | None) -> Thresholds:
    """从预登记 JSON 读门槛；没给预登记时退回 research.py 的红线 8 常量。

    为什么不允许就地写字面量：上一轮的判定用的是旧门槛 0.075/0.5/0.55，
    而预登记写的是 0.0696/0.24/59.4%，两边对不上，报告里的 PASS/FAIL 会骗人。
    """
    if prereg is None:
        return Thresholds(
            ic_min=DEFAULT_IC_MIN,
            ir_min=DEFAULT_IR_MIN,
            pos_min=DEFAULT_POS_RATIO_MIN,
            source="research.py 红线 8 默认（未提供预登记）",
        )
    if not prereg.exists():
        raise FileNotFoundError(f"预登记文件不存在：{prereg}")
    data = json.loads(prereg.read_text(encoding="utf-8"))
    # 兼容两种写法：顶层 pass_criteria，或嵌在 evaluation 段下（现有预登记都是后者）
    criteria = data.get("pass_criteria")
    if criteria is None:
        criteria = (data.get("evaluation") or {}).get("pass_criteria")
    if not isinstance(criteria, dict):
        raise KeyError(f"{prereg} 缺少 pass_criteria 段（顶层或 evaluation 下均可）")
    missing = [k for k in _PREREG_KEYS if k not in criteria]
    if missing:
        raise KeyError(f"{prereg} 的 pass_criteria 缺少字段：{missing}")
    return Thresholds(
        ic_min=float(criteria["ic_mean_gt"]),
        ir_min=float(criteria["ic_ir_gt"]),
        pos_min=float(criteria["ic_positive_ratio_gt"]),
        source=str(prereg),
    )


@dataclass(frozen=True)
class RankConfig:
    train_days: int = 500
    valid_days: int = 60
    step_days: int = 60
    embargo_days: int = 2
    holdout_frac: float = 0.0      # 尾部留出的确认段比例，0 = 不留

    def __post_init__(self) -> None:
        if self.embargo_days < 1:
            raise ValueError("embargo_days 必须 >= 1（标签跨度 24 根 = 1 天）")
        if self.valid_days < 5:
            raise ValueError("valid_days 至少 5，否则日频 IC 不稳定")
        if not 0.0 <= self.holdout_frac < 0.5:
            raise ValueError("holdout_frac 必须落在 [0, 0.5)")


# --------------------------------------------------------------------------
# 数据
# --------------------------------------------------------------------------


def load_panel(
    symbols: list[str],
    processed_dir: Path,
    freq: str,
    label_col: str = LABEL_COL,
) -> pd.DataFrame:
    """把多标的拼成长表，并按日频采样（每标的每天取 00:00 UTC 那根）。

    日频采样是刻意的：1h 上相邻两行标签重叠 23/24，直接用会让有效样本虚高、
    IC 高估。每天一根后标签恰好不重叠，与 embargo 的 1 天假设一致。
    """
    frames: list[pd.DataFrame] = []
    skipped: list[str] = []
    for symbol in symbols:
        path = processed_dir / freq / f"{symbol}.parquet"
        if not path.exists():
            skipped.append(symbol)
            continue
        df = pd.read_parquet(path)
        if label_col not in df.columns:
            skipped.append(symbol)
            continue
        keep = [c for c in df.columns if c.startswith("feat_")] + [label_col]
        sub = df.loc[df.index.hour == 0, keep].copy()
        if sub.empty:
            skipped.append(symbol)
            continue
        sub["symbol"] = symbol
        sub["date"] = sub.index.floor("1D")
        frames.append(sub)
    if skipped:
        print(f"[rank] 跳过 {len(skipped)} 个标的（缺文件/缺标签/无 00:00 行）：{skipped}", file=sys.stderr)
    if not frames:
        raise RuntimeError("没有任何标的可用，先跑 ingest/features/labels")
    return pd.concat(frames, axis=0)


def select_features(
    daily: pd.DataFrame,
    drop_redundant: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """按预登记规则选特征。返回 (保留列, 剔除原因)。"""
    cols = [c for c in daily.columns if c.startswith("feat_")]
    dropped: dict[str, str] = {}
    for c in list(cols):
        if c.startswith(EXCLUDE_PREFIX):
            dropped[c] = "资金费类噪声"
            cols.remove(c)
    if drop_redundant:
        for c in list(cols):
            if c in REDUNDANT_FEATURES:
                dropped[c] = "镜像/高度冗余"
                cols.remove(c)
    # 覆盖率：该标的有非 NaN 值就算覆盖
    cover = daily.groupby("symbol")[cols].count() > 0
    n_symbols = len(cover)
    for c in list(cols):
        ratio = float(cover[c].mean()) if n_symbols else 0.0
        if ratio < COVERAGE_MIN:
            dropped[c] = f"标的覆盖率 {ratio:.0%} < {COVERAGE_MIN:.0%}"
            cols.remove(c)
    return cols, dropped


def add_relevance(df: pd.DataFrame, label_col: str = LABEL_COL) -> pd.DataFrame:
    """组内 label 分位 → 整数等级 0..N-1。只在同一天截面内排序，不跨日。

    标签为 NaN 的行保留为 NaN（后续随标签一起 drop），不参与排序。
    """
    out = df.copy()
    rel = pd.Series(np.nan, index=out.index, dtype=float)
    valid = out[label_col].notna()
    if valid.any():
        ranked = out.loc[valid].groupby("date", sort=False)[label_col].rank(
            method="first", pct=True
        )
        rel.loc[valid] = np.minimum(np.floor(ranked * N_LEVELS), N_LEVELS - 1)
    out["relevance"] = rel
    return out


# --------------------------------------------------------------------------
# 切分
# --------------------------------------------------------------------------


def make_date_folds(dates: list[pd.Timestamp], cfg: RankConfig) -> list[tuple]:
    """按交易日滚动切分，返回 (train_dates, valid_dates)。

    embargo 的实现方式：验证段起始日不早于「训练段最后一天 + embargo 天」，
    因为标签是 T+1..T+1 转 1 天窗口，训练段末日的前向收益要到次日才结束。
    """
    idx = 0
    folds = []
    while True:
        train_end = idx + cfg.train_days
        valid_start = train_end + cfg.embargo_days
        valid_end = valid_start + cfg.valid_days
        if valid_end > len(dates):
            break
        folds.append((
            dates[idx:train_end],
            dates[valid_start:valid_end],
        ))
        idx += cfg.step_days
    return folds


# --------------------------------------------------------------------------
# 模型
# --------------------------------------------------------------------------


def build_model(name: str, seed: int, alpha: float = 1.0) -> object:
    """排序模型。ridge 用于低维输入：线性、可解释、不会像 GBDT 那样记住噪声。"""
    if name == "ridge":
        from sklearn.linear_model import Ridge
        return Ridge(alpha=alpha)
    if name == "lightgbm":
        import lightgbm as lgb

        return lgb.LGBMRanker(
            n_estimators=300,
            learning_rate=0.03,
            num_leaves=15,
            min_child_samples=50,
            subsample=0.8,
            subsample_freq=1,
            colsample_bytree=0.8,
            lambdarank_truncation_level=10,
            random_state=seed,
            deterministic=True,
            force_row_wise=True,
            n_jobs=1,
            verbose=-1,
        )
    raise ValueError(f"未知模型 {name!r}，可选：ridge / lightgbm")


# --------------------------------------------------------------------------
# 评价
# --------------------------------------------------------------------------


def daily_cross_section_ic(
    df: pd.DataFrame,
    pred_col: str,
    label_col: str = LABEL_COL,
    min_symbols: int = MIN_SYMBOLS_PER_DAY,
) -> pd.Series:
    """逐日截面 Spearman IC。有效标的不足的截面丢弃，秩全同的截面记 NaN。"""
    data = df.dropna(subset=[pred_col, label_col])
    if data.empty:
        return pd.Series(dtype=float)

    def _ic(g: pd.DataFrame) -> float:
        if len(g) < min_symbols:
            return np.nan
        a, b = g[pred_col], g[label_col]
        if a.nunique() < 2 or b.nunique() < 2:
            return np.nan
        return float(a.corr(b, method="spearman"))

    return data.groupby("date", sort=True).apply(_ic).dropna()


def ic_summary(ic: pd.Series) -> dict:
    if ic.empty:
        return {"n_days": 0, "ic_mean": float("nan"), "ic_ir": float("nan"),
                "ic_positive_ratio": float("nan")}
    std = float(ic.std(ddof=1)) if len(ic) >= 2 else float("nan")
    return {
        "n_days": int(len(ic)),
        "ic_mean": float(ic.mean()),
        "ic_ir": float(ic.mean() / std) if np.isfinite(std) and std > 0 else float("nan"),
        "ic_positive_ratio": float((ic > 0).mean()),
    }


def _git_rev() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5, check=False)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def _fit_predict(
    train: pd.DataFrame,
    valid: pd.DataFrame,
    feature_cols: list[str],
    model_name: str,
    seed: int,
    alpha: float,
) -> tuple[np.ndarray, np.ndarray, object]:
    """在 train 上拟合，返回 (valid 预测, train 预测, 模型)。

    两条分支的预处理差异必须封在这里，否则 run_rank 与确认段评估会用不同口径：
    - ridge：中位数填充 + 标准化（参数只从 train 估计）+ 组内 pct rank 目标；
    - lightgbm：原生处理 NaN，用整数 relevance 目标。
    """
    if model_name == "ridge":
        from sklearn.preprocessing import StandardScaler

        y_tr = train.groupby("date", sort=False)[LABEL_COL].rank(pct=True).to_numpy()
        fill = train.loc[:, feature_cols].median()
        scaler = StandardScaler()
        X_tr = scaler.fit_transform(train.loc[:, feature_cols].fillna(fill))
        X_va = scaler.transform(valid.loc[:, feature_cols].fillna(fill))
        model = build_model("ridge", seed, alpha)
        model.fit(X_tr, y_tr)
        return model.predict(X_va), model.predict(X_tr), model

    y_tr = train["relevance"].to_numpy(dtype=int)
    group_tr = train.groupby("date", sort=False).size().to_numpy()
    X_tr = train.loc[:, feature_cols].to_numpy(dtype=float)
    model = build_model("lightgbm", seed)
    model.fit(X_tr, y_tr, group=group_tr)
    return (
        model.predict(valid.loc[:, feature_cols].to_numpy(dtype=float)),
        model.predict(X_tr),
        model,
    )


def evaluate_holdout(
    daily: pd.DataFrame,
    feature_cols: list[str],
    train_dates: list,
    holdout_dates: list,
    model_name: str,
    seed: int,
    alpha: float,
) -> dict | None:
    """用可评估段全部数据训练一次，在确认段上评估。

    确认段在整个项目里只被打开这一次 —— 它存在的意义就是提供一次
    「没有参与任何选择」的独立读数，反复看就失去意义了。
    """
    train = daily[daily["date"].isin(train_dates)].dropna(subset=[LABEL_COL])
    hold = daily[daily["date"].isin(holdout_dates)].dropna(subset=[LABEL_COL])
    if train.empty or hold.empty:
        return None
    hold = hold.copy()
    hold_pred, _, _ = _fit_predict(train, hold, feature_cols, model_name, seed, alpha)
    hold["pred"] = hold_pred
    return {
        "n_days": int(len(holdout_dates)),
        "train_days": int(len(train_dates)),
        "model": ic_summary(daily_cross_section_ic(hold, "pred")),
        "baseline": ic_summary(daily_cross_section_ic(hold, "feat_lowvol_20")),
    }


def run_rank(
    daily: pd.DataFrame,
    feature_cols: list[str],
    cfg: RankConfig,
    seed: int = 42,
    model_name: str = "lightgbm",
    alpha: float = 1.0,
    thresholds: Thresholds | None = None,
) -> tuple[dict, pd.DataFrame]:
    all_dates = sorted(daily["date"].unique())
    n_hold = int(len(all_dates) * cfg.holdout_frac)
    if n_hold:
        cut = len(all_dates) - n_hold
        # 可评估段与确认段之间再隔 embargo，否则训练段末日的标签会伸进确认段
        eval_dates = all_dates[: cut - cfg.embargo_days]
        holdout_dates = all_dates[cut:]
    else:
        eval_dates, holdout_dates = all_dates, []
    folds = make_date_folds(eval_dates, cfg)
    if not folds:
        raise ValueError(f"交易日 {len(eval_dates)} 不足以形成一折")

    oos_parts: list[pd.DataFrame] = []
    train_parts: list[pd.DataFrame] = []
    fold_rows: list[dict] = []
    importances: list[pd.Series] = []

    for k, (train_dates, valid_dates) in enumerate(folds):
        train = daily[daily["date"].isin(train_dates)].sort_values(["date", "symbol"])
        valid = daily[daily["date"].isin(valid_dates)].sort_values(["date", "symbol"])
        # 只丢标签缺失：特征缺失交给模型自己处理（LightGBM 原生支持，Ridge 用中位数填）
        train = train.dropna(subset=[LABEL_COL])
        valid = valid.dropna(subset=[LABEL_COL])
        if train.empty or valid.empty:
            continue

        valid_pred, train_pred, model = _fit_predict(
            train, valid, feature_cols, model_name, seed, alpha
        )

        valid = valid.copy()
        valid["pred"] = valid_pred
        # 对照列必须跟着验证段一起带出来，否则基线无法在同一样本上复算
        keep_oos = ["date", "symbol", LABEL_COL, "pred"]
        if "feat_lowvol_20" in valid.columns:
            keep_oos.append("feat_lowvol_20")
        oos_parts.append(valid.loc[:, keep_oos])

        train = train.copy()
        train["pred"] = train_pred
        train_parts.append(train.loc[:, ["date", "symbol", LABEL_COL, "pred"]])

        fold_ic = daily_cross_section_ic(valid, "pred")
        fold_rows.append({
            "fold": k,
            "train_start": str(train_dates[0].date()),
            "train_end": str(train_dates[-1].date()),
            "valid_start": str(valid_dates[0].date()),
            "valid_end": str(valid_dates[-1].date()),
            "valid_ic_mean": float(fold_ic.mean()) if len(fold_ic) else float("nan"),
            "n_valid_days": int(len(fold_ic)),
        })
        if hasattr(model, "feature_importances_"):
            imp_vals = np.asarray(model.feature_importances_, dtype=float)
        elif hasattr(model, "coef_"):
            imp_vals = np.abs(np.asarray(model.coef_, dtype=float))
        else:
            imp_vals = np.zeros(len(feature_cols))
        importances.append(pd.Series(imp_vals, index=feature_cols))

    if not oos_parts:
        raise RuntimeError("所有折都为空，检查特征覆盖率与标签缺失")

    oos = pd.concat(oos_parts, ignore_index=True)
    oos_train = pd.concat(train_parts, ignore_index=True)

    model_stats = ic_summary(daily_cross_section_ic(oos, "pred"))
    train_stats = ic_summary(daily_cross_section_ic(oos_train, "pred"))
    baseline = ic_summary(daily_cross_section_ic(oos, "feat_lowvol_20"))

    imp = pd.concat(importances, axis=1).mean(axis=1).sort_values(ascending=False)
    top_features = {str(k): float(v) for k, v in imp.head(10).items()}

    th = thresholds or load_thresholds(None)
    passed = (
        np.isfinite(model_stats["ic_mean"]) and np.isfinite(model_stats["ic_ir"])
        and np.isfinite(model_stats["ic_positive_ratio"])
        and model_stats["ic_mean"] > th.ic_min
        and model_stats["ic_ir"] > th.ir_min
        and model_stats["ic_positive_ratio"] > th.pos_min
    )

    holdout_eval = None
    if holdout_dates:
        holdout_eval = evaluate_holdout(
            daily, feature_cols, eval_dates, holdout_dates, model_name, seed, alpha
        )

    report = {
        "git_rev": _git_rev(),
        "model": model_name,
        "alpha": alpha if model_name == "ridge" else None,
        "label_col": LABEL_COL,
        "n_symbols": int(daily["symbol"].nunique()),
        "n_dates": int(len(eval_dates)),
        "date_start": str(eval_dates[0].date()),
        "date_end": str(eval_dates[-1].date()),
        "holdout": {
            "n_days": len(holdout_dates),
            "start": str(holdout_dates[0].date()) if holdout_dates else None,
            "end": str(holdout_dates[-1].date()) if holdout_dates else None,
            "note": "确认段不参与训练与评估，留给下一轮独立验证",
        },
        "n_rows": int(len(daily)),
        "n_folds": len(folds),
        "cfg": asdict(cfg),
        "feature_cols": feature_cols,
        "n_features": len(feature_cols),
        "model_oos": model_stats,
        "model_train": train_stats,
        "baseline_lowvol_oos": baseline,
        "overfit_gap": train_stats["ic_mean"] - model_stats["ic_mean"],
        "top_features": top_features,
        "holdout_eval": holdout_eval,
        "thresholds": {
            "ic_min": th.ic_min,
            "ir_min": th.ir_min,
            "pos_min": th.pos_min,
            "source": th.source,
        },
        "passed": bool(passed),
        "folds": fold_rows,
    }
    return report, oos


def main() -> int:
    parser = argparse.ArgumentParser(description="截面排序训练（LambdaRank / Ridge）")
    parser.add_argument("--freq", default="1h")
    parser.add_argument("--model", default="lightgbm", choices=("lightgbm", "ridge"))
    parser.add_argument("--alpha", type=float, default=1.0)
    parser.add_argument("--drop-redundant", action="store_true",
                        help="剔掉镜像/高度冗余特征（见 REDUNDANT_FEATURES）")
    parser.add_argument("--holdout-frac", type=float, default=0.0,
                        help="尾部留出的确认段比例，不参与训练与评估")
    parser.add_argument("--prereg", type=Path, default=None,
                        help="预登记 JSON；缺省用 research.py 红线 8 的默认门槛")
    parser.add_argument("--train-days", type=int, default=500)
    parser.add_argument("--valid-days", type=int, default=60)
    parser.add_argument("--step-days", type=int, default=60)
    parser.add_argument("--embargo-days", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--symbols", nargs="+", default=None,
                        help="缺省则读 config.universe.symbols")
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    parser.add_argument("--tag", default="")
    args = parser.parse_args()

    symbols = args.symbols
    if symbols is None:
        cfg_path = Path("config/config.yaml")
        text = cfg_path.read_text(encoding="utf-8")
        # 只解析 universe.symbols 段，避免为一行配置引入 yaml 依赖
        symbols, in_block = [], False
        for line in text.splitlines():
            if line.strip().startswith("symbols:"):
                in_block = True
                continue
            if in_block:
                s = line.strip()
                if s.startswith("- "):
                    symbols.append(s[2:].strip().strip('"'))
                elif s and not s.startswith("#"):
                    break
    symbols = list(dict.fromkeys(symbols))
    if len(symbols) < MIN_SYMBOLS_PER_DAY:
        raise ValueError(f"标的数 {len(symbols)} 少于门槛 {MIN_SYMBOLS_PER_DAY}")

    cfg = RankConfig(args.train_days, args.valid_days, args.step_days,
                     args.embargo_days, args.holdout_frac)
    # 门槛先加载：预登记写坏了要立刻失败，而不是跑完一分钟数据加载才报错
    th = load_thresholds(args.prereg)
    print(f"[rank] 判定门槛：{th.describe()}")
    print(f"[rank] {len(symbols)} 个标的，模型={args.model}，加载中…")
    daily = load_panel(symbols, args.processed_dir, args.freq)
    feature_cols, dropped = select_features(daily, drop_redundant=args.drop_redundant)
    if not feature_cols:
        raise RuntimeError("没有可用特征")
    print(f"[rank] 行数 {len(daily)}，保留特征 {len(feature_cols)}，剔除 {len(dropped)}：{dropped}")
    daily = add_relevance(daily)

    report, oos = run_rank(daily, feature_cols, cfg, args.seed, args.model, args.alpha,
                           thresholds=th)
    report["dropped_features"] = dropped

    args.experiments_dir.mkdir(parents=True, exist_ok=True)
    stem = f"rank_{args.model}_{args.freq}{args.tag}"
    (args.experiments_dir / f"{stem}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    oos.to_parquet(args.experiments_dir / f"{stem}_oos.parquet", index=False)

    m, b, t = report["model_oos"], report["baseline_lowvol_oos"], report["model_train"]
    h = report["holdout"]
    he = report.get("holdout_eval")
    holdout_line = (
        f"  确认段({he['n_days']}天): 模型 IC={he['model']['ic_mean']:+.4f} "
        f"IR={he['model']['ic_ir']:+.2f} 正比例={he['model']['ic_positive_ratio']:.1%} | "
        f"基线 IC={he['baseline']['ic_mean']:+.4f} IR={he['baseline']['ic_ir']:+.2f}\n"
        if he else f"  确认段留出 : {h['n_days']} 天，本轮未评估\n"
    )
    print(
        f"\n[rank] model={args.model} folds={report['n_folds']} dates={report['n_dates']} "
        f"symbols={report['n_symbols']} features={report['n_features']}\n"
        + holdout_line
        + f"  模型样本外 : IC={m['ic_mean']:+.4f} IR={m['ic_ir']:+.2f} "
        f"正比例={m['ic_positive_ratio']:.1%} days={m['n_days']}\n"
        f"  模型训练段 : IC={t['ic_mean']:+.4f} IR={t['ic_ir']:+.2f} "
        f"(过拟合差 {report['overfit_gap']:+.4f})\n"
        f"  单因子基线 : IC={b['ic_mean']:+.4f} IR={b['ic_ir']:+.2f} "
        f"正比例={b['ic_positive_ratio']:.1%}\n"
        f"  判定: {'PASS' if report['passed'] else 'FAIL'}（{th.describe()}）\n"
        f"  -> {args.experiments_dir / (stem + '.json')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
