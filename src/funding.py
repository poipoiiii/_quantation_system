"""funding.py — 资金费率归档 → 事件层 → K 线特征。

红线对应（agents.md）：
- §3 批量历史只走 data.binance.vision，不用 REST 翻页；
- §5.5 每个 zip 下载后必须比对 SHA-256；
- §5.6 结算周期必须归一化并记录，不同结算频率的费率不可直接比较；
- §5.1 行 T 的费率特征只能用 calc_time <= close(T) 的结算记录；
- §-1 所有落盘在 d:/Quanty 下，禁止写 C 盘。

费率单位保持归档原值（小数，0.0001 = 1 bp），不转成百分比，避免二次换算出错。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.download import expand_months, parse_checksum, sha256_of, verify_sha256

FUNDING_BASE_URL = "https://data.binance.vision"
FUNDING_MARKET = "um"
MS_PER_HOUR = 3_600_000
CHUNK_SIZE = 1 << 20

FUNDING_COLUMNS: tuple[str, ...] = ("calc_time", "funding_interval_hours", "last_funding_rate")


@dataclass(frozen=True)
class FundingFileReport:
    """单个月档的下载审计记录。"""

    symbol: str
    period: str
    zip_path: str
    csv_path: str
    size_bytes: int
    sha256: str
    skipped: bool
    verified: bool
    n_rows: int


def build_url(symbol: str, period: str, base_url: str = FUNDING_BASE_URL,
              market: str = FUNDING_MARKET) -> str:
    """资金费率月档地址，形如 .../data/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2025-01.zip。"""
    return (
        f"{base_url}/data/futures/{market}/monthly/fundingRate/"
        f"{symbol}/{symbol}-fundingRate-{period}.zip"
    )


def parse_funding_csv(raw: bytes) -> pd.DataFrame:
    """解析归档 CSV；带表头与不带表头两种格式都接受。"""
    text = raw.decode("utf-8").strip()
    if not text:
        raise ValueError("资金费率 CSV 为空")
    first_line = text.splitlines()[0].lower()
    has_header = first_line.startswith("calc_time")
    df = pd.read_csv(
        io.StringIO(text),
        header=0 if has_header else None,
        names=None if has_header else list(FUNDING_COLUMNS),
    )
    missing = [c for c in FUNDING_COLUMNS if c not in df.columns]
    if missing:
        raise KeyError(f"资金费率 CSV 缺少列：{missing}")
    out = df.loc[:, list(FUNDING_COLUMNS)].copy()
    out["calc_time"] = pd.to_numeric(out["calc_time"], errors="raise").astype("int64")
    out["funding_interval_hours"] = pd.to_numeric(
        out["funding_interval_hours"], errors="coerce"
    ).astype("float64")
    out["last_funding_rate"] = pd.to_numeric(
        out["last_funding_rate"], errors="coerce"
    ).astype("float64")
    out = out.dropna(subset=["last_funding_rate"])
    return out.sort_values("calc_time").drop_duplicates("calc_time", keep="last").reset_index(drop=True)


def _session(proxy: str = "") -> Any:
    import requests

    s = requests.Session()
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    return s


def _download(session: Any, url: str, dest: Path) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with session.get(url, timeout=60, stream=True) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in resp.iter_content(CHUNK_SIZE):
                if chunk:
                    f.write(chunk)
    tmp.replace(dest)  # 原子落盘


def sync(
    symbols: list[str],
    start: str,
    end: str,
    raw_dir: Path,
    meta_dir: Path,
    base_url: str = FUNDING_BASE_URL,
    proxy: str = "",
    jobs: int = 6,
) -> list[FundingFileReport]:
    """按月下载资金费率归档 + 校验 + 解包。已存在且校验通过则跳过（幂等）。"""
    months = expand_months(start, end)
    csv_dir = raw_dir / "funding"
    zip_dir = csv_dir / "archives"
    csv_dir.mkdir(parents=True, exist_ok=True)
    local = threading.local()

    def get_session() -> Any:
        """每线程一个 Session：requests.Session 连接池不保证线程安全。"""
        sess = getattr(local, "session", None)
        if sess is None:
            sess = _session(proxy)
            local.session = sess
        return sess

    def sync_one(symbol: str, period: str) -> FundingFileReport | None:
        """下载单个月档；返回 None 表示该月归档站无资金费率档。"""
        session = get_session()
        url = build_url(symbol, period, base_url=base_url)
        resp = session.get(url + ".CHECKSUM", timeout=60)
        if resp.status_code == 404:
            # 该月无资金费率档（标的上线前或归档缺月）：记录而非静默跳过（红线 5）。
            # 其它非 2xx 仍按失败抛出，避免把网络故障当成"没有数据"。
            return None
        resp.raise_for_status()
        expected = parse_checksum(resp.text)

        zip_path = zip_dir / f"{symbol}-fundingRate-{period}.zip"
        skipped = False
        if zip_path.exists() and verify_sha256(zip_path, expected):
            skipped = True
        else:
            if zip_path.exists():
                zip_path.unlink()  # 摘要不符视为脏文件，重下
            zip_dir.mkdir(parents=True, exist_ok=True)
            _download(session, url, zip_path)

        if not verify_sha256(zip_path, expected):
            raise RuntimeError(f"{zip_path.name} SHA-256 校验失败（agents.md §5.5）")

        with zipfile.ZipFile(zip_path) as zf:
            name = next((n for n in zf.namelist() if n.lower().endswith(".csv")), None)
            if name is None:
                raise RuntimeError(f"{zip_path.name} 内无 CSV")
            raw = zf.read(name)
        csv_path = csv_dir / f"{symbol}-fundingRate-{period}.csv"
        csv_path.write_bytes(raw)

        return FundingFileReport(
            symbol=symbol, period=period, zip_path=str(zip_path),
            csv_path=str(csv_path), size_bytes=zip_path.stat().st_size,
            sha256=expected, skipped=skipped, verified=True,
            n_rows=len(parse_funding_csv(raw)),
        )

    tasks = [(symbol, period) for symbol in symbols for period in months]
    reports: list[FundingFileReport] = []
    missing: list[str] = []
    failures: list[str] = []

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(sync_one, s, p): (s, p) for s, p in tasks}
        for future in as_completed(futures):
            symbol, period = futures[future]
            try:
                report = future.result()
            except Exception as exc:
                print(f"[{symbol} {period}] 失败: {exc}", file=sys.stderr)
                failures.append(f"{symbol} {period}: {exc}")
                continue
            if report is None:
                missing.append(f"{symbol} {period}")
            else:
                reports.append(report)

    # 并发完成顺序不确定；排序保证清单逐位可复现（幂等）
    reports.sort(key=lambda r: (r.symbol, r.period))
    missing.sort()

    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "funding_manifest.json").write_text(
        json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if missing:
        (meta_dir / "funding_missing.json").write_text(
            json.dumps(missing, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        preview = " ".join(missing[:10]) + (" …" if len(missing) > 10 else "")
        print(f"资金费率缺档 {len(missing)} 个（明细 data/meta/funding_missing.json）：{preview}",
              file=sys.stderr)
    return reports


def load_series(raw_dir: Path, symbol: str) -> pd.DataFrame:
    """合并该标的全部月档 CSV，按 calc_time 去重排序。"""
    files = sorted((raw_dir / "funding").glob(f"{symbol}-fundingRate-*.csv"))
    if not files:
        raise FileNotFoundError(f"缺资金费率原始 CSV，先运行 python src/funding.py sync")
    frames = [parse_funding_csv(p.read_bytes()) for p in files]
    df = pd.concat(frames, ignore_index=True)
    return df.sort_values("calc_time").drop_duplicates("calc_time", keep="last").reset_index(drop=True)


def audit(series: pd.DataFrame, symbol: str, meta_dir: Path) -> dict[str, Any]:
    """记录结算周期分布与缺档，周期异常必须显式暴露（agents.md §5.6）。"""
    if series.empty:
        raise ValueError("资金费率序列为空")
    intervals = series["funding_interval_hours"].dropna()
    diffs = series["calc_time"].diff().dropna()
    expected = float(intervals.median()) * MS_PER_HOUR if len(intervals) else float("nan")
    n_gaps = int((diffs > expected * 1.5).sum()) if np.isfinite(expected) else 0
    report = {
        "symbol": symbol,
        "n_settlements": int(len(series)),
        "first_calc_ms": int(series["calc_time"].iloc[0]),
        "last_calc_ms": int(series["calc_time"].iloc[-1]),
        "interval_hours_counts": intervals.value_counts().sort_index().to_dict(),
        "median_interval_hours": float(intervals.median()) if len(intervals) else None,
        "n_gaps": n_gaps,
        "rate_min": float(series["last_funding_rate"].min()),
        "rate_max": float(series["last_funding_rate"].max()),
    }
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / f"funding_{symbol}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _bar_axis(bars: pd.DataFrame) -> tuple[np.ndarray, int]:
    if not isinstance(bars.index, pd.DatetimeIndex):
        raise TypeError("bars 的索引必须是 DatetimeIndex（open_time, UTC）")
    if bars.index.tz is None:
        raise ValueError("bars 索引必须带时区（UTC）")
    open_ms = np.asarray(bars.index.as_unit("ms").asi8, dtype="int64")
    if len(open_ms) < 2:
        raise ValueError("至少需要 2 根 K 线才能推断周期")
    step = int(np.median(np.diff(open_ms)))
    return open_ms, step


def add_funding_features(
    bars: pd.DataFrame,
    funding: pd.DataFrame,
    cum_window_h: int = 24,
    zscore_window_h: int = 720,
) -> pd.DataFrame:
    """在 K 线上追加 feat_fund_* 列。

    PIT 规则：结算记录归属于「open <= calc_time 的最后一根 K 线」，即该根收线时刻
    一定晚于 calc_time，保证行 T 特征只用 <= close(T) 已知的费率。
    calc_time 常见毫秒级抖动（如 08:00:00.009），按本规则会落到 08:00 那根，偏保守。
    幂等：同输入重复调用逐位一致。
    """
    out = bars.copy()
    cols = [
        "feat_fund_last",
        f"feat_fund_cum_{cum_window_h}h",
        f"feat_fund_mean_{cum_window_h}h",
        f"feat_fund_crowd_{cum_window_h}h",
        f"feat_fund_zscore_{zscore_window_h // 24}d",
    ]
    if funding is None or funding.empty:
        for c in cols:
            out[c] = np.nan
        return out

    open_ms, step = _bar_axis(out)
    n = len(open_ms)

    calc_ms = funding["calc_time"].to_numpy(dtype="int64")
    rates = funding["last_funding_rate"].to_numpy(dtype="float64")
    order = np.argsort(calc_ms, kind="stable")
    calc_ms, rates = calc_ms[order], rates[order]

    owner = np.searchsorted(open_ms, calc_ms, side="right") - 1
    keep = owner >= 0
    owner, calc_ms, rates = owner[keep], calc_ms[keep], rates[keep]

    rate_at_bar = np.full(n, np.nan)
    rate_sum = np.zeros(n)
    np.add.at(rate_sum, owner, rates)
    rate_at_bar[owner] = rates  # 同一根多笔时取最后一条（已按时间排序）

    last = pd.Series(rate_at_bar, dtype="float64").ffill()
    cum_w = max(1, int(round(cum_window_h * MS_PER_HOUR / step)))
    z_w = max(2, int(round(zscore_window_h * MS_PER_HOUR / step)))

    # 全部按位置赋 numpy 数组：bars 是 DatetimeIndex，直接赋 Series 会按索引对齐成全 NaN
    out["feat_fund_last"] = last.to_numpy()
    out[f"feat_fund_cum_{cum_window_h}h"] = (
        pd.Series(rate_sum, dtype="float64").rolling(cum_w, min_periods=cum_w).sum().to_numpy()
    )
    out[f"feat_fund_mean_{cum_window_h}h"] = last.rolling(cum_w, min_periods=cum_w).mean().to_numpy()
    # 预登记拥挤度反转假设（data/meta/pre_registration_funding24.json）：符号固定为负
    out[f"feat_fund_crowd_{cum_window_h}h"] = -out[f"feat_fund_cum_{cum_window_h}h"]
    z_mean = last.rolling(z_w, min_periods=z_w).mean()
    z_std = last.rolling(z_w, min_periods=z_w).std(ddof=0)
    out[f"feat_fund_zscore_{zscore_window_h // 24}d"] = (
        (last - z_mean) / z_std.replace(0.0, np.nan)
    ).to_numpy()
    return out


def run_features(
    symbol: str,
    freq: str,
    raw_dir: Path,
    processed_dir: Path,
    meta_dir: Path,
) -> pd.DataFrame:
    """读 processed Parquet + 资金费率 → 追加 feat_fund_* → 覆盖写回。"""
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py 生成 {path}")
    bars = pd.read_parquet(path)
    series = load_series(raw_dir, symbol)
    audit(series, symbol, meta_dir)
    out = add_funding_features(bars, series)
    out.to_parquet(path)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="资金费率归档下载与特征")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="下载 + 校验 + 解包月档")
    p_sync.add_argument("--symbols", nargs="+", required=True)
    p_sync.add_argument("--start", required=True, help="YYYY-MM-DD")
    p_sync.add_argument("--end", required=True, help="YYYY-MM-DD")
    p_sync.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    p_sync.add_argument("--meta-dir", type=Path, default=Path("data/meta"))
    p_sync.add_argument("--jobs", type=int, default=6, help="并发下载档数（网络受限时调小）")

    p_feat = sub.add_parser("features", help="并入 K 线特征")
    p_feat.add_argument("--symbols", nargs="+", required=True)
    p_feat.add_argument("--freq", default="1h")
    p_feat.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    p_feat.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    p_feat.add_argument("--meta-dir", type=Path, default=Path("data/meta"))

    args = parser.parse_args(argv)

    if args.cmd == "sync":
        proxy = os.environ.get("ARCHIVE_PROXY") or os.environ.get("BINANCE_PROXY", "")
        reports = sync(args.symbols, args.start, args.end, args.raw_dir, args.meta_dir,
                       proxy=proxy, jobs=args.jobs)
        n_skip = sum(1 for r in reports if r.skipped)
        print(f"资金费率月档：{len(reports)} 个（跳过 {n_skip}），清单 data/meta/funding_manifest.json")
        return 0

    for symbol in args.symbols:
        df = run_features(symbol, args.freq, args.raw_dir, args.processed_dir, args.meta_dir)
        cols = [c for c in df.columns if c.startswith("feat_fund_")]
        print(f"[{symbol}] rows={len(df)} funding_features={cols}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
