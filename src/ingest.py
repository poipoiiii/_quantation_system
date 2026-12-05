"""ingest.py — 原始归档 → Parquet 清洗入库。

红线对应（agents.md §5）：
- 5.2 剔除未完结 K 线；
- 5.5 openTime 间隔连续性必须校验，断档记录而非静默跳过；
- data/raw/ 只读，任何生成物不得写回。

约定（agents.md §4）：
- 时间统一 UTC / int64 毫秒 openTime；数值列 float64；
- 函数幂等：同输入重复运行结果一致。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

import pandas as pd

# 合约 K 线标准周期 → openTime 间隔（毫秒）
FREQ_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}

# Binance 归档 klines CSV 的列顺序（新档带表头，按名取）
RAW_KLINES_COLUMNS: tuple[str, ...] = (
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume", "count",
    "taker_buy_volume", "taker_buy_quote_volume",
)

# 归档 CSV 的实际列数可能多一列 `ignore`，按位置命名时以此为准
CSV_COLUMNS: tuple[str, ...] = RAW_KLINES_COLUMNS + ("ignore",)


def read_klines_csv(path: Path) -> pd.DataFrame:
    """读归档 K 线 CSV，兼容带表头与不带表头两种格式。

    同一标的不同月档会混用两种格式（实测 SOLUSDT/XRPUSDT 的 2022-03 档无表头）。
    若直接 pandas.read_csv，无表头档会把首行数据当表头，concat 后 open_time 变 NaN。
    """
    df = pd.read_csv(path, header=None)
    if df.empty:
        raise ValueError(f"{path.name} 为空档，归档结构异常")
    if str(df.iloc[0, 0]).strip().lower() == "open_time":
        df = df.iloc[1:].reset_index(drop=True)
    width = min(df.shape[1], len(CSV_COLUMNS))
    df = df.iloc[:, :width].copy()
    df.columns = list(CSV_COLUMNS[:width])
    return df


@dataclass(frozen=True)
class IngestReport:
    """一次 ingest 的审计记录，落盘 data/meta/，禁止只留结论。"""

    symbol: str
    freq: str
    n_rows: int
    n_dropped_unclosed: int
    n_duplicates: int
    n_gaps: int
    gap_times_ms: tuple[int, ...]
    first_open_ms: int | None
    last_open_ms: int | None


def detect_gaps(open_times_ms: pd.Series, freq: str) -> pd.Series:
    """返回相邻 openTime 间隔 != 周期的布尔掩码（自第二根起对齐）。

    断档必须显式暴露给上游，禁止静默跳过（agents.md §5.5）。
    """
    if freq not in FREQ_MS:
        raise ValueError(f"未知周期 {freq!r}，可选：{sorted(FREQ_MS)}")
    step = FREQ_MS[freq]
    diffs = open_times_ms.sort_values().diff()
    return diffs.iloc[1:] != step


def drop_unclosed(df: pd.DataFrame, freq: str, now_ms: int) -> tuple[pd.DataFrame, int]:
    """剔除未完结 K 线：openTime + 周期 > now 的行视为未闭合（agents.md §5.2）。

    返回 (清洗后 df, 被剔除行数)。归档月档理论上全闭合；REST 补洞混入的
    未完结蜡烛由本函数兜底丢弃。
    """
    if df.empty:
        return df, 0
    closed_mask = df["open_time"] + FREQ_MS[freq] <= now_ms
    dropped = int((~closed_mask).sum())
    return df.loc[closed_mask].copy(), dropped


def clean_ohlcv(
    raw: pd.DataFrame,
    freq: str,
    now_ms: int,
    symbol: str = "",
) -> tuple[pd.DataFrame, IngestReport]:
    """原始 K 线 → 规范化 DataFrame + 审计报告。

    幂等：对同一输入重复调用输出逐位一致。
    """
    if "open_time" not in raw.columns:
        # 允许传入已规范化的 Parquet（DatetimeIndex），保证 ingest 端到端幂等
        if isinstance(raw.index, pd.DatetimeIndex):
            idx = raw.index.tz_convert("UTC") if raw.index.tz is not None else raw.index.tz_localize("UTC")
            raw = raw.assign(open_time=idx.as_unit("ns").astype("int64") // 1_000_000)
        else:
            raise KeyError("原始数据缺少 open_time 列，且索引不是 DatetimeIndex")
    missing = [c for c in ("open_time", "open", "high", "low", "close", "volume") if c not in raw.columns]
    if missing:
        raise KeyError(f"原始数据缺少必需列：{missing}")

    df = raw.loc[:, ["open_time", "open", "high", "low", "close", "volume"]].copy()
    df["open_time"] = pd.to_numeric(df["open_time"], errors="raise").astype("int64")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="raise").astype("float64")

    n_before = len(df)
    df = df.drop_duplicates(subset="open_time", keep="first").sort_values("open_time").reset_index(drop=True)
    n_duplicates = n_before - len(df)

    df, n_dropped_unclosed = drop_unclosed(df, freq, now_ms)

    gaps = detect_gaps(df["open_time"], freq) if len(df) > 1 else pd.Series(dtype=bool)
    gap_times = tuple(int(t) for t in df["open_time"].iloc[1:][gaps]) if len(df) > 1 else ()

    df = df.set_index(pd.to_datetime(df["open_time"], unit="ms", utc=True)).drop(columns="open_time")
    df.index.name = "open_time_utc"

    report = IngestReport(
        symbol=symbol,
        freq=freq,
        n_rows=len(df),
        n_dropped_unclosed=n_dropped_unclosed,
        n_duplicates=n_duplicates,
        n_gaps=len(gap_times),
        gap_times_ms=gap_times,
        first_open_ms=int(df.index.min().timestamp() * 1000) if len(df) else None,
        last_open_ms=int(df.index.max().timestamp() * 1000) if len(df) else None,
    )
    return df, report


def ingest_symbol(
    symbol: str,
    freq: str,
    raw_dir: Path,
    processed_dir: Path,
    meta_dir: Path,
    now_ms: int | None = None,
) -> IngestReport:
    """读取 data/raw/ 下该标的的原始 CSV，清洗后写 Parquet 与审计 JSON。

    幂等：重复运行覆盖同一输出，内容一致。
    """
    if now_ms is None:
        now_ms = int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)

    raw_files = sorted(raw_dir.glob(f"{symbol}-*-{freq}-*.csv")) or sorted(raw_dir.glob(f"{symbol}-{freq}-*.csv"))
    if not raw_files:
        raise FileNotFoundError(f"{raw_dir} 下未找到 {symbol} {freq} 的原始 CSV，先运行 src/download.py")

    frames = [read_klines_csv(p) for p in raw_files]
    raw = pd.concat(frames, ignore_index=True)
    df, report = clean_ohlcv(raw, freq, now_ms, symbol=symbol)

    out_dir = processed_dir / freq
    out_dir.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out_dir / f"{symbol}.parquet")

    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / f"ingest_{symbol}_{freq}.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="原始 K 线清洗入库（raw → processed Parquet）")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", required=True, choices=sorted(FREQ_MS))
    parser.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    parser.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--meta-dir", type=Path, default=Path("data/meta"))
    args = parser.parse_args()

    failed = False
    for symbol in args.symbols:
        report = ingest_symbol(symbol, args.freq, args.raw_dir, args.processed_dir, args.meta_dir)
        print(f"[{symbol}] rows={report.n_rows} dup={report.n_duplicates} "
              f"unclosed_dropped={report.n_dropped_unclosed} gaps={report.n_gaps}")
        if report.n_gaps:
            # 断档要记录而非静默跳过（agents.md §5.5）
            print(f"[{symbol}] 警告：{report.n_gaps} 处断档，详见 data/meta/", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
