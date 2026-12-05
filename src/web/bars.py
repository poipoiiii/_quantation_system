"""src/web/bars.py — 驱动用的 1h K 线增量补洞（REST，只补最近几根）。

为什么需要它：截面（app.signal_cross_section）读 `data/processed/{freq}/` 的最后一个
bar。没有任何任务更新这些 parquet 时，截面会停在旧时点——加密池停在 11-30、
非加密白名单停在 12-04，两端混在同一张截面里排序，排名本身就不成立。

红线约束：
- agents.md §5.2：只写已收盘 K 线，未闭合的那根必须丢弃；
- agents.md §5.3：只补最近几个 bar，禁止用 REST 翻页抓长历史（超出
  `rest_patch.max_patch_days` 直接报错，不静默截断）；
- agents.md §5.4：weight 预算由 api_client 的 `_respect_weight_budget` 统一守。

已知限制：只重算 OHLCV 与 `features.add_features` 派生的 `feat_*`。新闻/资金费率/
基差/OI 类特征需要各自 sync 脚本才能补到新 bar 上，这里不代劳，也不会用旧值填充
（agents.md §5.10 不编造数据），新 bar 上它们是 NaN。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pandas as pd

from src.features import add_features

BAR_COLUMNS = ["open", "high", "low", "close", "volume"]
INTERVAL_MS = {"1h": 3_600_000}


def interval_ms(interval: str) -> int:
    if interval not in INTERVAL_MS:
        raise ValueError(f"bars.py 只支持 {sorted(INTERVAL_MS)}，收到 {interval!r}")
    return INTERVAL_MS[interval]


def last_closed_open_ms(now_ms: int, interval: str) -> int:
    """此刻已经收盘的最后一根 bar 的 open_time。"""
    step = interval_ms(interval)
    return (now_ms // step) * step - step


def refresh_symbol(
    client: Any,
    symbol: str,
    path: Path,
    *,
    interval: str = "1h",
    now_ms: int | None = None,
) -> int:
    """把 REST 上缺的已收盘 bar 追加到单个 parquet，返回新增根数。

    从本地最后一根开始重取（它可能写入时还没收盘），不跳过任何一根。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    step = interval_ms(interval)
    df = pd.read_parquet(path)
    if df.empty:
        return 0

    last_open_ms = int(df.index[-1].timestamp() * 1000)
    start_ms = last_open_ms
    # 区间上限交给 api_client 判定（超过 max_patch_days 会抛 ValueError），
    # 这里不截断，避免把断档悄悄补成假连续。
    raw = client.fetch_recent_klines(symbol, interval, start_ms, now_ms)
    if raw is None or raw.empty:
        return 0

    raw = raw.copy()
    raw["open_time"] = raw["open_time"].astype("int64")
    # 未闭合的那根一律丢弃（§5.2）：open_time + step 必须已经过去
    raw = raw[raw["open_time"] + step <= now_ms]
    if raw.empty:
        return 0
    for col in BAR_COLUMNS:
        raw[col] = raw[col].astype("float64")

    index = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    index.name = df.index.name
    fresh = raw.loc[:, BAR_COLUMNS].set_axis(index)
    fresh = fresh[~fresh.index.isin(df.index)]
    if fresh.empty:
        return 0

    merged = pd.concat([df, fresh]).sort_index()
    merged = merged[~merged.index.duplicated(keep="last")]
    merged = add_features(merged)
    merged.to_parquet(path)
    return len(fresh)


def refresh_all(
    client: Any,
    symbols: list[str],
    processed_dir: Path,
    *,
    interval: str = "1h",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """逐个标的补洞；单标的失败只记录，不中断其余（与账本下单同口径）。"""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    base = processed_dir / interval
    added = 0
    updated: list[str] = []
    errors: list[dict[str, str]] = []
    stale: list[str] = []
    lasts: list[int] = []
    target = last_closed_open_ms(now_ms, interval)

    for symbol in symbols:
        path = base / f"{symbol}.parquet"
        if not path.exists():
            stale.append(symbol)
            continue
        try:
            last = int(pd.read_parquet(path, columns=["close"]).index[-1].timestamp() * 1000)
        except Exception as exc:  # 读失败也要留痕，不当作已对齐
            errors.append({"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if last >= target:
            lasts.append(last)
            continue
        try:
            got = refresh_symbol(client, symbol, path, interval=interval, now_ms=now_ms)
        except Exception as exc:
            errors.append({"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            lasts.append(last)
            continue
        if got:
            added += got
            updated.append(symbol)
            lasts.append(target)
        else:
            lasts.append(last)

    return {
        "as_of_ms": target,
        "updated": len(updated),
        "bars_added": added,
        "updated_symbols": updated[:20],
        "errors": errors,
        "skipped_missing": len(stale),
        "newest_open_ms": max(lasts) if lasts else 0,
        "oldest_open_ms": min(lasts) if lasts else 0,
        "behind": sum(1 for v in lasts if v < target),
        "checked_symbols": len(lasts),
    }
