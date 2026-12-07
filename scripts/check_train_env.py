"""训练机自检：网络可达性、Python 依赖、本地数据完整性。

用法（Windows）:  python scripts\\check_train_env.py
用法（Linux/macOS）: python3 scripts/check_train_env.py
可选参数:          --no-net      跳过网络检查
                   --data-dir DIR 指定 data/processed 所在目录（默认脚本上一级）

只用标准库，未装任何第三方包也能跑；目的是先把"这台机器能不能拿到数据"问清楚。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 10.0
RESULTS: list[tuple[str, str, str]] = []  # (level, name, detail)
PKGS = ["pandas", "numpy", "pyarrow", "duckdb", "scipy", "scikit-learn", "pyyaml", "requests", "matplotlib"]


def record(level: str, name: str, detail: str) -> None:
    RESULTS.append((level, name, detail))
    mark = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL"}[level]
    print(f"[{mark}] {name}: {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def http_get(url: str, timeout: float = TIMEOUT) -> tuple[int, float, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "quanty-check/1.0"})
    start = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        body = resp.read(4096)
        return int(resp.status), (time.perf_counter() - start) * 1000, body


def check_system() -> None:
    section("系统")
    print(f"OS       {platform.platform()}")
    print(f"Python   {sys.version.split()[0]}  ({sys.executable})")
    print(f"CPU      {os.cpu_count()} 核")
    try:
        freemem = shutil.disk_usage(ROOT).free / 2**30
        record("PASS" if freemem > 10 else "WARN", "磁盘余量", f"{ROOT.drive or ROOT} 剩余 {freemem:.1f} GB")
    except OSError as exc:
        record("WARN", "磁盘余量", f"无法读取：{exc}")


def check_packages() -> None:
    section("Python 依赖")
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:
        record("FAIL", "importlib.metadata", "Python < 3.8，先升级")
        return
    missing = []
    for name in PKGS:
        try:
            record("PASS", name, version(name))
        except PackageNotFoundError:
            missing.append(name)
    if missing:
        record("WARN", "缺失包", f"{', '.join(missing)}（pip install -r requirements.txt）")


def load_env_proxy() -> dict[str, str]:
    """从项目 .env 读代理（这台机器的 REST 走代理，而 shell 里通常没有 HTTPS_PROXY）。"""
    env_file = ROOT / ".env"
    found: dict[str, str] = {}
    if not env_file.exists():
        return found
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key.upper().endswith("_PROXY") and value:
            found[key.upper()] = value
    for key, value in found.items():
        os.environ.setdefault(key, value)
    # 项目用自己的 BINANCE_PROXY 键；urllib 只认标准的 HTTP(S)_PROXY，这里做一次映射
    if found.get("BINANCE_PROXY"):
        os.environ.setdefault("HTTP_PROXY", found["BINANCE_PROXY"])
        os.environ.setdefault("HTTPS_PROXY", found["BINANCE_PROXY"])
    return found


def check_network() -> None:
    section("网络")
    env_proxy = load_env_proxy()
    proxies = {k: v for k, v in os.environ.items() if k.lower().endswith("_proxy")}
    print(f"代理：.env {sorted(env_proxy) or '无'} · 环境生效 {sorted(proxies) or '无'}")

    for host in ("fapi.binance.com", "data.binance.vision", "pypi.org"):
        try:
            ip = socket.gethostbyname(host)
            record("PASS", f"DNS {host}", ip)
        except OSError as exc:
            record("FAIL", f"DNS {host}", str(exc))

    targets = [
        ("Futures ping", "https://fapi.binance.com/fapi/v1/ping"),
        ("Futures 行情", "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=2"),
        ("资金费历史", "https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&limit=1"),
        ("历史数据站", "https://data.binance.vision/?prefix=data/futures/um/daily/klines/BTCUSDT/1h/"),
        ("PyPI", "https://pypi.org/simple/"),
    ]
    for label, url in targets:
        try:
            status, ms, body = http_get(url)
            level = "PASS" if status == 200 and len(body) > 0 else "WARN"
            record(level, label, f"HTTP {status} · {ms:.0f} ms · {len(body)} B")
        except urllib.error.HTTPError as exc:
            record("WARN", label, f"HTTP {exc.code}（可达但被拒）")
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as exc:
            record("FAIL", label, f"{type(exc).__name__}: {exc}")

    # 时钟偏差：签名请求要求与服务器时差 < 1000ms，> 200ms 就该校时
    try:
        _, ms, body = http_get("https://fapi.binance.com/fapi/v1/time")
        server_ms = int(json.loads(body)["serverTime"])
        skew = server_ms - int(time.time() * 1000)
        # 项目签名窗口 recv_window_ms=5000：偏差超过一半窗口就有随机 -1021 风险
        level = "PASS" if abs(skew) < 500 else ("WARN" if abs(skew) < 2500 else "FAIL")
        record(level, "时钟偏差", f"{skew:+d} ms（recvWindow=5000；≥2500ms 建议校时：w32tm /resync）")
    except Exception as exc:  # noqa: BLE001
        record("WARN", "时钟偏差", f"无法读取服务器时间：{type(exc).__name__}")


def check_data(data_dir: Path) -> None:
    section("本地训练数据")
    proc = data_dir / "1h"
    if not proc.exists():
        record("WARN", "data/processed/1h", "不存在；训练前需拷贝（约 534 MB / 97 个标的）")
        print("  拷贝清单：src/、config/、requirements.txt、data/processed/（必需）；data/news/（若用新闻闸门）")
        return
    files = sorted(proc.glob("*.parquet"))
    record("PASS" if files else "FAIL", "parquet 文件", f"{len(files)} 个 · {proc}")
    try:
        import pandas as pd  # 延迟导入：没装 pandas 也能先看网络
    except ImportError:
        record("WARN", "数据明细", "未安装 pandas，跳过行数/列检查")
        return

    rows: dict[str, int] = {}
    missing_label, latest, feat_cols = [], None, 0
    for path in files:
        try:
            df = pd.read_parquet(path, columns=None)
        except Exception as exc:  # noqa: BLE001
            record("FAIL", f"读取 {path.name}", type(exc).__name__)
            continue
        rows[path.stem] = len(df)
        if "label_ret_24" not in df.columns:
            missing_label.append(path.stem)
        if len(df):
            latest = df.index[-1] if latest is None else max(latest, df.index[-1])
        feat_cols = max(feat_cols, sum(c.startswith("feat_") for c in df.columns))

    total = sum(rows.values())
    thin = sorted((n, s) for s, n in rows.items() if n < 5000)[:10]
    print(f"总行数 {total:,} · 每标的特征列（最大）{feat_cols} · 有标签 {len(files) - len(missing_label)}/{len(files)}")
    if latest is not None:
        ts = latest.tz_localize("UTC") if latest.tzinfo is None else latest
        bj = ts.astimezone(timezone(timedelta(hours=8)))
        stale_h = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
        record("PASS" if stale_h < 48 else "WARN", "最新 K 线", f"{bj:%Y-%m-%d %H:%M} 北京 · 落后 {stale_h:.1f} 小时")
    if thin:
        record("WARN", "样本过少", ", ".join(f"{s}={n}" for n, s in thin))
    if missing_label:
        record("WARN", "缺 label_ret_24", ", ".join(sorted(missing_label)) + "（研究池外补充标的，正常）")

    # 断档：任何标的相邻两根间隔 > 3 小时的比例
    gaps = Counter()
    for path in files[:20]:
        df = pd.read_parquet(path, columns=["close"])
        if len(df) < 2:
            continue
        delta = df.index.to_series().diff().dt.total_seconds() / 3600
        gaps[path.stem] = int((delta > 3).sum())
    worst = sorted(gaps.items(), key=lambda kv: -kv[1])[:5]
    if worst and worst[0][1] > 0:
        record("WARN", "K 线断档(抽样20)", ", ".join(f"{s}:{n}" for s, n in worst if n))
    else:
        record("PASS", "K 线断档(抽样20)", "无 >3h 缺口")


def summary() -> int:
    section("结论")
    counts = Counter(level for level, _, _ in RESULTS)
    print(f"PASS {counts['PASS']} · WARN {counts['WARN']} · FAIL {counts['FAIL']}")
    fails = [f"{n}：{d}" for lv, n, d in RESULTS if lv == "FAIL"]
    if fails:
        print("需要处理：")
        for item in fails:
            print(f"  - {item}")
        return 1
    if counts["WARN"]:
        print("可运行，但上面 WARN 项建议先确认（尤其时钟偏差与数据落后）。")
    else:
        print("全部通过。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-net", action="store_true", help="跳过网络检查")
    ap.add_argument("--data-dir", default=str(ROOT / "data" / "processed"))
    args = ap.parse_args()
    print(f"训练机自检 · {datetime.now():%Y-%m-%d %H:%M:%S} · 根目录 {ROOT}")
    check_system()
    check_packages()
    if not args.no_net:
        check_network()
    check_data(Path(args.data_dir))
    return summary()


if __name__ == "__main__":
    raise SystemExit(main())
