"""basis.py — 现货/合约基差特征（辅助信息源，不做标签）。

红线对应（agents.md）：
- §3 批量历史只走 data.binance.vision，现货档在 data/spot/monthly/klines；
- §5.5 每个 zip 下载后必须比对 SHA-256，缺档要记录而非静默跳过；
- §5.1 行 T 的基差只能用 T 时刻的收盘价，现货与合约按 open_time 精确对齐，不插值；
- §-1 所有落盘在 d:/Quanty 下，禁止写 C 盘。

基差 = (perp_close − spot_close) / spot_close，逐标的变化，可进截面。
资金费率已被证伪（见 data/meta/pre_registration_funding24.json），基差与其高度共线，
所以本模块的第一产出不是 IC，而是与 feat_fund_* / feat_vol_20 的截面相关矩阵。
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

from src.download import expand_months, parse_checksum, verify_sha256
from src.ingest import read_klines_csv

SPOT_BASE_URL = "https://data.binance.vision"
ZSCORE_WINDOW_H = 720


@dataclass(frozen=True)
class SpotFileReport:
    """单个现货月档的下载审计记录。"""

    symbol: str
    period: str
    zip_path: str
    size_bytes: int
    sha256: str
    skipped: bool
    verified: bool


def build_spot_url(symbol: str, interval: str, period: str,
                   base_url: str = SPOT_BASE_URL) -> str:
    """现货月档地址：.../data/spot/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2025-01.zip。"""
    return (
        f"{base_url}/data/spot/monthly/klines/{symbol}/{interval}/"
        f"{symbol}-{interval}-{period}.zip"
    )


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
    tmp.replace(dest)  # 原子落盘


def sync(
    symbols: list[str],
    start: str,
    end: str,
    raw_dir: Path,
    meta_dir: Path,
    interval: str = "1h",
    base_url: str = SPOT_BASE_URL,
    proxy: str = "",
    jobs: int = 6,
) -> list[SpotFileReport]:
    """按月下载现货 K 线归档 + 校验 + 解包。已校验则跳过（幂等）。

    现货市场没有 1000SHIBUSDT 这类合约专用代码，缺档是正常情况，记录而非失败。
    """
    months = expand_months(start, end)
    spot_dir = raw_dir / "spot"
    zip_dir = spot_dir / "archives"
    spot_dir.mkdir(parents=True, exist_ok=True)
    zip_dir.mkdir(parents=True, exist_ok=True)
    local = threading.local()

    def get_session():
        sess = getattr(local, "session", None)
        if sess is None:
            sess = _session(proxy)
            local.session = sess
        return sess

    def sync_one(symbol: str, period: str) -> SpotFileReport | None:
        session = get_session()
        url = build_spot_url(symbol, interval, period, base_url=base_url)
        resp = session.get(url + ".CHECKSUM", timeout=60)
        if resp.status_code == 404:
            return None  # 现货无此标的：记录，不制造空文件
        resp.raise_for_status()
        expected = parse_checksum(resp.text)

        zip_path = zip_dir / f"{symbol}-{interval}-{period}.zip"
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
            (spot_dir / f"{symbol}-{interval}-{period}.csv").write_bytes(zf.read(name))

        return SpotFileReport(
            symbol=symbol, period=period, zip_path=str(zip_path),
            size_bytes=zip_path.stat().st_size, sha256=expected,
            skipped=skipped, verified=True,
        )

    tasks = [(symbol, period) for symbol in symbols for period in months]
    reports: list[SpotFileReport] = []
    missing: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(sync_one, s, p): (s, p) for s, p in tasks}
        for future in as_completed(futures):
            symbol, period = futures[future]
            try:
                report = future.result()
            except Exception as exc:  # 单档失败不中断整批
                print(f"[{symbol} {period}] 失败: {exc}", file=sys.stderr)
                continue
            if report is None:
                missing.append(f"{symbol} {period}")
            else:
                reports.append(report)

    reports.sort(key=lambda r: (r.symbol, r.period))
    missing.sort()
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "spot_manifest.json").write_text(
        json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if missing:
        (meta_dir / "spot_missing.json").write_text(
            json.dumps(missing, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"现货缺档 {len(missing)} 个（明细 data/meta/spot_missing.json）", file=sys.stderr)
    return reports


def _normalize_timestamps(values: pd.Series) -> pd.Series:
    """把 open_time 统一成毫秒。

    Binance 现货 K 线自 2025-01-01 起把时间戳单位从毫秒改成微秒（合约仍是毫秒），
    直接按毫秒解析会得到公元 57000 年，与合约完全对不上。
    """
    ms = pd.to_numeric(values, errors="raise").astype("int64")
    micro = ms >= 100_000_000_000_000  # 1e14 ms ≈ 公元 5138 年，只可能是微秒
    return ms.where(~micro, ms // 1_000)


def load_spot_close(raw_dir: Path, symbol: str, interval: str) -> pd.Series:
    """合并该标的现货月档 → UTC 索引的收盘价序列（去重、不插值）。"""
    files = sorted((raw_dir / "spot").glob(f"{symbol}-{interval}-*.csv"))
    if not files:
        raise FileNotFoundError(f"缺 {symbol} 现货原始 CSV，先运行 python -m src.basis sync")
    frames = [read_klines_csv(p) for p in files]
    raw = pd.concat(frames, ignore_index=True)
    raw["open_time"] = _normalize_timestamps(raw["open_time"])
    raw["close"] = pd.to_numeric(raw["close"], errors="raise").astype("float64")
    raw = raw.drop_duplicates("open_time", keep="first").sort_values("open_time")
    idx = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    return pd.Series(raw["close"].to_numpy(), index=idx, name="spot_close")


def add_basis_features(
    bars: pd.DataFrame,
    spot_close: pd.Series,
    zscore_window_h: int = ZSCORE_WINDOW_H,
) -> pd.DataFrame:
    """在合约 K 线上追加 feat_basis / feat_basis_z30d。

    按 open_time 精确对齐：现货缺该时刻就记 NaN，禁止 ffill 或插值（红线 10）。
    """
    out = bars.copy()
    aligned = spot_close.reindex(bars.index)
    basis = (out["close"] - aligned) / aligned.replace(0.0, np.nan)
    out["feat_basis"] = basis

    open_ms = np.asarray(bars.index.as_unit("ms").asi8, dtype="int64")
    step = int(np.median(np.diff(open_ms))) if len(open_ms) > 1 else 3_600_000
    window = max(2, int(round(zscore_window_h * 3_600_000 / step)))
    mean = basis.rolling(window, min_periods=window).mean()
    std = basis.rolling(window, min_periods=window).std(ddof=0)
    basis_z = (basis - mean) / std.replace(0.0, np.nan)
    out[f"feat_basis_z{zscore_window_h // 24}d"] = basis_z
    # 预登记方向（data/meta/pre_registration_basis.json）：基差越高 = 多头越拥挤 →
    # 前向收益越低，所以取反后才应是正向 IC。符号在看任何 IC 之前固定。
    out["feat_basis_inv"] = -basis_z
    return out


def run_features(
    symbol: str,
    freq: str,
    raw_dir: Path,
    processed_dir: Path,
    meta_dir: Path,
) -> pd.DataFrame:
    """读合约 Parquet + 现货收盘价 → 追加基差特征 → 覆盖写回。"""
    path = processed_dir / freq / f"{symbol}.parquet"
    if not path.exists():
        raise FileNotFoundError(f"先运行 src/ingest.py 生成 {path}")
    bars = pd.read_parquet(path)
    spot = load_spot_close(raw_dir, symbol, freq)
    out = add_basis_features(bars, spot)

    coverage = float(out["feat_basis"].notna().mean())
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / f"basis_{symbol}_{freq}.json").write_text(
        json.dumps({
            "symbol": symbol, "freq": freq,
            "n_bars": int(len(out)),
            "n_basis_valid": int(out["feat_basis"].notna().sum()),
            "coverage": round(coverage, 6),
            "spot_first": str(spot.index.min()), "spot_last": str(spot.index.max()),
            "basis_median": float(out["feat_basis"].median()),
            "basis_p01": float(out["feat_basis"].quantile(0.01)),
            "basis_p99": float(out["feat_basis"].quantile(0.99)),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    out.to_parquet(path)
    return out


def cross_sectional_corr_matrix(
    frames: dict[str, pd.DataFrame],
    columns: list[str],
    min_symbols: int,
    tradable: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """两两截面 Spearman 相关的均值矩阵。

    复用 research.cross_sectional_ic：把「另一个特征」当标签，得到的就是两特征的
    逐截面秩相关。返回 (矩阵, 每列实际参与的标的数)。
    """
    from src.research import build_panel, cross_sectional_ic

    usable = {c: [s for s, df in frames.items() if c in df.columns] for c in columns}
    coverage = {c: len(v) for c, v in usable.items()}
    mat = pd.DataFrame(np.nan, index=columns, columns=columns, dtype="float64")
    for i, a in enumerate(columns):
        mat.loc[a, a] = 1.0
        for b in columns[i + 1:]:
            shared = sorted(set(usable[a]) & set(usable[b]))
            if len(shared) < min_symbols:
                continue
            sub = {s: frames[s] for s in shared}
            panel_a = build_panel(sub, a)
            panel_b = build_panel(sub, b)
            ic, _ = cross_sectional_ic(panel_a, panel_b, min_symbols, tradable)
            val = float(ic.dropna().mean()) if ic.notna().any() else float("nan")
            mat.loc[a, b] = mat.loc[b, a] = val
    return mat, coverage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="现货/合约基差：下载 / 特征 / 截面相关")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="下载现货月档")
    p_sync.add_argument("--symbols", nargs="+", required=True)
    p_sync.add_argument("--start", required=True)
    p_sync.add_argument("--end", required=True)
    p_sync.add_argument("--interval", default="1h")
    p_sync.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    p_sync.add_argument("--meta-dir", type=Path, default=Path("data/meta"))
    p_sync.add_argument("--jobs", type=int, default=6)

    p_feat = sub.add_parser("features", help="并入基差特征")
    p_feat.add_argument("--symbols", nargs="+", required=True)
    p_feat.add_argument("--freq", default="1h")
    p_feat.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    p_feat.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    p_feat.add_argument("--meta-dir", type=Path, default=Path("data/meta"))

    p_corr = sub.add_parser("corr", help="基差与既有因子的截面相关矩阵")
    p_corr.add_argument("--symbols", nargs="+", required=True)
    p_corr.add_argument("--freq", default="1h")
    p_corr.add_argument("--min-symbols", type=int, default=20)
    p_corr.add_argument("--processed-dir", type=Path, default=Path("data/processed"))
    p_corr.add_argument("--experiments-dir", type=Path, default=Path("experiments"))
    p_corr.add_argument(
        "--columns", nargs="+",
        default=["feat_basis", "feat_basis_z30d", "feat_fund_last",
                 "feat_fund_cum_24h", "feat_vol_20"],
    )

    args = parser.parse_args(argv)
    proxy = os.environ.get("ARCHIVE_PROXY") or os.environ.get("BINANCE_PROXY", "")
    if args.symbols == ["config"]:
        from src.research import load_universe

        args.symbols = load_universe(Path("config/config.yaml"))

    if args.cmd == "sync":
        reports = sync(args.symbols, args.start, args.end, args.raw_dir, args.meta_dir,
                       interval=args.interval, proxy=proxy, jobs=args.jobs)
        print(f"现货月档：{len(reports)} 个（跳过 {sum(1 for r in reports if r.skipped)}）")
        return 0

    if args.cmd == "features":
        for symbol in args.symbols:
            try:
                out = run_features(symbol, args.freq, args.raw_dir,
                                   args.processed_dir, args.meta_dir)
            except FileNotFoundError as exc:
                print(f"[{symbol}] 跳过：{exc}")
                continue
            cov = float(out["feat_basis"].notna().mean())
            print(f"[{symbol}] rows={len(out)} basis_coverage={cov:.3f}")
        return 0

    symbols = args.symbols
    frames: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = args.processed_dir / args.freq / f"{symbol}.parquet"
        if not path.exists():
            continue
        df = pd.read_parquet(path)
        if "volume" not in df.columns:
            continue
        keep = [c for c in df.columns if c.startswith("feat_") or c in ("volume",)]
        frames[symbol] = df.loc[:, keep]

    from src.research import build_panel, build_tradable_panel

    tradable = build_tradable_panel(build_panel(frames, "volume"))
    mat, coverage = cross_sectional_corr_matrix(frames, args.columns, args.min_symbols, tradable)

    print("截面 Spearman 相关均值（每截面内 92 标的秩相关，再对 1D 均值）")
    print(mat.round(3).to_string())
    print("参与标的数:", coverage)

    args.experiments_dir.mkdir(parents=True, exist_ok=True)
    (args.experiments_dir / f"basis_corr_{args.freq}.json").write_text(
        json.dumps({
            "columns": args.columns,
            "min_symbols": args.min_symbols,
            "coverage_symbols": coverage,
            "matrix": {a: {b: (None if pd.isna(mat.loc[a, b]) else round(float(mat.loc[a, b]), 6))
                           for b in args.columns} for a in args.columns},
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
