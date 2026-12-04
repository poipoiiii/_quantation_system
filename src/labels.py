"""labels.py — 前向收益标签。

红线（agents.md §5.1）：标签是 T+1 至 T+N 的前向收益，从 T+1 起算；
最后 N 行无完整未来数据，必须是 NaN——禁止回填、禁止截断静默丢弃。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd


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


def run(symbol: str, freq: str, horizon: int, processed_dir: Path) -> pd.DataFrame:
    """读 processed Parquet → 加标签 → 覆盖写回。"""
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py 生成 {path}")
    df = pd.read_parquet(path)
    df = add_labels(df, [horizon])
    df.to_parquet(path)
    return df


def main() -> int:
    parser = argparse.ArgumentParser(description="前向收益标签（T+1 至 T+N）")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True)
    parser.add_argument("--horizon", type=int, default=24)
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    args = parser.parse_args()

    for symbol in args.symbols:
        df = run(symbol, args.freq, args.horizon, args.processed_dir)
        print(f"[{symbol}] rows={len(df)} label=label_ret_{args.horizon} "
              f"(尾部 {args.horizon} 行为 NaN)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
