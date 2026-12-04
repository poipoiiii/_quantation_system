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
from dataclasses import dataclass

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

    @classmethod
    def from_env(cls, env_file: str | None = None) -> "BinanceFuturesClient":
        if load_dotenv is not None:
            load_dotenv(env_file)  # 显式 None 时读 cwd 下的 .env
        return cls(BinanceConfig(
            api_key=os.environ.get("BINANCE_API_KEY", ""),
            api_secret=os.environ.get("BINANCE_API_SECRET", ""),
            base_url=os.environ.get("BINANCE_BASE_URL", "https://fapi.binance.com"),
            proxy=os.environ.get("BINANCE_PROXY", ""),
        ))

    # ---- 基础请求 -----------------------------------------------------------

    def _respect_weight_budget(self) -> None:
        """整 IP 共享预算守卫：接近上限时阻塞等待窗口重置（agents.md §5.4）。"""
        if self._used_weight_1m >= WEIGHT_LIMIT_1M - WEIGHT_SAFETY_MARGIN:
            time.sleep(60.0)
            self._used_weight_1m = 0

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
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = self.cfg.recv_window_ms
            query = urllib.parse.urlencode(params)
            params["signature"] = sign_query(query, self.cfg.api_secret)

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

    def mark_price(self, symbol: str) -> float:
        """最新标记价格（公开端点，weight=1），用于下单前名义价值守卫。"""
        data = self._request("GET", "/fapi/v1/premiumIndex", params={"symbol": symbol}).json()
        return float(data["markPrice"])
