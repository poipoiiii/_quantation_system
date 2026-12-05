"""research.py — 因子研究：IC / IR / 分层评估骨架。

两条评估路径：
- ts（单标的时序）：滚动窗口内 feature 与 label 的秩相关，逐标的出报告；
- cs（多标的截面）：同一时刻跨标的的秩相关，每截面至少 min_symbols 个有效标的，
  逐截面 IC 降频后算 IR —— 红线 8 要求的是这条路径。

红线（agents.md §5.8）门槛：IC > 0.03 且 IR > 0.5，IC 正负比例 > 55%
才允许进入组合；样本每截面至少 5 个有效标的。

纪律（agents.md §5.7）：train/valid/test 按时间先后切分，禁止随机切分。
"""

from __future__ import annotations

import argparse
import json
import sys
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


@dataclass(frozen=True)
class CrossSectionReport:
    """多标的截面 IC 评估结果。

    与单标的时序 IC（FactorReport）口径差异必须显式记录，否则两者无法比较：
    - IC 在每个截面（同一时刻的多个标的）内做 Spearman 秩相关；
    - 逐截面 IC 先按 ic_freq（默认 1D）聚合成低频 IC 序列，再算 IR。
      bar 级 IC 的噪声约为 1/sqrt(n_symbols-1)，直接用 bar 级 IR 会结构性低估，
      与红线 8 的 0.5 门槛不可比。
    """

    feature: str
    label: str
    ic_freq: str
    min_symbols: int
    n_symbols: int
    symbols: tuple[str, ...]
    alive_window: int
    n_cross_sections: int
    n_dropped_cross_sections: int
    n_periods: int
    ic_mean: float
    ic_ir: float
    ic_positive_ratio: float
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


def build_panel(frames: dict[str, pd.DataFrame], column: str) -> pd.DataFrame:
    """把多标的同名列按时间对齐成 time × symbol 面板，缺失保持 NaN 不插值。

    没有该列的标的直接不进入面板（截面里自然缺席），不影响其它标的。
    """
    series: dict[str, pd.Series] = {
        symbol: df[column] for symbol, df in frames.items() if column in df.columns
    }
    if not series:
        raise KeyError(f"没有任何标的含列 {column!r}")
    panel = pd.concat(series, axis=1, join="outer").sort_index()
    panel.index.name = "open_time_utc"
    return panel


ALIVE_WINDOW = 24  # 根；判定某标的在该截面是否真的在交易

# 红线 8 的门槛只在这里定义：CLI 默认值、run_cycle.py 判定都必须从这里 import，
# 禁止在别处再写一遍字面量，否则门槛会漂移。
DEFAULT_IC_MIN = 0.03
DEFAULT_IR_MIN = 0.5
DEFAULT_POS_RATIO_MIN = 0.55
DEFAULT_MIN_SYMBOLS = 5


def build_tradable_panel(
    volume_panel: pd.DataFrame,
    window: int = ALIVE_WINDOW,
) -> pd.DataFrame:
    """某标的在 T 是否在交易：过去 window 根内成交量之和 > 0。

    归档站对已退市标的仍按月产出恒定价格、零成交量的「僵尸」K 线（实测 WAVESUSDT
    2025-07 之后 12432 根收盘价全为 1.3355、成交量为 0）。这类标的进入截面只制造
    并列名次与零收益噪声，必须按红线 8 的「有效标的」剔除。
    判定只用 <= T 的成交量，不构成未来函数；不设成交额阈值，避免引入可调参数。
    """
    alive = volume_panel.rolling(window, min_periods=1).sum() > 0
    return alive.fillna(False)


