"""regime.py — 市场状态层（SUPER 牛市 / SUPER 熊市 / 常态）。

三层架构里的第 1 层：
    模型 B（本文件）：用价格判断当前处于哪种市场状态
    模型 A（research.py / train.py）：截面因子选标的
    出场规则：牛市/熊市用「峰值回撤 N%」离场，常态用 ATR 止损

为什么不把 LLM 放在决策主链上：新闻只有 2026-11-23 起的 13.7 天，
覆盖不了一个 regime 周期，无法回测。LLM 只做在线否决/降级（regime_gate.py），
主链必须由可回测的价格模型驱动，否则整个系统的历史表现无法归因。

红线（agents.md §5）：
- §5.7 时间切分，walk-forward + embargo >= 标签跨度（720 根）；
- 标签是未来 H 根收益的方向，特征只用到 T 及之前；
- §5.11 落盘区间、参数、代码版本、指标。
"""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
import pandas as pd

from src.features import atr

BULL, NEUTRAL, BEAR = 1.0, 0.0, -1.0


@dataclass(frozen=True)
class RegimeConfig:
    """市场状态层配置。窗口单位是根，默认按 1h 设计。"""

    horizon_bars: int = 720          # 30 天：标签的观察窗口
    up_threshold: float = 0.15       # 未来 30 天 > +15% → SUPER 牛市
    down_threshold: float = 0.15     # 未来 30 天 < -15% → SUPER 熊市
    train_bars: int = 8760           # 1 年
    valid_bars: int = 1440           # 60 天
    step_bars: int = 1440
    embargo_bars: int = 720          # 必须 >= horizon_bars

    def __post_init__(self) -> None:
        if self.horizon_bars < 1:
            raise ValueError("horizon_bars 必须 >= 1")
        if not 0 < self.up_threshold < 1 or not 0 < self.down_threshold < 1:
            raise ValueError("阈值必须落在 (0, 1)")
        if self.embargo_bars < self.horizon_bars:
            raise ValueError(
                f"embargo_bars={self.embargo_bars} < horizon_bars={self.horizon_bars}，"
                "训练标签会伸进验证段"
            )


# --------------------------------------------------------------------------
# 标签与特征
# --------------------------------------------------------------------------


def regime_labels(
    close: pd.Series,
    horizon: int,
    up: float,
    down: float,
) -> pd.DataFrame:
    """未来 horizon 根收益 → 三态标签。

    用未来收益作标签是允许的（标签本来就是未知的未来），关键是特征不能用未来。
    最后 horizon 行没有完整未来 → 标签为 NaN，不回填。
    """
    fwd = close.shift(-horizon) / close - 1.0
    label = pd.Series(np.where(fwd > up, BULL, np.where(fwd < -down, BEAR, NEUTRAL)),
                      index=close.index, dtype=float)
    label[fwd.isna()] = np.nan
    return pd.DataFrame({"reg_label": label, "reg_fwd_ret": fwd}, index=close.index)


def regime_features(df: pd.DataFrame) -> pd.DataFrame:
    """市场级特征：只描述「现在这个市场长什么样」，不含任何标的个体信息。

    全部为含 T 的回看窗口；均线/分位/回撤都不跨越 T。
    """
    close = df["close"]
    out = pd.DataFrame(index=df.index)

    for bars, name in ((720, "30d"), (2160, "90d")):
        out[f"feat_reg_ret_{name}"] = close / close.shift(bars) - 1.0
        ma = close.rolling(bars, min_periods=bars).mean()
        out[f"feat_reg_ma_gap_{name}"] = close / ma - 1.0

    # 波动状态：当前 ATR% 在过去 30 天里的分位（0=最平静，1=最剧烈）
    if {"high", "low"}.issubset(df.columns):
        a = atr(df["high"], df["low"], close, 14)
        out["feat_reg_atr_pct"] = a / close
        out["feat_reg_atr_pctile_30d"] = (a / close).rolling(720, min_periods=720).rank(pct=True)
        # 距历史高点回撤：刻画「已经跌了多少」，是全市场级别的风险偏好度量
        out["feat_reg_dd_from_ath"] = close / close.cummax() - 1.0

    if "volume" in df.columns and {"high", "low"}.issubset(df.columns):
        up_mask = close >= df["open"] if "open" in df.columns else close.diff() >= 0
        vol = df["volume"]
        up_vol = vol.where(up_mask, 0.0).rolling(20, min_periods=20).sum()
        all_vol = vol.rolling(20, min_periods=20).sum()
        out["feat_reg_up_vol_ratio"] = up_vol / all_vol.replace(0.0, np.nan)

    # 拥挤度：资金费率与基差是现成的 PIT 列，直接复用，不重算
    for col in ("feat_fund_mean_24h", "feat_basis"):
        if col in df.columns:
            out[f"feat_reg_{col[5:]}"] = df[col]
    return out


