"""backtest.py — 计入成本的回测骨架。

红线对应（agents.md §5）：
- §5.9 回测必须计入手续费、滑点、资金费率成本，结果默认比实盘乐观；
- §5.1 信号在 T 只能来自 <=T 的数据，仓位从 T+1 起生效，禁止当根吃当根收益；
- §5.10 资金费率按假设参数计入并在报告中标注为假设，不得伪造成真实数据。

输入：data/processed 的 close 序列 + train.py 产出的折外预测（experiments/oos_*.parquet）。
输出：experiments/backtest_*.json（指标）+ backtest_*.csv（逐根明细，便于复核）。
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
class CostModel:
    """成本模型。bps = 万分之一；默认值取自币安 USDT-M 常规档位，不是最优档。"""

    taker_fee_bps: float = 5.0        # 单边吃单手续费 0.05%
    slippage_bps: float = 2.0         # 单边滑点假设 0.02%
    funding_bps_per_8h: float = 1.0   # 每 8 小时资金费率假设 0.01%（保守按恒付计）

    def __post_init__(self) -> None:
        for name in ("taker_fee_bps", "slippage_bps", "funding_bps_per_8h"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} 不能为负")

    @property
    def per_side_bps(self) -> float:
        return self.taker_fee_bps + self.slippage_bps


@dataclass(frozen=True)
class BacktestResult:
    symbol: str
    freq: str
    start: str
    end: str
    n_bars: int
    bars_per_year: float
    total_return: float
    gross_return: float
    annual_return: float
    sharpe: float
    max_drawdown: float
    turnover: float
    n_trades: int
    cost_drag: float
    funding_drag: float
    avg_abs_position: float
    costs: dict


def bars_per_year_from_index(index: pd.DatetimeIndex) -> float:
    """按实际采样间隔推算年化根数，避免把 1h 当 1d 硬编。"""
    if len(index) < 3:
        raise ValueError("样本太少，无法推算年化根数")
    step_s = float(pd.Series(index).diff().dt.total_seconds().median())
    if not np.isfinite(step_s) or step_s <= 0:
        raise ValueError("索引间隔非法，无法推算年化根数")
    return 365.0 * 24.0 * 3600.0 / step_s


def positions_from_signal(pred: pd.Series, max_position: float = 1.0) -> pd.Series:
    """信号 → 目标仓位：取符号并截断到 max_position。NaN 视为空仓。"""
    if max_position <= 0:
        raise ValueError("max_position 必须 > 0")
    pos = np.sign(pred.astype(float))
    return pos.clip(-max_position, max_position).fillna(0.0)


def simulate(
    prices: pd.Series,
    pred: pd.Series,
    costs: CostModel,
    max_position: float = 1.0,
) -> tuple[BacktestResult, pd.DataFrame]:
    """逐根模拟。仓位来自上一根信号，成本按换手计，资金费率在 8h 边界计。"""
    idx = prices.index.intersection(pred.index)
    if len(idx) < 3:
        raise ValueError("价格与预测的重叠样本不足 3 根")

    px = prices.reindex(idx).astype(float)
    pos = positions_from_signal(pred.reindex(idx), max_position)

    bar_ret = px.pct_change().fillna(0.0)
    held = pos.shift(1).fillna(0.0)          # T 根实际持仓 = T-1 根决定的仓位
    gross = held * bar_ret

    turnover = pos.diff().abs().fillna(pos.abs())
    cost = turnover * costs.per_side_bps / 1e4

    funding_mask = (idx.hour % 8 == 0) & (idx.minute == 0)
    funding = pd.Series(0.0, index=idx)
    if funding_mask.any():
        funding.loc[funding_mask] = (
            held.abs().loc[funding_mask] * costs.funding_bps_per_8h / 1e4
        )

    net = gross - cost - funding
    equity = (1.0 + net).cumprod()

    detail = pd.DataFrame({
        "close": px,
        "pred": pred.reindex(idx),
        "pos": pos,
        "held": held,
        "bar_ret": bar_ret,
        "gross_ret": gross,
        "cost": cost,
        "funding": funding,
        "net_ret": net,
        "equity": equity,
    }, index=idx)

    n_bars = len(idx)
    bars_per_year = bars_per_year_from_index(idx)
    std = float(net.std(ddof=1))
    sharpe = float(net.mean() / std * np.sqrt(bars_per_year)) if std > 0 else float("nan")
    max_dd = float((equity / equity.cummax() - 1.0).min())
    final_equity = float(equity.iloc[-1])

    # 窗口不足一天时年化没有意义，直接记 NaN：4 根 K 线的本金会被放大成
    # 2**(8760/4)，float 直接溢出 OverflowError。
    bars_per_day = bars_per_year / 365.0
    if final_equity > 0 and n_bars >= bars_per_day:
        annual_return = float(final_equity ** (bars_per_year / n_bars) - 1.0)
    else:
        annual_return = float("nan")

    result = BacktestResult(
        symbol="",
        freq="",
        start=str(idx[0]),
        end=str(idx[-1]),
        n_bars=n_bars,
        bars_per_year=round(bars_per_year, 2),
        total_return=final_equity - 1.0,
        gross_return=float(gross.sum()),
        annual_return=annual_return,
        sharpe=sharpe,
        max_drawdown=max_dd,
        turnover=float(turnover.sum()),
        n_trades=int((turnover > 0).sum()),
        cost_drag=float(cost.sum()),
        funding_drag=float(funding.sum()),
        avg_abs_position=float(held.abs().mean()),
        costs=asdict(costs),
    )
    return result, detail


def run_symbol(
    symbol: str,
    freq: str,
    processed_dir: Path,
    oos_dir: Path,
    out_dir: Path,
    costs: CostModel,
    max_position: float,
) -> tuple[BacktestResult, Path]:
    price_path = processed_dir / freq / f"{symbol}.parquet"
    oos_path = oos_dir / f"oos_{symbol}_{freq}.parquet"
    if not price_path.exists():
        raise FileNotFoundError(f"缺少价格数据 {price_path}")
    if not oos_path.exists():
        raise FileNotFoundError(f"缺少折外预测 {oos_path}，先运行 src/train.py")

    close = pd.read_parquet(price_path)["close"]
    oos = pd.read_parquet(oos_path)
    if "pred" not in oos.columns:
        raise KeyError(f"{oos_path} 缺少 pred 列")

    result, detail = simulate(close, oos["pred"], costs, max_position)
    result = BacktestResult(**{**asdict(result), "symbol": symbol, "freq": freq})

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"backtest_{symbol}_{freq}.json").write_text(
        json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    detail_path = out_dir / f"backtest_{symbol}_{freq}.csv"
    detail.to_csv(detail_path, encoding="utf-8")
    return result, detail_path


def main() -> int:
    parser = argparse.ArgumentParser(description="计入手续费/滑点/资金费率的回测")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True)
    parser.add_argument("--taker-fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=2.0)
    parser.add_argument("--funding-bps-per-8h", type=float, default=1.0)
    parser.add_argument("--max-position", type=float, default=1.0)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--oos-dir", type=Path, default=Path("experiments"))
    parser.add_argument("--out-dir", type=Path, default=Path("experiments"))
    args = parser.parse_args()

    costs = CostModel(
        taker_fee_bps=args.taker_fee_bps,
        slippage_bps=args.slippage_bps,
        funding_bps_per_8h=args.funding_bps_per_8h,
    )
    failed = False
    for symbol in args.symbols:
        try:
            result, detail_path = run_symbol(
                symbol, args.freq, args.processed_dir, args.oos_dir, args.out_dir,
                costs, args.max_position,
            )
        except Exception as exc:
            print(f"[{symbol}] 失败: {exc}", file=sys.stderr)
            failed = True
            continue
        print(
            f"[{symbol}] {result.n_bars} 根 | 总收益 {result.total_return:+.2%} "
            f"Sharpe {result.sharpe:.2f} 最大回撤 {result.max_drawdown:.2%} "
            f"换手 {result.turnover:.1f} 成本 {result.cost_drag:.2%} "
            f"资金费 {result.funding_drag:.2%} -> {detail_path}"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
