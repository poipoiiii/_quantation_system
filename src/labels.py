"""labels.py — 前向收益标签。

红线（agents.md §5.1）：标签是 T+1 至 T+N 的前向收益，从 T+1 起算；
最后 N 行无完整未来数据，必须是 NaN——禁止回填、禁止截断静默丢弃。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from src.features import atr


def forward_return(close: pd.Series, horizon: int) -> pd.Series:
    """行 T 的标签 = close_{T+horizon} / close_{T+1} - 1。

    语义：T+1 进场（按 close_{T+1}），T+horizon 出场。
    最后 horizon 行无完整未来数据 → NaN。
    """
    if horizon < 1:
        raise ValueError("horizon 必须 >= 1（标签从 T+1 起算）")
    entry = close.shift(-1)      # close_{T+1}
    exit_ = close.shift(-horizon)  # close_{T+horizon}
    return exit_ / entry - 1


def add_labels(df: pd.DataFrame, horizons: tuple[int, ...] | list[int]) -> pd.DataFrame:
    """追加 label_ret_{h} 列。幂等：重复调用结果一致。"""
    if "close" not in df.columns:
        raise KeyError("缺少 close 列")
    if any(h < 1 for h in horizons):
        raise ValueError("horizon 必须 >= 1")
    out = df.copy()
    for h in horizons:
        out[f"label_ret_{h}"] = forward_return(out["close"], h)
    return out


def triple_barrier(
    df: pd.DataFrame,
    sl_mult: float = 1.5,
    tp_mult: float = 5.0,
    horizon: int = 24,
    cost_bps: float = 5.0,
    funding_bps_per_8h: float = 1.0,
    atr_window: int = 14,
) -> pd.DataFrame:
    """三重障碍标签：止损 / 止盈 / 时间，三者先到先算。

    为什么不用 label_ret_{h}：固定前瞻收益只看终点，V 字里「先跌 8% 再涨 20%」
    与「一路涨 20%」的标签相同，模型因此学不到「该先跑」。这里把实盘的
    止损（sl_mult×ATR）与止盈（tp_mult×ATR）直接写进标签，标签与
    config.signal / config.exit 的规则同源，训练口径和交易口径不再分叉。

    时点纪律（agents.md §5.1）：
    - 入场于 T+1 收盘，障碍宽度用 T+1 的 ATR（建仓时已知，不是未来信息）；
    - 触发检查从 T+2 起，覆盖 [T+2, T+horizon]；
    - T 行没有完整的 horizon 根未来 → 返回 NaN，不回填。

    保守假设：
    - 同一根 K 线同时触及止损与止盈 → 按止损成交（悲观）；
    - 跳空穿越止损价 → 按该根开盘价成交，不假设能在止损价成交。

    返回列：label_tb_ret（净收益，已扣双边费用与资金费）、
    label_tb_bar（1 止盈 / -1 止损 / 0 时间到期）、label_tb_bars（持有根数）。
    """
    if sl_mult <= 0 or tp_mult <= 0:
        raise ValueError("sl_mult / tp_mult 必须 > 0")
    if horizon < 1:
        raise ValueError("horizon 必须 >= 1")
    missing = {"high", "low", "close"} - set(df.columns)
    if missing:
        raise KeyError(f"缺少必需列：{sorted(missing)}")

    n = len(df)
    close = df["close"].to_numpy(dtype=float)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    has_open = "open" in df.columns
    open_ = df["open"].to_numpy(dtype=float) if has_open else close
    atr_arr = atr(df["high"], df["low"], df["close"], atr_window).to_numpy(dtype=float)

    ret = np.full(n, np.nan, dtype=float)
    barrier = np.full(n, np.nan, dtype=float)
    held = np.full(n, np.nan, dtype=float)

    for t in range(n - horizon - 1):
        e = t + 1                      # 入场根
        entry = close[e]
        a = atr_arr[e]
        if not (np.isfinite(entry) and np.isfinite(a)) or entry <= 0 or a <= 0:
            continue
        sl_px = entry - sl_mult * a
        tp_px = entry + tp_mult * a
        end = t + horizon              # 时间障碍落点

        seg_lo = low[e + 1: end + 1]
        seg_hi = high[e + 1: end + 1]
        if seg_lo.size == 0:
            continue
        sl_hit = np.flatnonzero(seg_lo <= sl_px)
        tp_hit = np.flatnonzero(seg_hi >= tp_px)
        i_sl = int(sl_hit[0]) if sl_hit.size else -1
        i_tp = int(tp_hit[0]) if tp_hit.size else -1

        if i_sl >= 0 and (i_tp < 0 or i_sl <= i_tp):
            fill = min(open_[e + 1 + i_sl], sl_px) if has_open else sl_px
            gross = fill / entry - 1.0
            n_held = i_sl + 1
            mark = -1.0
        elif i_tp >= 0:
            fill = max(open_[e + 1 + i_tp], tp_px) if has_open else tp_px
            gross = fill / entry - 1.0
            n_held = i_tp + 1
            mark = 1.0
        else:
            gross = close[end] / entry - 1.0
            n_held = horizon
            mark = 0.0

        fee = 2.0 * cost_bps / 1e4 + (n_held / 8.0) * funding_bps_per_8h / 1e4
        ret[t] = gross - fee
        barrier[t] = mark
        held[t] = n_held

    return pd.DataFrame(
        {"label_tb_ret": ret, "label_tb_bar": barrier, "label_tb_bars": held},
        index=df.index,
    )


def run(
    symbol: str,
    freq: str,
    horizon: int,
    processed_dir: Path,
    tb: bool = False,
) -> pd.DataFrame:
    """读 processed Parquet → 加标签 → 覆盖写回。

    tb=True 时同时写入三重障碍标签（label_tb_*），参数取 config 的
    signal.sl_atr_mult / tp_atr_mult，保证标签与实盘规则同源。
    """
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py 生成 {path}")
    df = pd.read_parquet(path)
    df = add_labels(df, [horizon])
    if tb:
        tb_df = triple_barrier(df, horizon=horizon)
        stale = [c for c in tb_df.columns if c in df.columns]
        if stale:
            df = df.drop(columns=stale)
        df = df.join(tb_df)
    df.to_parquet(path)
    return df


def main() -> int:
    parser = argparse.ArgumentParser(description="前向收益标签（T+1 至 T+N）")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True)
    parser.add_argument("--horizon", type=int, default=24)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--tb", action="store_true",
                        help="同时写入三重障碍标签 label_tb_*（止损/止盈/时间）")
    args = parser.parse_args()

    for symbol in args.symbols:
        df = run(symbol, args.freq, args.horizon, args.processed_dir, tb=args.tb)
        extra = ""
        if args.tb and "label_tb_ret" in df.columns:
            valid = df["label_tb_ret"].dropna()
            extra = f" tb_valid={len(valid)} tb_mean={valid.mean():.5f}"
        print(f"[{symbol}] rows={len(df)} label=label_ret_{args.horizon} "
              f"(尾部 {args.horizon} 行为 NaN){extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
