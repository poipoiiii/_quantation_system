"""oi.py — 持仓量（open interest）变化率特征。

数据源（agents.md §3）：data.binance.vision/data/futures/um/daily/metrics，只有日档，
每档含 5 分钟颗粒度的 sum_open_interest / sum_open_interest_value / 多空比 / taker 买卖比。

口径要点：
- OI **张数**不可跨标的比较（DOGE 十几亿张 vs BTC 八万张），一律用 USDT 计价的
  `sum_open_interest_value`；
- 5 分钟 → 1 小时用「该小时最后一笔」，时点 <= 该 bar 收盘，不构成未来函数；
- 只产出变化率，不产出水平值：水平值的截面差异主要来自标的体量，不是信息。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
import pandas as pd

from src.download import verify_sha256

METRICS_BASE_URL = "https://data.binance.vision/data/futures/um/daily/metrics"
OI_COLUMN = "sum_open_interest_value"


@dataclass(frozen=True)
class MetricsFileReport:
    """单个日档的下载审计记录。"""

    symbol: str
    day: str
    zip_path: str
    size_bytes: int
    sha256: str
    skipped: bool
    verified: bool
    n_rows: int


def build_metrics_url(symbol: str, day: str, base_url: str = METRICS_BASE_URL) -> str:
    """日档地址：.../data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2024-01-02.zip。"""
    return f"{base_url}/{symbol}/{symbol}-metrics-{day}.zip"


def _session(proxy: str = ""):
    import requests

    sess = requests.Session()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess


def _download(session, url: str, dest: Path) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with session.get(url, timeout=60, stream=True) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in resp.iter_content(1 << 20):
                if chunk:
                    f.write(chunk)
    tmp.replace(dest)


def sync(
    symbols: list[str],
    start: str,
    end: str,
    raw_dir: Path,
    meta_dir: Path,
    base_url: str = METRICS_BASE_URL,
    proxy: str = "",
    jobs: int = 8,
) -> list[MetricsFileReport]:
    """按天下载 metrics 归档 + 校验 + 解包。已校验则跳过（幂等）。"""
    days = pd.date_range(start, end, freq="D").strftime("%Y-%m-%d").tolist()
    oi_dir = raw_dir / "metrics"
    zip_dir = oi_dir / "archives"
    zip_dir.mkdir(parents=True, exist_ok=True)
    local = threading.local()

    def get_session():
        sess = getattr(local, "session", None)
        if sess is None:
            sess = _session(proxy)
            local.session = sess
        return sess

    def sync_one(symbol: str, day: str) -> MetricsFileReport | None:
        session = get_session()
        url = build_metrics_url(symbol, day, base_url=base_url)
        resp = session.get(url + ".CHECKSUM", timeout=60)
        if resp.status_code == 404:
            return None  # 该日无档（标的未上市等）：记录而非制造空文件
        resp.raise_for_status()
        expected = resp.text.strip().split()[0].lower()
        if len(expected) != 64:
            raise ValueError(f"CHECKSUM 内容非法：{resp.text[:60]!r}")

        zip_path = zip_dir / f"{symbol}-metrics-{day}.zip"
        skipped = False
        if zip_path.exists() and verify_sha256(zip_path, expected):
            skipped = True
        else:
            if zip_path.exists():
                zip_path.unlink()
            _download(session, url, zip_path)
        if not verify_sha256(zip_path, expected):
            raise RuntimeError(f"{zip_path.name} SHA-256 校验失败（agents.md §5.5）")

        with zipfile.ZipFile(zip_path) as zf:
            name = next((n for n in zf.namelist() if n.lower().endswith(".csv")), None)
            if name is None:
                raise RuntimeError(f"{zip_path.name} 内无 CSV")
            raw = zf.read(name)
        (oi_dir / f"{symbol}-metrics-{day}.csv").write_bytes(raw)

        return MetricsFileReport(
            symbol=symbol, day=day, zip_path=str(zip_path),
            size_bytes=zip_path.stat().st_size, sha256=expected,
            skipped=skipped, verified=True,
            n_rows=max(0, raw.count(b"\n") - 1),
        )

    tasks = [(symbol, day) for symbol in symbols for day in days]
    reports: list[MetricsFileReport] = []
    missing: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(sync_one, s, d): (s, d) for s, d in tasks}
        for future in as_completed(futures):
            symbol, day = futures[future]
            try:
                report = future.result()
            except Exception as exc:
                print(f"[{symbol} {day}] 失败: {exc}", file=sys.stderr)
                continue
            if report is None:
                missing.append(f"{symbol} {day}")
            else:
                reports.append(report)

    reports.sort(key=lambda r: (r.symbol, r.day))
    missing.sort()
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "metrics_manifest.json").write_text(
        json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if missing:
        (meta_dir / "metrics_missing.json").write_text(
            json.dumps(missing, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"metrics 缺档 {len(missing)} 个（明细 data/meta/metrics_missing.json）", file=sys.stderr)
    return reports


def load_oi_hourly(raw_dir: Path, symbol: str, bars_index: pd.DatetimeIndex) -> pd.Series:
    """把 5 分钟 OI 聚合成小时快照，并对齐到合约 bar 的时间轴。

    每个 bar 取该小时最后一笔（00:55），时点严格早于 bar 收盘（01:00），无未来函数。
    """
    files = sorted((raw_dir / "metrics").glob(f"{symbol}-metrics-*.csv"))
    if not files:
        raise FileNotFoundError(f"缺 {symbol} metrics 原始 CSV，先运行 python -m src.oi sync")
    frames = [pd.read_csv(p, usecols=["create_time", OI_COLUMN]) for p in files]
    raw = pd.concat(frames, ignore_index=True)
    raw["create_time"] = pd.to_datetime(raw["create_time"], utc=True)
    raw[OI_COLUMN] = pd.to_numeric(raw[OI_COLUMN], errors="coerce")
    raw = raw.dropna().drop_duplicates("create_time", keep="last").sort_values("create_time")

    hourly = raw.set_index("create_time")[OI_COLUMN].resample("1h").last()
    return hourly.reindex(bars_index).astype("float64")


def add_oi_features(bars: pd.DataFrame, oi_hourly: pd.Series) -> pd.DataFrame:
    """追加 feat_oi_chg_1h（1 小时变化率）与 feat_oi_chg_24h（24 小时变化率）。"""
    out = bars.copy()
    prev = oi_hourly.shift(1)
    out["feat_oi_chg_1h"] = oi_hourly / prev.replace(0.0, np.nan) - 1.0
    prev24 = oi_hourly.shift(24)
    out["feat_oi_chg_24h"] = oi_hourly / prev24.replace(0.0, np.nan) - 1.0
    return out


def run_features(
    symbol: str,
    freq: str,
    raw_dir: Path,
    processed_dir: Path,
    meta_dir: Path,
) -> pd.DataFrame:
    """读合约 Parquet + OI 小时快照 → 追加 OI 特征 → 覆盖写回。"""
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py 生成 {path}")
    bars = pd.read_parquet(path)
    oi = load_oi_hourly(raw_dir, symbol, bars.index)
    out = add_oi_features(bars, oi)

    coverage = float(out["feat_oi_chg_1h"].notna().mean())
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / f"oi_{symbol}_{freq}.json").write_text(
        json.dumps({
            "symbol": symbol, "freq": freq,
            "n_bars": int(len(out)),
            "n_oi_valid": int(oi.notna().sum()),
            "coverage": round(coverage, 6),
            "oi_first": str(oi.dropna().index.min()), "oi_last": str(oi.dropna().index.max()),
            "chg_1h_p01": float(out["feat_oi_chg_1h"].quantile(0.01)),
            "chg_1h_p99": float(out["feat_oi_chg_1h"].quantile(0.99)),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    out.to_parquet(path)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="um 持仓量：下载 / 特征")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="下载 metrics 日档")
    p_sync.add_argument("--symbols", nargs="+", required=True)
    p_sync.add_argument("--start", required=True)
    p_sync.add_argument("--end", required=True)
    p_sync.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    p_sync.add_argument("--meta-dir", type=Path, default=Path("data/meta"))
    p_sync.add_argument("--jobs", type=int, default=8)

    p_feat = sub.add_parser("features", help="并入 OI 特征")
    p_feat.add_argument("--symbols", nargs="+", required=True)
    p_feat.add_argument("--freq", default="1h")
    p_feat.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    p_feat.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    p_feat.add_argument("--meta-dir", type=Path, default=Path("data/meta"))

    args = parser.parse_args(argv)
    proxy = os.environ.get("ARCHIVE_PROXY") or os.environ.get("BINANCE_PROXY", "")

    if args.symbols == ["config"]:
        from src.research import load_universe

        args.symbols = load_universe(Path("config/config.yaml"))

    if args.cmd == "sync":
        reports = sync(args.symbols, args.start, args.end, args.raw_dir, args.meta_dir,
                       proxy=proxy, jobs=args.jobs)
        print(f"metrics 日档：{len(reports)} 个（跳过 {sum(1 for r in reports if r.skipped)}）")
        return 0

    for symbol in args.symbols:
        try:
            out = run_features(symbol, args.freq, args.raw_dir, args.processed_dir, args.meta_dir)
        except FileNotFoundError as exc:
            print(f"[{symbol}] 跳过：{exc}")
            continue
        cov = float(out["feat_oi_chg_1h"].notna().mean())
        print(f"[{symbol}] rows={len(out)} oi_coverage={cov:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