def build_dataset(
    df: pd.DataFrame,
    cfg: RegimeConfig,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """返回 (特征, 标签) 两段，行对齐并已去掉标签为 NaN 的尾部。

    额外丢掉最长窗口（90 天）仍为 NaN 的早期行：这些行没有完整回看，
    留着只会让 LightGBM 在缺失值上学到「早期样本」这个伪信号。
    """
    feats = regime_features(df)
    labels = regime_labels(df["close"], cfg.horizon_bars, cfg.up_threshold, cfg.down_threshold)
    guard = "feat_reg_ret_90d"
    subset = ["reg_label"] + ([guard] if guard in feats.columns else [])
    data = feats.join(labels).dropna(subset=subset)
    return data.loc[:, feats.columns], data.loc[:, ["reg_label", "reg_fwd_ret"]]


# --------------------------------------------------------------------------
# 模型
# --------------------------------------------------------------------------


def build_model(seed: int) -> object:
    """三分类 LightGBM。样本比截面层少，树浅、正则强、类别不平衡交给 class_weight。"""
    import lightgbm as lgb

    return lgb.LGBMClassifier(
        n_estimators=300,
        learning_rate=0.03,
        num_leaves=7,
        max_depth=3,
        min_child_samples=120,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=0.8,
        reg_lambda=1.0,
        class_weight="balanced",
        random_state=seed,
        deterministic=True,
        force_row_wise=True,
        n_jobs=1,
        verbose=-1,
    )


def _folds(n: int, cfg: RegimeConfig) -> list[tuple[int, int, int, int]]:
    """滚动折：训练窗口前移，验证窗口永远在训练窗口之后并隔开 embargo。"""
    out: list[tuple[int, int, int, int]] = []
    start = 0
    while True:
        train_end = start + cfg.train_bars
        valid_start = train_end + cfg.embargo_bars
        valid_end = valid_start + cfg.valid_bars
        if valid_end > n:
            break
        out.append((start, train_end, valid_start, valid_end))
        start += cfg.step_bars
    return out


# --------------------------------------------------------------------------
# 回放：regime 驱动的持仓与峰值回撤离场
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayResult:
    n_trades: int
    win_rate: float
    avg_hold_bars: float
    total_return: float
    sharpe: float
    max_drawdown: float
    exposure: float
    long_trades: int
    short_trades: int
    avg_trade_ret: float


def replay_trailing(
    close: pd.Series,
    regime: pd.Series,
    trail_pct: float,
    cost_bps: float = 5.0,
) -> tuple[ReplayResult, pd.DataFrame]:
    """按 regime 持仓，牛市/熊市用「峰值回撤 trail_pct」离场，常态空仓。

    规则（与 poi 的口径一致）：
    - regime = 牛市且空仓 → 本根收盘进场做多；
    - regime = 熊市且空仓 → 本根收盘进场做空；
    - 持多时跟踪 close 的峰值，收盘价跌破峰值 ×(1−trail_pct) → 平仓；
      持空时跟踪谷值，收盘价反弹超过谷值 ×(1+trail_pct) → 平仓；
    - regime 翻转到反向 → 平仓并反手；翻到中性 → 平仓且不再进新仓；
    - 峰值只用 close 更新（不用 high/low），避免插针触发，代价是离场略滞后、偏保守；
    - 成本按单边 cost_bps 在开仓根和平仓根各扣一次，持仓期间按收盘价逐根结算。
    """
    if not 0 < trail_pct < 1:
        raise ValueError("trail_pct 必须落在 (0, 1)")
    px = close.to_numpy(dtype=float)
    reg = regime.reindex(close.index).to_numpy(dtype=float)
    n = len(px)
    if n < 3:
        raise ValueError("样本不足")

    pos = np.zeros(n, dtype=float)
    equity = np.ones(n, dtype=float)
    trades: list[dict] = []

    cur = 0.0
    cur_entry = np.nan
    entry_i = -1
    peak = np.nan
    trough = np.nan
    fee = cost_bps / 1e4

    def close_trade(i: int, reason: str) -> None:
        nonlocal cur, cur_entry, entry_i, peak, trough
        gross = cur * (px[i] / cur_entry - 1.0)
        trades.append({
            "side": cur, "entry": cur_entry, "exit": px[i],
            "bars": i - entry_i, "gross": gross,
            "net": gross - 2.0 * fee, "reason": reason,
        })
        equity[i] *= 1.0 - fee          # 平仓一侧的成本
        cur, cur_entry, entry_i = 0.0, np.nan, -1
        peak = trough = np.nan

    for i in range(1, n):
        equity[i] = equity[i - 1] * (1.0 + cur * (px[i] / px[i - 1] - 1.0))

        if cur != 0.0:
            if cur > 0:
                peak = max(peak, px[i])
                hit = px[i] <= peak * (1.0 - trail_pct)
                flip = reg[i] == BEAR
            else:
                trough = min(trough, px[i])
                hit = px[i] >= trough * (1.0 + trail_pct)
                flip = reg[i] == BULL
            if hit:
                close_trade(i, "trail")
            elif reg[i] == NEUTRAL:
                close_trade(i, "neutral")
            elif flip:
                close_trade(i, "flip")

        if cur == 0.0 and reg[i] in (BULL, BEAR):
            cur = 1.0 if reg[i] == BULL else -1.0
            cur_entry = px[i]
            entry_i = i
            peak = trough = cur_entry
            equity[i] *= 1.0 - fee      # 开仓一侧的成本

        pos[i] = cur

    details = pd.DataFrame(
        {"close": px, "regime": reg, "pos": pos, "equity": equity}, index=close.index
    )
    if not trades:
        return ReplayResult(0, float("nan"), float("nan"), 0.0, float("nan"), 0.0, 0.0, 0, 0, float("nan")), details

    tr = pd.DataFrame(trades)
    bar_ret = pd.Series(equity, index=close.index).pct_change().fillna(0.0)
    std = float(bar_ret.std(ddof=1))
    bars_per_year = 365.0 * 24.0
    result = ReplayResult(
        n_trades=int(len(tr)),
        win_rate=float((tr["net"] > 0).mean()),
        avg_hold_bars=float(tr["bars"].median()),
        total_return=float(equity[-1] - 1.0),
        sharpe=float(bar_ret.mean() / std * np.sqrt(bars_per_year)) if std > 0 else float("nan"),
        max_drawdown=float((equity / np.maximum.accumulate(equity) - 1.0).min()),
        exposure=float((pos != 0).mean()),
        long_trades=int((tr["side"] > 0).sum()),
        short_trades=int((tr["side"] < 0).sum()),
        avg_trade_ret=float(tr["net"].mean()),
    )
    return result, details


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RegimeReport:
    symbol: str
    freq: str
    git_rev: str
    data_start: str
    data_end: str
    n_rows: int
    n_folds: int
    cfg: dict
    feature_cols: tuple[str, ...]
    class_ratio: dict
    accuracy: float
    confusion: list
    per_class_recall: dict
    coverage: float
    replay: dict
    replay_sensitivity: dict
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


def run_regime(
    df: pd.DataFrame,
    symbol: str,
    freq: str,
    cfg: RegimeConfig,
    seed: int = 42,
    trail_pct: float = 0.02,
    sensitivity: tuple[float, ...] = (0.03, 0.05),
    cost_bps: float = 5.0,
) -> tuple[RegimeReport, pd.DataFrame]:
    feats, labels = build_dataset(df, cfg)
    X = feats.to_numpy(dtype=float)
    y = labels["reg_label"].to_numpy(dtype=float)
    idx = feats.index

    folds = _folds(len(X), cfg)
    if not folds:
        raise ValueError(
            f"样本 {len(X)} 不足以形成一折（需 >= "
            f"{cfg.train_bars + cfg.embargo_bars + cfg.valid_bars}）"
        )

    pred_label = np.full(len(X), np.nan)
    proba = np.full((len(X), 3), np.nan)
    fold_rows: list[dict] = []
    classes = np.array([BEAR, NEUTRAL, BULL])

    for k, (ts, te, vs, ve) in enumerate(folds):
        model = build_model(seed)
        model.fit(X[ts:te], y[ts:te])
        p = np.asarray(model.predict_proba(X[vs:ve]), dtype=float)
        # 某折训练段可能缺某一类（例如 2023 年几乎没有 SUPER 熊样本），
        # 此时 predict_proba 只有 2 列；按 model.classes_ 动态摊回固定 3 类，缺的记 0。
        p_full = np.zeros((p.shape[0], 3), dtype=float)
        for j, c in enumerate(model.classes_):
            p_full[:, int(np.flatnonzero(classes == c)[0])] = p[:, j]
        p = p_full
        proba[vs:ve] = p
        pred_label[vs:ve] = classes[np.argmax(p, axis=1)]
        acc = float((pred_label[vs:ve] == y[vs:ve]).mean())
        fold_rows.append({
            "fold": k, "train_start": str(idx[ts]), "valid_start": str(idx[vs]),
            "valid_end": str(idx[ve - 1]), "accuracy": acc,
        })

    mask = np.isfinite(pred_label)
    oos = pd.DataFrame(
        {"pred": pred_label[mask], "p_bear": proba[mask, 0], "p_neutral": proba[mask, 1],
         "p_bull": proba[mask, 2], "truth": y[mask]},
        index=idx[mask],
    )

    accuracy = float((oos["pred"] == oos["truth"]).mean())
    names = {BULL: "bull", NEUTRAL: "neutral", BEAR: "bear"}
    cls_order = ["bull", "neutral", "bear"]
    confusion = pd.crosstab(
        oos["truth"].map(names), oos["pred"].map(names),
    ).reindex(index=cls_order, columns=cls_order, fill_value=0)
    # 每类召回 = 该真实类别里被正确判出的比例；某类在样本外没出现过时记 NaN，不记 0
    recall: dict[str, float] = {}
    for cls in cls_order:
        row = confusion.loc[cls]
        total = float(row.sum())
        recall[cls] = float(row[cls] / total) if total > 0 else float("nan")

    close_oos = df.loc[oos.index, "close"]
    replay, _ = replay_trailing(close_oos, oos["pred"], trail_pct, cost_bps)
    sens = {}
    for t in sensitivity:
        r, _ = replay_trailing(close_oos, oos["pred"], t, cost_bps)
        sens[f"{t:.0%}"] = asdict(r)

    conf_records = confusion.reset_index()
    conf_records.columns = ["truth"] + list(conf_records.columns[1:])

    report = RegimeReport(
        symbol=symbol, freq=freq, git_rev=_git_rev(),
        data_start=str(idx[0]), data_end=str(idx[-1]),
        n_rows=len(X), n_folds=len(folds), cfg=asdict(cfg),
        feature_cols=tuple(feats.columns),
        class_ratio={str(k): float(v) for k, v in pd.Series(y).value_counts(normalize=True).items()},
        accuracy=accuracy,
        confusion=conf_records.to_dict("records"),
        per_class_recall=recall,
        coverage=float(mask.mean()),
        replay=asdict(replay),
        replay_sensitivity=sens,
        folds=tuple(fold_rows),
    )
    return report, oos


def main() -> int:
    parser = argparse.ArgumentParser(description="市场状态层：SUPER 牛市 / SUPER 熊市 / 常态")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--freq", default="1h")
    parser.add_argument("--horizon-bars", type=int, default=720)
    parser.add_argument("--up", type=float, default=0.15)
    parser.add_argument("--down", type=float, default=0.15)
    parser.add_argument("--train-bars", type=int, default=8760)
    parser.add_argument("--valid-bars", type=int, default=1440)
    parser.add_argument("--step-bars", type=int, default=1440)
    parser.add_argument("--embargo-bars", type=int, default=720)
    parser.add_argument("--trail-pct", type=float, default=0.02)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    parser.add_argument("--tag", default="")
    args = parser.parse_args()

    cfg = RegimeConfig(
        horizon_bars=args.horizon_bars, up_threshold=args.up, down_threshold=args.down,
        train_bars=args.train_bars, valid_bars=args.valid_bars,
        step_bars=args.step_bars, embargo_bars=args.embargo_bars,
    )
    path = args.processed_dir / args.freq / f"{args.symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"缺少 {path}")
    df = pd.read_parquet(path)
    report, oos = run_regime(df, args.symbol, args.freq, cfg, args.seed, args.trail_pct)

    args.experiments_dir.mkdir(parents=True, exist_ok=True)
    stem = f"regime_{args.symbol}_{args.freq}{args.tag}"
    (args.experiments_dir / f"{stem}.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    oos.to_parquet(args.experiments_dir / f"{stem}_oos.parquet")

    r = report.replay
    print(
        f"[{args.symbol}] folds={report.n_folds} rows={report.n_rows} coverage={report.coverage:.1%}\n"
        f"    三分类准确率={report.accuracy:.1%}  类别占比={report.class_ratio}\n"
        f"    回放(trail={args.trail_pct:.0%}): trades={r['n_trades']} "
        f"win={r['win_rate']:.1%} avg_hold={r['avg_hold_bars']:.0f}根 "
        f"total={r['total_return']:+.1%} sharpe={r['sharpe']:+.2f} mdd={r['max_drawdown']:.1%} "
        f"exposure={r['exposure']:.1%}\n"
        f"    敏感性: " + "  ".join(
            f"{k}->{v['total_return']:+.1%}/mdd{v['max_drawdown']:.0%}" for k, v in report.replay_sensitivity.items()
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