def cross_sectional_ic(
    feature_panel: pd.DataFrame,
    label_panel: pd.DataFrame,
    min_symbols: int,
    tradable: pd.DataFrame | None = None,
) -> tuple[pd.Series, int]:
    """逐截面 Spearman IC。

    每个截面只使用 feature 与 label 同时有效、且（给定 tradable 时）确实在交易的标的；
    有效标的数 < min_symbols 的截面整段丢弃并返回计数（红线 8）。
    截面内秩序全相同（分母为 0）时 IC 记 NaN —— 无横截面信息，不伪造 0。
    """
    if min_symbols < 2:
        raise ValueError("min_symbols 必须 >= 2")
    common = [c for c in feature_panel.columns if c in set(label_panel.columns)]
    if len(common) < min_symbols:
        raise ValueError(f"共同标的仅 {len(common)} 个，少于门槛 {min_symbols}")

    f = feature_panel.loc[:, common]
    lab = label_panel.loc[:, common]
    valid = f.notna() & lab.notna()
    if tradable is not None:
        valid = valid & tradable.reindex_like(valid).fillna(False).astype(bool)
    keep = valid.sum(axis=1) >= min_symbols
    n_dropped = int((~keep).sum())

    f = f.where(valid).loc[keep]
    lab = lab.where(valid).loc[keep]

    fr = f.rank(axis=1, method="average")
    lr = lab.rank(axis=1, method="average")
    df_ = fr.sub(fr.mean(axis=1), axis=0)
    dl_ = lr.sub(lr.mean(axis=1), axis=0)
    num = (df_ * dl_).sum(axis=1)
    den = np.sqrt((df_ ** 2).sum(axis=1) * (dl_ ** 2).sum(axis=1))
    return (num / den.replace(0.0, np.nan)).rename("ic"), n_dropped


def aggregate_ic(ic: pd.Series, ic_freq: str) -> pd.Series:
    """逐截面 IC → 低频 IC 序列（默认按日取均值）。

    bar 级 IC 噪声约 1/sqrt(n_symbols-1)，直接算 IR 会结构性低估，
    与红线 8 的 IR > 0.5 不可比；降频到日频后量纲才与时段 IC 接近。
    """
    ic = ic.dropna()
    if ic.empty:
        return ic
    if not isinstance(ic.index, pd.DatetimeIndex):
        raise TypeError("截面 IC 序列的索引必须是 DatetimeIndex")
    return ic.resample(ic_freq).mean().dropna()


def evaluate_cross_section(
    feature: str,
    ic_raw: pd.Series,
    ic_freq: str,
    min_symbols: int,
    symbols: tuple[str, ...],
    n_dropped: int,
    thresholds: dict[str, float],
    alive_window: int = ALIVE_WINDOW,
) -> CrossSectionReport:
    """降频后按 agents.md §5.8 门槛评估，符号保持不变（负 IC 不自动取反）。"""
    ic = aggregate_ic(ic_raw, ic_freq)
    ic_mean = float(ic.mean()) if len(ic) else float("nan")
    ic_ir = information_ratio(ic)
    pos_ratio = float((ic > 0).mean()) if len(ic) else float("nan")
    passed = (
        np.isfinite(ic_mean) and np.isfinite(ic_ir) and np.isfinite(pos_ratio)
        and ic_mean > thresholds["ic_min"]
        and ic_ir > thresholds["ir_min"]
        and pos_ratio > thresholds["ic_positive_ratio_min"]
    )
    return CrossSectionReport(
        feature=feature,
        label=str(ic_raw.name or "ic"),
        ic_freq=ic_freq,
        min_symbols=min_symbols,
        n_symbols=len(symbols),
        symbols=symbols,
        alive_window=alive_window,
        n_cross_sections=int(ic_raw.notna().sum()),
        n_dropped_cross_sections=n_dropped,
        n_periods=int(len(ic)),
        ic_mean=ic_mean,
        ic_ir=ic_ir,
        ic_positive_ratio=pos_ratio,
        passed=bool(passed),
    )


