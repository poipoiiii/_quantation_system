"""test_download.py — 归档下载与校验测试（全程桩替身，不触网）。"""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest

from src.download import (
    ArchiveDownloader,
    ArchiveFile,
    build_checksum_url,
    build_zip_url,
    expand_months,
    parse_checksum,
    sha256_of,
    verify_sha256,
)


def make_zip(path: Path, csv_name: str = "BTCUSDT-1h-2025-01.csv", content: bytes = b"a,b\n1,2\n") -> str:
    """造一个含单个 CSV 的 zip，返回其 sha256。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(csv_name, content)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestUrlBuilding:
    def test_monthly_url(self) -> None:
        url = build_zip_url(ArchiveFile("BTCUSDT", "1h", "2025-01"))
        assert url == (
            "https://data.binance.vision/data/futures/um/monthly/klines/"
            "BTCUSDT/1h/BTCUSDT-1h-2025-01.zip"
        )

    def test_daily_url_and_cm_market(self) -> None:
        url = build_zip_url(ArchiveFile("BTCUSD_PERP", "1m", "2025-01-15", market="cm", granularity="daily"))
        assert "/data/futures/cm/daily/klines/BTCUSD_PERP/1m/" in url
        assert url.endswith("BTCUSD_PERP-1m-2025-01-15.zip")

    def test_checksum_url_is_zip_plus_suffix(self) -> None:
        zip_url = build_zip_url(ArchiveFile("BTCUSDT", "1h", "2025-01"))
        assert build_checksum_url(zip_url) == zip_url + ".CHECKSUM"


class TestChecksumParsing:
    def test_standard_two_space_format(self) -> None:
        text = "3f" * 32 + "  BTCUSDT-1h-2025-01.zip\n"
        assert parse_checksum(text) == "3f" * 32

    def test_uppercase_normalized(self) -> None:
        assert parse_checksum("AB" * 32) == "ab" * 32

    @pytest.mark.parametrize("bad", ["", "not-a-hash", "abc  file.zip", "g" * 64])
    def test_invalid_checksum_rejected(self, bad: str) -> None:
        """校验文件非法必须报错，不能静默放行（agents.md §5.5）。"""
        with pytest.raises(ValueError):
            parse_checksum(bad)


class TestMonthExpansion:
    def test_inclusive_range(self) -> None:
        assert expand_months("2022-01-01", "2022-03-31") == ["2022-01", "2022-02", "2022-03"]

    def test_cross_year(self) -> None:
        assert expand_months("2024-11-20", "2025-02-01") == ["2024-11", "2024-12", "2025-01", "2025-02"]

    def test_single_month(self) -> None:
        assert expand_months("2025-01-05", "2025-01-28") == ["2025-01"]

    def test_reversed_range_rejected(self) -> None:
        with pytest.raises(ValueError):
            expand_months("2025-03-01", "2025-01-01")

    def test_bad_format_rejected(self) -> None:
        with pytest.raises(ValueError):
            expand_months("2025/01/01", "2025-02-01")


class TestSha256:
    def test_verify_roundtrip(self, tmp_path: Path) -> None:
        payload = tmp_path / "x.bin"
        payload.write_bytes(b"hello")
        expected = hashlib.sha256(b"hello").hexdigest()
        assert sha256_of(payload) == expected
        assert verify_sha256(payload, expected)
        assert verify_sha256(payload, expected.upper())

    def test_mismatch_returns_false(self, tmp_path: Path) -> None:
        payload = tmp_path / "x.bin"
        payload.write_bytes(b"tampered")
        assert not verify_sha256(payload, "0" * 64)


class TestFetchFlow:
    def _downloader(self, tmp_path: Path, checksum: str) -> ArchiveDownloader:
        dl = ArchiveDownloader(
            raw_dir=tmp_path / "raw", meta_dir=tmp_path / "meta", prefer_aria2=False,
        )
        dl.fetch_checksum = lambda url: checksum  # type: ignore[method-assign]
        return dl

    def test_download_verify_and_extract(self, tmp_path: Path) -> None:
        zip_path = tmp_path / "raw" / "archives" / "BTCUSDT-1h-2025-01.zip"
        expected = make_zip(zip_path)
        dl = self._downloader(tmp_path, expected)
        dl._download = lambda url, dest: None  # type: ignore[method-assign] 已预置文件

        report = dl.fetch(ArchiveFile("BTCUSDT", "1h", "2025-01"))
        assert report.verified and report.skipped
        assert report.sha256 == expected
        assert Path(report.csv_path).exists()
        assert Path(report.csv_path).read_bytes() == b"a,b\n1,2\n"

    def test_idempotent_skip_on_second_run(self, tmp_path: Path) -> None:
        payload = tmp_path / "src.zip"
        expected = make_zip(payload)
        dl = self._downloader(tmp_path, expected)
        calls: list[str] = []

        def fake_download(url: str, dest: Path) -> None:
            calls.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload.read_bytes())

        dl._download = fake_download  # type: ignore[method-assign]

        first = dl.fetch(ArchiveFile("BTCUSDT", "1h", "2025-01"))
        second = dl.fetch(ArchiveFile("BTCUSDT", "1h", "2025-01"))
        assert not first.skipped and second.skipped
        assert len(calls) == 1  # 第二次因校验通过而跳过

    def test_corrupted_existing_zip_is_redownloaded(self, tmp_path: Path) -> None:
        zip_path = tmp_path / "raw" / "archives" / "BTCUSDT-1h-2025-01.zip"
        expected = make_zip(zip_path)
        zip_path.write_bytes(b"corrupted")  # 篡改已有文件
        dl = self._downloader(tmp_path, expected)

        def fake_download(url: str, dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            make_zip(dest)  # 重下得到正确内容

        dl._download = fake_download  # type: ignore[method-assign]
        report = dl.fetch(ArchiveFile("BTCUSDT", "1h", "2025-01"))
        assert not report.skipped
        assert report.verified

    def test_checksum_mismatch_raises(self, tmp_path: Path) -> None:
        """摘要不符必须报错，不得把脏数据放进 raw（agents.md §5.5）。"""
        dl = self._downloader(tmp_path, "0" * 64)

        def fake_download(url: str, dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"not matching")

        dl._download = fake_download  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="SHA-256"):
            dl.fetch(ArchiveFile("BTCUSDT", "1h", "2025-01"))

    def test_zip_without_csv_raises(self, tmp_path: Path) -> None:
        zip_path = tmp_path / "raw" / "archives" / "BTCUSDT-1h-2025-01.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("readme.txt", "x")
        expected = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        dl = self._downloader(tmp_path, expected)
        dl._download = lambda url, dest: None  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="CSV"):
            dl.fetch(ArchiveFile("BTCUSDT", "1h", "2025-01"))


class TestDownloaderSelection:
    def test_requests_used_when_forced(self, tmp_path: Path) -> None:
        dl = ArchiveDownloader(tmp_path, tmp_path, prefer_aria2=False)
        assert dl.downloader_name == "requests"
