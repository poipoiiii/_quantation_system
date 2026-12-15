"""altfeed.py — 币安 U 本位 1m K 线 WebSocket 行情源（山寨异动专用）。

为什么要它：REST 拉 50 个标的的 1m K 线，最快只能到 3 秒（weight 预算）；
WebSocket 的 `@kline_1m` 推送约 250ms~1s，且几乎不消耗 weight，可以把触发压到 1 秒。

为什么不直接用 websockets 库：本机直连 fstream 会被重置，只能走本机 HTTP 代理；
实测 websockets 自带的 http-proxy 通道对 fstream 会一直握手超时，而手工
CONNECT + TLS + Upgrade 能在 1 秒内拿到 101。所以这里自己实现一个最小的
单向 WS 客户端（只收文本帧、只回 pong），不依赖第三方 WS 库。

职责边界：
- 只维护「当前涨幅榜标的」的最近 N 根 1m K 线（含正在走的那根），供 altcoin 判定；
- 断线自动重连；标的池变化时重连并补种历史；
- 连接或数据不新鲜时 `frame()` 返回 None，调用方回落到 REST，不会拿旧价当实时价。

本模块不落盘、不下单。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable
from urllib.parse import urlparse

import pandas as pd

from src.api_client import BinanceFuturesClient

WS_HOST = "fstream.binance.com"
WS_PORT = 443
SEED_LIMIT = 70          # 首次连接时用 REST 补种的根数
STALE_MS = 15_000        # 单个标的超过 15 秒没有推送就视为不新鲜
KEEP_BARS = 80           # 每个标的保留的 1m 根数
KEEP_FAST = 120          # 每个标的保留的 5s 根数（约 10 分钟）
FAST_MS = 5_000          # 快速通道的 5 秒桶
COLUMNS = ["open_time", "open", "high", "low", "close", "volume"]
FAST_COLUMNS = [
    "open_time", "open", "high", "low", "close", "volume",
    "buy_vol", "sell_vol", "max_trade", "trades",
]


class AltFeed:
    """常驻 WS 客户端；一个连接订阅全部标的的 1m K 线。"""

    def __init__(self) -> None:
        self._symbols: list[str] = []
        self._bars: dict[str, dict[int, dict[str, Any]]] = {}
        self._fast: dict[str, dict[int, dict[str, Any]]] = {}
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()
        self._wake = asyncio.Event()
        self._connected = False
        self._live = False
        self._task: asyncio.Task | None = None
        self._client: BinanceFuturesClient | None = None
        self.last_error = ""

    # ---- 对外接口 ------------------------------------------------------

    def set_symbols(self, symbols: Iterable[str]) -> None:
        """更新标的池；有变化时唤醒主循环重连并补种。"""
        new = sorted({str(s).upper() for s in symbols if s})
        if new != self._symbols:
            self._symbols = new
            self._wake.set()

    def symbols(self) -> list[str]:
        return list(self._symbols)

    def ready(self) -> bool:
        # 只有「连上且真的收到过帧」才算 WS 可用；只连上但没数据时仍回落 REST
        return bool(self._connected and self._live)

    def frame(self, symbol: str) -> pd.DataFrame | None:
        """该标的最近的 1m K 线（含未收盘的那根）；不新鲜返回 None。"""
        sym = str(symbol).upper()
        now = int(time.time() * 1000)
        with self._lock:
            seen = int(self._seen.get(sym) or 0)
            table = self._bars.get(sym)
            if not table or now - seen > STALE_MS:
                return None
            rows = [table[t] for t in sorted(table)]
        return pd.DataFrame(rows, columns=COLUMNS)

    def fast_frame(self, symbol: str) -> pd.DataFrame | None:
        """该标的最近的 5s K 线（含未收盘），供快速通道判定；数据不足/不新鲜返回 None。"""
        sym = str(symbol).upper()
        now = int(time.time() * 1000)
        with self._lock:
            seen = int(self._seen.get(sym) or 0)
            table = self._fast.get(sym)
            if not table or now - seen > STALE_MS:
                return None
            rows = [table[t] for t in sorted(table)]
        return pd.DataFrame(rows, columns=FAST_COLUMNS)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    # ---- 内部：行情与种子 ----------------------------------------------

    def _path(self, symbols: list[str]) -> str:
        # 实测本机 kline / aggTrade / ticker 流都被静默（只回订阅 ack），
        # 只有逐笔 @trade 有推送；所以订阅逐笔成交，自己聚合成 1m K 线。
        streams = "/".join(f"{s.lower()}@trade" for s in symbols)
        return f"/stream?streams={streams}"

    def _seed(self, symbols: list[str]) -> None:
        """用 REST 补种历史：WS 只推当前 bar，没有历史就算不出量比与突破。"""
        if self._client is None:
            self._client = BinanceFuturesClient.from_env(max_retries=2, timeout_s=10)
        client = self._client
        with self._lock:
            missing = [s for s in symbols if not self._bars.get(s)]
        if not missing:
            return

        def fetch(sym: str) -> tuple[str, pd.DataFrame | None]:
            try:
                return sym, client.fetch_latest_klines(sym, "1m", limit=SEED_LIMIT)
            except Exception:
                return sym, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(fetch, missing))
        now = int(time.time() * 1000)
        with self._lock:
            for sym, frame in results:
                if frame is None or frame.empty:
                    continue
                table: dict[int, dict[str, Any]] = {}
                for row in frame.itertuples(index=False):
                    t = int(row.open_time)
                    # 种子只要已收盘的 bar；正在走的那根交给逐笔成交从零重建，
                    # 否则会把 REST 的累计成交量与逐笔成交量重复相加。
                    if t + 60_000 > now:
                        continue
                    table[t] = {
                        "open_time": t,
                        "open": float(row.open),
                        "high": float(row.high),
                        "low": float(row.low),
                        "close": float(row.close),
                        "volume": float(row.volume),
                    }
                self._bars[sym] = {t: table[t] for t in sorted(table)[-KEEP_BARS:]}
                self._seen[sym] = now

    def _handle(self, raw: str) -> None:
        """逐笔成交 → 1m OHLCV。Binance 的 kline 流在本机被静默，只能自己聚合。"""
        try:
            msg = json.loads(raw)
            data = msg.get("data") or msg
            if str(data.get("e") or "") != "trade":
                return
            sym = str(data.get("s") or "").upper()
            price = float(data["p"])
            qty = float(data["q"])
            ts = int(data.get("T") or data.get("E") or time.time() * 1000)
            # m=True 表示买方是 maker，即这笔是主动卖；m=False 是主动买
            is_buy = not bool(data.get("m"))
        except (ValueError, KeyError, TypeError):
            return
        bucket = (ts // 60_000) * 60_000
        fast_bucket = (ts // FAST_MS) * FAST_MS
        with self._lock:
            table = self._bars.setdefault(sym, {})
            bar = table.get(bucket)
            if bar is None:
                table[bucket] = {
                    "open_time": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": qty,
                }
            else:
                bar["high"] = max(bar["high"], price)
                bar["low"] = min(bar["low"], price)
                bar["close"] = price
                bar["volume"] += qty
            if len(table) > KEEP_BARS:
                for old in sorted(table)[:-KEEP_BARS]:
                    table.pop(old, None)

            # 同一批逐笔再聚合成 5s bar：快速通道用它判断放量/主动买/单笔集中度
            ftable = self._fast.setdefault(sym, {})
            fbar = ftable.get(fast_bucket)
            if fbar is None:
                ftable[fast_bucket] = {
                    "open_time": fast_bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": qty,
                    "buy_vol": qty if is_buy else 0.0,
                    "sell_vol": 0.0 if is_buy else qty,
                    "max_trade": qty,
                    "trades": 1,
                }
            else:
                fbar["high"] = max(fbar["high"], price)
                fbar["low"] = min(fbar["low"], price)
                fbar["close"] = price
                fbar["volume"] += qty
                if is_buy:
                    fbar["buy_vol"] += qty
                else:
                    fbar["sell_vol"] += qty
                fbar["max_trade"] = max(fbar["max_trade"], qty)
                fbar["trades"] += 1
            if len(ftable) > KEEP_FAST:
                for old in sorted(ftable)[:-KEEP_FAST]:
                    ftable.pop(old, None)
            self._seen[sym] = int(time.time() * 1000)
        self._live = True

    # ---- 内部：最小 WS 客户端 ------------------------------------------

    @staticmethod
    def _proxy() -> tuple[str, int] | None:
        raw = (os.environ.get("BINANCE_WS_PROXY") or "").strip()
        if not raw:
            return None
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        if not parsed.hostname:
            return None
        return parsed.hostname, int(parsed.port or 80)

    async def _read_headers(self, reader: asyncio.StreamReader) -> bytes:
        """逐字节读到空行：一次 read(n) 会把紧随响应头的 WS 帧一起吞掉，导致解帧错位。"""
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = await reader.read(1)
            if not chunk:
                raise ConnectionError("连接在响应头之前关闭")
            data += chunk
            if len(data) > 65536:
                raise ConnectionError("响应头过长")
        return data

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """直连或经 HTTP 代理建立到 fstream 的 TLS 连接，并完成 WS 升级。"""
        proxy = self._proxy()
        if proxy:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(proxy[0], proxy[1]), timeout=10,
            )
            writer.write(
                f"CONNECT {WS_HOST}:{WS_PORT} HTTP/1.1\r\n"
                f"Host: {WS_HOST}:{WS_PORT}\r\n"
                "Proxy-Connection: Keep-Alive\r\n\r\n".encode()
            )
            await writer.drain()
            head = await asyncio.wait_for(self._read_headers(reader), timeout=10)
            if b" 200 " not in head.split(b"\r\n", 1)[0]:
                raise ConnectionError(f"代理拒绝 CONNECT：{head[:80]!r}")
        else:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(WS_HOST, WS_PORT), timeout=10,
            )

        ctx = ssl.create_default_context()
        await writer.start_tls(ctx, server_hostname=WS_HOST, ssl_handshake_timeout=10)

        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(
            (
                f"GET {self._path(list(self._symbols))} HTTP/1.1\r\n"
                f"Host: {WS_HOST}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        head = await asyncio.wait_for(self._read_headers(reader), timeout=10)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"WS 升级失败：{head[:120]!r}")
        return reader, writer

    @staticmethod
    async def _read_frame(reader: asyncio.StreamReader) -> tuple[bool, int, bytes]:
        head = await reader.readexactly(2)
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = int.from_bytes(await reader.readexactly(2), "big")
        elif length == 127:
            length = int.from_bytes(await reader.readexactly(8), "big")
        mask = await reader.readexactly(4) if masked else b""
        payload = await reader.readexactly(length)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    @staticmethod
    def _send_pong(writer: asyncio.StreamWriter, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        header = bytes([0x8A])  # FIN + pong
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            header += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        writer.write(header + mask + masked)

    async def _listen(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        buf = bytearray()
        while True:
            if self._wake.is_set():
                return
            try:
                fin, opcode, payload = await asyncio.wait_for(
                    self._read_frame(reader), timeout=15,
                )
            except asyncio.TimeoutError:
                return  # 15 秒没有任何帧：当作连接已死，重连
            if opcode == 0x9:  # ping
                self._send_pong(writer, payload)
                await writer.drain()
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                return
            if opcode in (0x1, 0x0):  # text / continuation
                buf.extend(payload)
                if fin:
                    try:
                        self._handle(buf.decode("utf-8", errors="replace"))
                    except Exception:
                        pass
                    buf.clear()
                continue
            if opcode in (0x2,):  # binary：忽略
                buf.clear()

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            symbols = list(self._symbols)
            if not symbols:
                await asyncio.sleep(1.0)
                continue
            writer = None
            try:
                await asyncio.to_thread(self._seed, symbols)
                reader, writer = await self._connect()
                self._connected = True
                self._live = False
                self.last_error = ""
                await self._listen(reader, writer)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(2.0)
            finally:
                self._connected = False
                self._live = False
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:
                        pass
