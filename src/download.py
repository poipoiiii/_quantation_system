"""download.py — 归档站月档下载 + SHA-256 校验 + 解包。

红线对应（agents.md）：
- §3：批量历史训练集唯一主来源是 data.binance.vision，禁止用 REST 翻页抓长历史；
- §5.5：每个 zip 下载后必须比对 SHA-256，缺失校验文件视为失败；
- §-1：所有落盘在 d:/Quanty 下，禁止写 C 盘；
- §4：同输入重复运行结果一致（幂等：已存在且校验通过则跳过）。

下载器：优先 aria2c（并行续传），未安装时自动降级为 requests 流式下载。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from pathlib import Path

import requests

ARCHIVE_BASE_URL = "https://data.binance.vision"
DEFAULT_MARKET = "um"

# 归档站支持的周期（与 ingest.FREQ_MS 保持一致的子集 + 更长周期）
ARCHIVE_INTERVALS: tuple[str, ...] = (
    "1m", "3m", "5m", "15m", "30m",
    "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w", "1mo",
)

CHUNK_SIZE = 1 << 20  # 1 MiB


@dataclass(frozen=True)
class ArchiveFile:
    """一个归档 zip 的完整标识。period 月档为 YYYY-MM，日档为 YYYY-MM-DD。"""

    symbol: str
    interval: str
    period: str
    market: str = DEFAULT_MARKET
    granularity: str = "monthly"  # monthly | daily

    @property
    def filename(self) -> str:
        return f"{self.symbol}-{self.interval}-{self.period}.zip"


@dataclass(frozen=True)
class DownloadReport:
    """单文件下载审计记录。"""

    symbol: str
    interval: str
    period: str
    zip_path: str
    csv_path: str | None
    size_bytes: int
    sha256: str
    skipped: bool
    verified: bool


def build_zip_url(archive: ArchiveFile, base_url: str = ARCHIVE_BASE_URL) -> str:
    """拼接归档 zip 的下载地址。

    形如 {base}/data/futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2025-01.zip
    """
    return (
        f"{base_url}/data/futures/{archive.market}/{archive.granularity}/klines/"
        f"{archive.symbol}/{archive.interval}/{archive.filename}"
    )


def build_checksum_url(zip_url: str) -> str:
    """归档站每个 zip 旁有同名 .CHECKSUM，内容为 `<sha256>  <filename>`。"""
    return zip_url + ".CHECKSUM"


def parse_checksum(text: str) -> str:
    """从 .CHECKSUM 内容解析小写 sha256；格式不符即报错，不静默放行。"""
    token = text.strip().split()[0] if text.strip() else ""
    if len(token) != 64 or any(c not in "0123456789abcdefABCDEF" for c in token):
        raise ValueError(f"CHECKSUM 内容非法：{text[:80]!r}")
    return token.lower()


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected: str) -> bool:
    """比对文件摘要；不一致返回 False，由调用方决定是否重下。"""
    return sha256_of(path) == expected.lower()


def expand_months(start: str, end: str) -> list[str]:
    """把 YYYY-MM-DD 起止日期展开成 YYYY-MM 列表（含首尾月份）。"""
    start_ts = _parse_date(start)
    end_ts = _parse_date(end)
    if start_ts > end_ts:
        raise ValueError(f"start {start} 晚于 end {end}")
    months: list[str] = []
    y, m = start_ts.year, start_ts.month
    while (y, m) <= (end_ts.year, end_ts.month):
        months.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return months


def _parse_date(text: str):
    from datetime import date

    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"日期格式必须是 YYYY-MM-DD：{text!r}") from exc


def _with_retry(fn, attempts: int = 3, base_sleep_s: float = 1.0):
    """外部 I/O 重试 + 指数退避（agents.md §4）。

    只对网络类异常重试；校验失败、结构异常等确定性错误立即抛出，避免把脏数据当抖动重试。
    """
    for i in range(attempts):
        try:
            return fn()
        except requests.RequestException:
            if i == attempts - 1:
                raise
            time.sleep(base_sleep_s * (2 ** i))
    raise AssertionError("unreachable")


class ArchiveDownloader:
    """归档下载器：aria2c 可选加速，requests 兜底；强制 SHA-256 校验。"""

    def __init__(
        self,
        raw_dir: Path,
        meta_dir: Path,
        timeout_s: int = 60,
        proxy: str = "",
        prefer_aria2: bool = True,
    ) -> None:
        self.raw_dir = raw_dir
        self.meta_dir = meta_dir
        self.zip_dir = raw_dir / "archives"
        self.timeout_s = timeout_s
        self._proxy = proxy
        self._local = threading.local()
        self._aria2 = shutil.which("aria2c") if prefer_aria2 else None

    @property
    def session(self) -> requests.Session:
        """每线程一个 Session：requests.Session 连接池不保证线程安全，并发下必须隔离。"""
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            if self._proxy:
                sess.proxies = {"http": self._proxy, "https": self._proxy}
            self._local.session = sess
        return sess

    @property
    def downloader_name(self) -> str:
        return "aria2c" if self._aria2 else "requests"

    # ---- 网络 ---------------------------------------------------------------

    def fetch_checksum(self, zip_url: str) -> str:
        def call() -> str:
            resp = self.session.get(build_checksum_url(zip_url), timeout=self.timeout_s)
            resp.raise_for_status()
            return parse_checksum(resp.text)

        return _with_retry(call)

    def _download_requests(self, url: str, dest: Path) -> None:
        tmp = dest.with_suffix(dest.suffix + ".part")
        with self.session.get(url, timeout=self.timeout_s, stream=True) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as f:
                for chunk in resp.iter_content(CHUNK_SIZE):
                    if chunk:
                        f.write(chunk)
        tmp.replace(dest)  # 原子落盘，中断不留半截文件

    def _download_aria2(self, url: str, dest: Path) -> None:
        cmd = [
            self._aria2, "--continue=true", "--max-connection-per-server=8",
            "--split=8", "--min-split-size=1M", "--quiet=true",
            "--dir", str(dest.parent), "--out", dest.name, url,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"aria2c 下载失败（{result.returncode}）：{result.stderr.strip()[:200]}")

    def _download(self, url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        runner = self._download_aria2 if self._aria2 else self._download_requests
        _with_retry(lambda: runner(url, dest))

    # ---- 主流程 -------------------------------------------------------------

    def fetch(self, archive: ArchiveFile, base_url: str = ARCHIVE_BASE_URL) -> DownloadReport:
        """下载 + 校验 + 解包。已存在且校验通过则跳过（幂等）。"""
        zip_url = build_zip_url(archive, base_url)
        zip_path = self.zip_dir / archive.filename
        expected = self.fetch_checksum(zip_url)

        skipped = False
        if zip_path.exists() and verify_sha256(zip_path, expected):
            skipped = True
        else:
            if zip_path.exists():
                zip_path.unlink()  # 摘要不符视为脏文件，重下而不是复用
            self._download(zip_url, zip_path)

        if not verify_sha256(zip_path, expected):
            raise RuntimeError(
                f"{archive.filename} SHA-256 校验失败；归档必须校验通过才可用（agents.md §5.5）"
            )

        csv_path = self._extract(zip_path)
        return DownloadReport(
            symbol=archive.symbol,
            interval=archive.interval,
            period=archive.period,
            zip_path=str(zip_path),
            csv_path=str(csv_path) if csv_path else None,
            size_bytes=zip_path.stat().st_size,
            sha256=expected,
            skipped=skipped,
            verified=True,
        )

    def _extract(self, zip_path: Path) -> Path | None:
        """解包到 data/raw/，供 ingest.py 读取；不解压到 raw 之外的位置。"""
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not names:
                raise RuntimeError(f"{zip_path.name} 内无 CSV，归档结构异常")
            target_name = Path(names[0]).name
            target = self.raw_dir / target_name
            with zf.open(names[0]) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        return target


def write_manifest(reports: list[DownloadReport], meta_dir: Path, filename: str = "download_manifest.json") -> Path:
    """审计清单落盘 data/meta/，禁止只留结论（agents.md §5.11）。"""
    meta_dir.mkdir(parents=True, exist_ok=True)
    path = meta_dir / filename
    path.write_text(
        json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="归档站月档下载 + SHA-256 校验 + 解包")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--freq", default="1h", choices=ARCHIVE_INTERVALS)
    parser.add_argument("--start", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD")
    parser.add_argument("--market", default=DEFAULT_MARKET, choices=("um", "cm"))
    parser.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    parser.add_argument("--meta-dir", type=Path, default=Path("data/meta"))
    parser.add_argument("--base-url", default=ARCHIVE_BASE_URL)
    parser.add_argument("--no-aria2", action="store_true", help="强制用 requests 下载")
    parser.add_argument("--jobs", type=int, default=6, help="并发下载档数（网络受限时调小）")
    args = parser.parse_args()

    proxy = ""
    try:
        from dotenv import load_dotenv
        import os

        load_dotenv()
        proxy = os.environ.get("ARCHIVE_PROXY") or os.environ.get("BINANCE_PROXY", "")
    except ImportError:
        pass

    downloader = ArchiveDownloader(
        raw_dir=args.raw_dir, meta_dir=args.meta_dir,
        proxy=proxy, prefer_aria2=not args.no_aria2,
    )
    print(f"下载器: {downloader.downloader_name} | 落盘: {args.raw_dir.resolve()}")

    months = expand_months(args.start, args.end)
    tasks = [(symbol, period) for symbol in args.symbols for period in months]
    reports: list[DownloadReport] = []
    failures: list[str] = []
    done = 0

    def fetch_one(task: tuple[str, str]) -> DownloadReport:
        symbol, period = task
        return downloader.fetch(ArchiveFile(symbol, args.freq, period, args.market), args.base_url)

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(fetch_one, task): task for task in tasks}
        for future in as_completed(futures):
            symbol, period = futures[future]
            try:
                report = future.result()
            except Exception as exc:  # 单档失败不中断整批，但必须记录并最终非零退出
                print(f"[{symbol} {period}] 失败: {exc}", file=sys.stderr)
                failures.append(f"{symbol} {period}: {exc}")
                continue
            reports.append(report)
            done += 1
            flag = "跳过（已校验）" if report.skipped else "下载"
            print(f"[{symbol} {period}] {flag} {report.size_bytes} B "
                  f"sha256={report.sha256[:12]}… [{done}/{len(tasks)}]")

    # 并发完成顺序不确定；按符号+月份排序，保证同输入重复运行清单逐位一致（幂等）
    reports.sort(key=lambda r: (r.symbol, r.period))
    manifest = write_manifest(reports, args.meta_dir)
    print(f"清单: {manifest} | 成功 {len(reports)} / 失败 {len(failures)}")
    if failures:
        print("存在失败档；按 agents.md §5.5，断档必须显式暴露，不得静默跳过。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