def run_cross_section(
    symbols: list[str],
    freq: str,
    ic_freq: str,
    min_symbols: int,
    thresholds: dict[str, float],
    processed_dir: Path,
    experiments_dir: Path,
    label_col: str = "label_ret_24",
    start: str | None = None,
    end: str | None = None,
    tag: str = "",
    feature: str | None = None,
    out: Path | None = None,
) -> list[CrossSectionReport]:
    """多标的截面评估：time × symbol 面板 → 逐截面 IC → 降频 → 门槛。"""
    if len(symbols) < min_symbols:
        raise ValueError(f"标的数 {len(symbols)} 少于每截面门槛 {min_symbols}")

    frames: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = processed_dir / freq / f"{symbol}.parquet"
        if not path.exists():
            raise FileNotFoundError(f"缺少 {path}，先运行 ingest/features/labels")
        df = pd.read_parquet(path)
        if start or end:
            if not isinstance(df.index, pd.DatetimeIndex):
                raise TypeError("按日期过滤要求 DatetimeIndex")
            if start:
                df = df.loc[df.index >= pd.Timestamp(start, tz="UTC")]
            if end:
                df = df.loc[df.index < pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)]
            if df.empty:
                raise ValueError(f"[{symbol}] 区间 {start} ~ {end} 内无数据")
        if label_col not in df.columns:
            raise KeyError(f"[{symbol}] 缺少标签列 {label_col}，先运行 src/labels.py")
        # 只留标签、特征与成交量列：几十个标的的面板同时驻留内存，OHLC 没有用处
        keep = [c for c in df.columns if c.startswith("feat_") or c in (label_col, "volume")]
        frames[symbol] = df.loc[:, keep]

    label_panel = build_panel(frames, label_col)
    tradable = None
    if all("volume" in df.columns for df in frames.values()):
        tradable = build_tradable_panel(build_panel(frames, "volume"))
    # 截面因子只需在足够多的标的上存在即可参与（逐截面再按有效标的数过滤）；
    # 只在个别标的上有的因子（如仅 BTC 的新闻特征）必须排除，否则就是用少标的凑数。
    counts: dict[str, int] = {}
    for df in frames.values():
        for col in df.columns:
            if col.startswith("feat_"):
                counts[col] = counts.get(col, 0) + 1
    feature_cols = sorted(c for c, n in counts.items() if n >= min_symbols)
    excluded = sorted(c for c, n in counts.items() if n < min_symbols)
    if excluded:
        print(f"[CS] 覆盖标的不足 {min_symbols} 个，跳过 {len(excluded)} 个因子：{excluded}", file=sys.stderr)
    if feature is not None:
        if feature not in counts:
            raise KeyError(f"数据中不存在因子 {feature!r}")
        if feature not in feature_cols:
            raise ValueError(f"因子 {feature!r} 覆盖标的不足 {min_symbols} 个，无法做截面")
        feature_cols = [feature]
    if not feature_cols:
        raise ValueError("没有覆盖足够标的的 feat_* 列")

    reports: list[CrossSectionReport] = []
    for feat in feature_cols:
        feature_panel = build_panel(frames, feat)
        ic, n_dropped = cross_sectional_ic(feature_panel, label_panel, min_symbols, tradable)
        ic = ic.rename(label_col)
        reports.append(evaluate_cross_section(
            feature=feat, ic_raw=ic, ic_freq=ic_freq, min_symbols=min_symbols,
            symbols=tuple(feature_panel.columns), n_dropped=n_dropped,
            thresholds=thresholds,
            alive_window=ALIVE_WINDOW if tradable is not None else 0,
        ))

    experiments_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{tag}" if tag else ""
    out = out or experiments_dir / f"research_cs_{freq}{suffix}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return reports


def run(
    symbol: str,
    freq: str,
    ic_window: int,
    thresholds: dict[str, float],
    processed_dir: Path,
    experiments_dir: Path,
    start: str | None = None,
    end: str | None = None,
    tag: str = "",
) -> list[FactorReport]:
    """读含特征与标签的 Parquet，逐因子评估并落盘实验记录。

    start/end 用于把评估限制在指定日期段（含首尾），用于预登记假设的样本外确认；
    特征本身在窗口起点仍会用更早的历史，这是合法的回看，不是泄漏。
    """
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py + features.py + labels.py 生成 {path}")
    df = pd.read_parquet(path)

    if start or end:
        if not isinstance(df.index, pd.DatetimeIndex):
            raise TypeError("按日期过滤要求 DatetimeIndex")
        if start:
            df = df.loc[df.index >= pd.Timestamp(start, tz="UTC")]
        if end:
            df = df.loc[df.index < pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)]
        if df.empty:
            raise ValueError(f"区间 {start} ~ {end} 内无数据")

    label_col = next((c for c in df.columns if c.startswith("label_ret_")), None)
    if label_col is None:
        raise KeyError("数据中无 label_ret_* 列，先运行 src/labels.py")

    reports = [
        evaluate_factor(df[c], df[label_col], ic_window, thresholds)
        for c in df.columns if c.startswith("feat_")
    ]

    experiments_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{tag}" if tag else ""
    out = experiments_dir / f"research_{symbol}_{freq}{suffix}.json"
    out.write_text(json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2), encoding="utf-8")
    return reports


