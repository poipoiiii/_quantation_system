"""api_client.py — 币安官方 REST（USDT-M 合约）最小客户端。

定位（agents.md §3）：只做「补最近几天缺口」的 REST 数据通道，
禁止用它翻页抓长历史——长历史一律走 data.binance.vision 归档月档。

密钥纪律（agents.md §4）：密钥只从环境变量 / .env 读取，
禁止出现在 config.yaml、代码或仓库任何位置。

限频纪律（agents.md §5.4）：weight 是整 IP 共享预算；
429 按官方 Retry-After 退避，-1003 指数退避，持续触发升级 418 封 IP。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import random
import time
import urllib.parse
from dataclasses import dataclass, replace

import pandas as pd
import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - python-dotenv 未安装时降级为纯环境变量
    load_dotenv = None

DAY_MS = 86_400_000
KLINE_LIMIT_MAX = 1500          # Binance 合约 klines 单次上限（agents.md §3）
WEIGHT_LIMIT_1M = 2400          # UM+CM 共享池
WEIGHT_SAFETY_MARGIN = 400      # 预留给账户/下单类调用，本客户端只管数据


@dataclass(frozen=True)
class BinanceConfig:
    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://fapi.binance.com"
    recv_window_ms: int = 5_000
    max_patch_days: int = 5        # agents.md §5.3：REST 只补洞
    max_retries: int = 5
    timeout_s: int = 15
    proxy: str = ""                # 如 http://127.0.0.1:7890；国内网络必须走代理


def sign_query(query: str, api_secret: str) -> str:
    """HMAC-SHA256 签名（Binance 官方口径，确定性，可测试）。"""
    return hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


class BinanceFuturesClient:
    """公开行情无需密钥；仅 signed 请求需要 API key/secret。"""

    def __init__(self, config: BinanceConfig) -> None:
        self.cfg = config
        self._session = requests.Session()
        if self.cfg.api_key:
            self._session.headers["X-MBX-APIKEY"] = self.cfg.api_key
        if self.cfg.proxy:
            self._session.proxies = {"http": self.cfg.proxy, "https": self.cfg.proxy}
        self._used_weight_1m: int = 0
        # 本地时钟与交易所的偏差（毫秒）。差 1 秒就会被 -1021 直接拒单，
        # 本机与服务器对时不准时，所有 signed 请求都会失败。
        self._time_offset_ms: int | None = None

    @classmethod
    def from_env(
        cls,
        env_file: str | None = None,
        *,
        max_retries: int | None = None,
        timeout_s: int | None = None,
    ) -> "BinanceFuturesClient":
        """从 .env 读密钥与网络配置；可覆盖重试次数与超时。

        账户余额这类高频只读查询必须能快速失败：默认 5 次重试 × 15 秒会让一次
        网络抖动卡住调用方 75 秒，而看板 2 秒一拍，卡住的代价远大于少几拍数据。
        """
        if load_dotenv is not None:
            load_dotenv(env_file)  # 显式 None 时读 cwd 下的 .env
        cfg = BinanceConfig(
            api_key=os.environ.get("BINANCE_API_KEY", ""),
            api_secret=os.environ.get("BINANCE_API_SECRET", ""),
            base_url=os.environ.get("BINANCE_BASE_URL", "https://fapi.binance.com"),
            proxy=os.environ.get("BINANCE_PROXY", ""),
        )
        if max_retries is not None or timeout_s is not None:
            cfg = replace(
                cfg,
                max_retries=cfg.max_retries if max_retries is None else max_retries,
                timeout_s=cfg.timeout_s if timeout_s is None else timeout_s,
            )
        return cls(cfg)

    # ---- 基础请求 -----------------------------------------------------------

    def _respect_weight_budget(self) -> None:
        """整 IP 共享预算守卫：接近上限时阻塞等待窗口重置（agents.md §5.4）。"""
        if self._used_weight_1m >= WEIGHT_LIMIT_1M - WEIGHT_SAFETY_MARGIN:
            time.sleep(60.0)
            self._used_weight_1m = 0

    def _sync_time(self) -> None:
        """量一次本地与交易所的时钟差；失败就保持原值，不阻断请求。"""
        try:
            self._time_offset_ms = self.get_server_time() - int(time.time() * 1000)
        except Exception:
            pass

    def _sign(self, params: dict[str, str | int | float]) -> dict[str, str | int | float]:
        if self._time_offset_ms is None:
            self._sync_time()
        signed = {k: v for k, v in params.items() if k != "signature"}
        signed["timestamp"] = int(time.time() * 1000) + int(self._time_offset_ms or 0)
        signed["recvWindow"] = self.cfg.recv_window_ms
        signed["signature"] = sign_query(urllib.parse.urlencode(signed), self.cfg.api_secret)
        return signed

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, str | int] | None = None,
        signed: bool = False,
    ) -> requests.Response:
        params = dict(params or {})
        if signed:
            if not (self.cfg.api_key and self.cfg.api_secret):
                raise RuntimeError("signed 请求需要 API key/secret：请在 .env 填入 BINANCE_API_KEY/BINANCE_API_SECRET")
            params = self._sign(params)

        backoff = 1.0
        last_error: Exception | None = None
        for attempt in range(self.cfg.max_retries):
            self._respect_weight_budget()
            try:
                resp = self._session.request(
                    method, self.cfg.base_url + path, params=params, timeout=self.cfg.timeout_s,
                )
            except requests.RequestException as exc:  # 网络层错误：指数退避
                last_error = exc
                time.sleep(backoff + random.uniform(0, 0.5))
                backoff *= 2
                continue

            weight = resp.headers.get("X-MBX-USED-WEIGHT-1M")
            if weight is not None:
                self._used_weight_1m = int(weight)

            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 418):  # 官方要求按 Retry-After 等待
                retry_after = float(resp.headers.get("Retry-After", "60"))
                time.sleep(retry_after)
                last_error = requests.HTTPError(f"{resp.status_code} rate limited", response=resp)
                continue
            if resp.status_code >= 500:
                time.sleep(backoff + random.uniform(0, 0.5))
                backoff *= 2
                last_error = requests.HTTPError(f"{resp.status_code} server error", response=resp)
                continue

            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.status_code == 400 and body.get("code") == -1021 and signed:
                # 时钟被校准过（NTP/休眠唤醒）：重对一次时再签一次，只重试一次
                self._time_offset_ms = None
                params = self._sign(params)
                last_error = requests.HTTPError(str(body), response=resp)
                continue
            if resp.status_code == 403 and body.get("code") == -1003:  # 限频
                time.sleep(backoff + random.uniform(0, 0.5))
                backoff *= 2
                last_error = requests.HTTPError(str(body), response=resp)
                continue
            resp.raise_for_status()  # 其余 4xx 是真实参数/权限错误，不重试
        raise RuntimeError(f"{path} 重试 {self.cfg.max_retries} 次仍失败") from last_error

    # ---- 公开数据（无需密钥）------------------------------------------------

    def ping(self) -> bool:
        self._request("GET", "/fapi/v1/ping")
        return True

    def get_server_time(self) -> int:
        return int(self._request("GET", "/fapi/v1/time").json()["serverTime"])

    def fetch_recent_klines(
        self,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
    ) -> pd.DataFrame:
        """补最近缺口专用：区间超过 max_patch_days 直接拒绝（agents.md §5.3 红线）。

        返回列：open_time(ms, int64) / open / high / low / close / volume，未做清洗。
        """
        if end_ms - start_ms > self.cfg.max_patch_days * DAY_MS:
            raise ValueError(
                f"REST 补洞区间 {end_ms - start_ms}ms 超过 max_patch_days={self.cfg.max_patch_days}；"
                "长历史请走 data.binance.vision 归档月档"
            )
        rows: list[list] = []
        cursor = start_ms
        while cursor < end_ms:
            self._respect_weight_budget()
            resp = self._request("GET", "/fapi/v1/klines", params={
                "symbol": symbol, "interval": interval, "startTime": cursor,
                "endTime": end_ms, "limit": KLINE_LIMIT_MAX,
            })
            batch = resp.json()
            if not batch:
                break
            rows.extend(batch)
            next_open = int(batch[-1][0]) + 1
            if next_open <= cursor:
                break
            cursor = next_open
            if len(batch) < KLINE_LIMIT_MAX:
                break
        df = pd.DataFrame(rows, columns=[
            "open_time", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume", "trade_count",
            "taker_buy_volume", "taker_buy_quote_volume", "ignore",
        ])
        if df.empty:
            return df
        return df.loc[:, ["open_time", "open", "high", "low", "close", "volume"]]

    # ---- Signed（账户/交易类，当前阶段仅保留通道）---------------------------

    def signed_get(self, path: str, params: dict[str, str | int] | None = None) -> dict | list:
        return self._request("GET", path, params=params, signed=True).json()

    def signed_post(self, path: str, params: dict[str, str | int | float] | None = None) -> dict | list:
        return self._request("POST", path, params=params, signed=True).json()

    def signed_delete(self, path: str, params: dict[str, str | int] | None = None) -> dict | list:
        return self._request("DELETE", path, params=params, signed=True).json()

    def mark_price(self, symbol: str) -> float:
        """最新标记价格（公开端点，weight=1），用于下单前名义价值守卫。"""
        data = self._request("GET", "/fapi/v1/premiumIndex", params={"symbol": symbol}).json()
        return float(data["markPrice"])

    def premium_index(self, symbol: str) -> dict:
        """标记价 / 指数价 / 资金费率快照（公开端点，weight=1）。"""
        return self._request("GET", "/fapi/v1/premiumIndex", params={"symbol": symbol}).json()

    def mark_prices(self, symbols: list[str] | None = None) -> dict[str, float]:
        """批量标记价：不带 symbol 的 premiumIndex（weight=10），一次请求覆盖全部持仓。

        止损轮询用它代替逐个 symbol 请求，省 weight 且取价口径不变（同样是 markPrice）。
        """
        data = self._request("GET", "/fapi/v1/premiumIndex").json()
        wanted = {str(s).upper() for s in symbols} if symbols is not None else None
        out: dict[str, float] = {}
        for row in data if isinstance(data, list) else []:
            symbol = str(row.get("symbol") or "").upper()
            if not symbol or (wanted is not None and symbol not in wanted):
                continue
            try:
                out[symbol] = float(row["markPrice"])
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def funding_rates(self) -> dict[str, float]:
        """当前资金费率（每 8 小时，小数形式）：不带 symbol 的 premiumIndex（weight=10）。"""
        data = self._request("GET", "/fapi/v1/premiumIndex").json()
        out: dict[str, float] = {}
        for row in data if isinstance(data, list) else []:
            symbol = str(row.get("symbol") or "").upper()
            if not symbol:
                continue
            try:
                out[symbol] = float(row["lastFundingRate"])
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def ticker_24h(self, symbol: str) -> dict:
        """单标的 24h 行情（公开端点，单标的 weight=1）。"""
        return self._request("GET", "/fapi/v1/ticker/24hr", params={"symbol": symbol}).json()

    def exchange_info(self) -> dict:
        """合约规格全量（weight=1）：标的类型 / 状态 / 计价币 / 基础币的唯一来源。"""
        return self._request("GET", "/fapi/v1/exchangeInfo").json()

    def ticker_24h_all(self) -> list[dict]:
        """全市场 24h 行情（weight=40）：涨幅榜与成交额筛选只发这一次请求。

        不做逐标的轮询——500+ 个标的逐个查是 500 倍 weight，整 IP 预算几分钟就会打满。
        """
        data = self._request("GET", "/fapi/v1/ticker/24hr").json()
        return data if isinstance(data, list) else []

    def fetch_latest_klines(self, symbol: str, interval: str, limit: int = 240) -> pd.DataFrame:
        """单次请求取最近 N 根 K 线，供看板展示（不翻页、不拉长历史）。

        红线 5.3：本方法只发一次请求，limit 上限 500（远低于单次 1500），
        不得用于训练集；长历史一律走 data.binance.vision 归档月档。
        红线 5.2：返回结果可能含最后一根未闭合蜡烛，由调用方按周期剔除。
        """
        if not 1 <= limit <= 500:
            raise ValueError("limit 必须在 1..500；长历史请走归档站（红线 5.3）")
        resp = self._request("GET", "/fapi/v1/klines", params={
            "symbol": symbol, "interval": interval, "limit": limit,
        })
        rows = resp.json()
        df = pd.DataFrame(rows, columns=[
            "open_time", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume", "trade_count",
            "taker_buy_volume", "taker_buy_quote_volume", "ignore",
        ])
        if df.empty:
            return df
        return df.loc[:, ["open_time", "open", "high", "low", "close", "volume"]]