def load_universe(config_path: Path) -> list[str]:
    """从 config.yaml 读 universe.symbols。

    标的池只在一处定义：92 个代码不手抄进命令行，避免命令与配置漂移。
    """
    import yaml  # 局部导入：只有 CLI 需要

    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    symbols = list((cfg.get("universe") or {}).get("symbols") or [])
    if not symbols:
        raise ValueError(f"{config_path} 的 universe.symbols 为空")
    return symbols


def main() -> int:
    parser = argparse.ArgumentParser(description="IC/IR 因子评估（单标的时序 / 多标的截面）")
    parser.add_argument("--symbols", nargs="+", required=True,
                        help="标的列表；传 config 表示读 --config 的 universe.symbols")
    parser.add_argument("--freq", required=True)
    parser.add_argument("--mode", choices=("ts", "cs"), default="ts",
                        help="ts=单标的时序 IC；cs=多标的截面 IC")
    parser.add_argument("--ic-window", type=int, default=720,
                        help="仅 ts 模式：滚动窗口根数")
    parser.add_argument("--ic-freq", default="1D",
                        help="仅 cs 模式：逐截面 IC 的聚合频率（默认 1D）")
    parser.add_argument("--min-symbols", type=int, default=5,
                        help="仅 cs 模式：每截面最少有效标的数（红线 8）")
    parser.add_argument("--label", default="label_ret_24")
    parser.add_argument("--ic-min", type=float, default=DEFAULT_IC_MIN)
    parser.add_argument("--ir-min", type=float, default=DEFAULT_IR_MIN)
    parser.add_argument("--pos-ratio-min", type=float, default=DEFAULT_POS_RATIO_MIN)
    parser.add_argument("--factor", default=None, help="仅 cs 模式：只评估这一个因子")
    parser.add_argument("--out", type=Path, default=None,
                        help="仅 cs 模式：指定输出文件，覆盖默认 experiments/research_cs_<freq>.json")
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    parser.add_argument("--start", default=None, help="评估区间起点 YYYY-MM-DD（含）")
    parser.add_argument("--end", default=None, help="评估区间终点 YYYY-MM-DD（含）")
    parser.add_argument("--tag", default="", help="输出文件名后缀，避免覆盖全样本记录")
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"))
    args = parser.parse_args()

    if args.symbols == ["config"]:
        args.symbols = load_universe(args.config)

    thresholds = {
        "ic_min": args.ic_min,
        "ir_min": args.ir_min,
        "ic_positive_ratio_min": args.pos_ratio_min,
    }

    if args.mode == "cs":
        for r in run_cross_section(
            args.symbols, args.freq, args.ic_freq, args.min_symbols, thresholds,
            args.processed_dir, args.experiments_dir,
            label_col=args.label, start=args.start, end=args.end, tag=args.tag,
            feature=args.factor, out=args.out,
        ):
            verdict = "PASS" if r.passed else "REJECT"
            total = r.n_cross_sections + r.n_dropped_cross_sections
            print(f"[CS n={r.n_symbols}] {r.feature}: IC={r.ic_mean:+.4f} IR={r.ic_ir:+.3f} "
                  f"pos%={r.ic_positive_ratio:.2f} "
                  f"sections={r.n_cross_sections}/{total} dropped={r.n_dropped_cross_sections} "
                  f"periods={r.n_periods} -> {verdict}")
        return 0

    for symbol in args.symbols:
        for r in run(
            symbol, args.freq, args.ic_window, thresholds,
            args.processed_dir, args.experiments_dir,
            start=args.start, end=args.end, tag=args.tag,
        ):
            verdict = "PASS" if r.passed else "REJECT"
            print(f"[{symbol}] {r.feature}: IC={r.ic_mean:+.4f} IR={r.ic_ir:+.3f} "
                  f"pos%={r.ic_positive_ratio:.2f} -> {verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
