"""src/web/app.py — 本地看板服务（FastAPI）。

红线对应（agents.md §5）：
- 5.10 不编造数据：任一来源缺失时返回空状态与原因，禁止伪造数值；
      收益率只在本地已有连续权益快照时才计算，缺快照的日子标缺口；
- 5.11 可追溯：overview 每个数字携带来源代号，前端以核销标记展示；
- 5.4  weight 整 IP 共享：账户读取统一走 src/api_client.py 的预算守卫与退避。

启动（仓库根目录）：uvicorn src.web.app:app --port 8600
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import yaml
import pandas as pd
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # 允许 `uvicorn src.web.app:app` 与直接运行两种方式
    sys.path.insert(0, str(ROOT))

from src.api_client import BinanceFuturesClient  # noqa: E402
from src.web import altcoin, altfeed, altaalert, bars, bot, exit_rules, follow  # noqa: E402
from src.web.guard import ACTION_CLOSE, ACTION_REDUCE, ACTION_WATCH, KIND_SL, ProtectiveGuard  # noqa: E402
from src.web.notify import (  # noqa: E402
    FeishuNotifier,
    build_detail_card,
    build_driver_card,
    build_gate_card,
    build_live_brief_card,
    build_live_card,
    build_live_order_card,
    build_live_watch_card,
    build_notice_card,
    build_paper_brief_card,
    build_trade_receipt_card,
)
from src.web import news_gate  # noqa: E402
from src.web import daily  # noqa: E402
from src.web.optimize import OptimizationManager  # noqa: E402
from src.web.trading import (  # noqa: E402
    LIVE_MAX_DAILY_MARGIN,
    LIVE_MAX_ORDERS_PER_MINUTE,
    LIVE_MAX_ORDER_MARGIN,
    MAX_LEVERAGE,
    MIN_ORDER_NOTIONAL,
    SYMBOL_RE,
    LiveBroker,
    PaperLedger,
    TradeRejected,
    algo_registry,
    expected_positions,
    cancel_algo_order,
    ceil_qty,
    exchange_error,
    floor_qty,
    leverage_map,
    round_price,
    set_leverage,
    symbol_min_notional,
    live_funding_path,
    live_trades_path,
    open_algo_orders,
    place_algo_order,
    place_protective_stop,
    place_protective_tp,
    positions_margin,
    recent_funding,
    recent_user_trades,
    round_qty,
)

CONFIG_PATH = ROOT / "config" / "config.yaml"
STATIC_DIR = Path(__file__).resolve().parent / "static"
ENV_PATH = ROOT / ".env"
EQUITY_HISTORY = ROOT / "data" / "meta" / "account_equity.jsonl"
INCOME_CACHE = ROOT / "data" / "meta" / "account_income_days.json"

# 实盘运行态（agents.md §2：data/live 与 data/paper 互不写入）
LIVE_DIR = ROOT / "data" / "live"
LIVE_EQUITY = ROOT / "data" / "meta" / "live_equity.jsonl"
LIVE_WATCH_LOG = LIVE_DIR / "watch.jsonl"
LIVE_CARD_LOG = LIVE_DIR / "card.jsonl"
LIVE_INCOME_TTL_S = 300.0        # /fapi/v1/income 单次 30 weight：5 分钟一档 ≈ 360 weight/h
LIVE_EQUITY_GAP_MS = 300_000     # 净值快照 5 分钟节流，避免每 2 秒推送都落一行
LIVE_WATCH_S = 300               # 保护单巡检间隔（验收要求 5 分钟内告警）
LIVE_CARD_S = 900                # 实盘仓位卡重绘间隔：15 分钟一次 + 持仓数变化立即
LIVE_WATCH_ALERT_COOLDOWN_S = 1800  # 同一标的同类告警 30 分钟内不重复推
LIVE_TRADE_LOOKBACK_MS = 86_400_000  # 成交扫描回看 24 小时，靠 trade id 去重
LIVE_FUNDING_SCAN_S = 1800           # 资金费 8 小时结一次，30 分钟扫一遍足够
LIVE_FUNDING_LOOKBACK_MS = 7 * 86_400_000

DAY_MS = 86_400_000
LOOKBACK_DAYS = 30
INCOME_PAGE = 1000
INCOME_MAX_SPAN_MS = 7 * DAY_MS  # 币安 /fapi/v1/income 单次查询窗口上限 7 天
# 增量口径：每次只重拉最近 N 天（1 次请求，30 weight），更早的日聚合取自本地缓存。
# 一次请求的 weight 与窗口长短无关（7 天内都是 1 次），所以留 3 天重叠窗口不额外花钱，
# 同时覆盖跨日结算、资金费延迟入账这类迟到记录。
INCOME_RECONCILE_DAYS = 3

# 看板展示用的 K 线周期（仅单次快照，不翻页；红线 5.3）
INTERVAL_MS: dict[str, int] = {
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}
MARKET_CACHE_TTL_S = 20.0

PAPER = PaperLedger(ROOT / "data" / "paper")
OPTIMIZER = OptimizationManager(ROOT)
_market_cache: dict[tuple[str, str, int], tuple[float, dict[str, Any]]] = {}
_market_lock = threading.Lock()

try:  # 实盘开关等运行时开关走 .env，与密钥同源（agents.md §4）
    from dotenv import load_dotenv

    load_dotenv(ENV_PATH)
except ImportError:  # pragma: no cover
    pass


def new_client() -> BinanceFuturesClient:
    return BinanceFuturesClient.from_env(str(ENV_PATH))


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def day_str(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


# ---------------------------------------------------------------- 权益快照
# 收益率必须有分母。项目尚未接入历史权益，因此以「本看板每次运行时记录的
# UTC 日终权益快照」为唯一分母来源；没有快照的日子不计算收益率（红线 5.10）。


def load_equity_history() -> dict[str, float]:
    hist: dict[str, float] = {}
    if not EQUITY_HISTORY.exists():
        return hist
    for line in EQUITY_HISTORY.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            hist[rec["date"]] = float(rec["equity_usdt"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue  # 损坏行跳过，不猜测补值
    return hist


def upsert_equity_snapshot(date: str, equity_usdt: float, source: str) -> None:
    """同一日期只保留最后一次读数（幂等覆盖），历史行原样保留。"""
    hist = load_equity_history()
    hist[date] = equity_usdt
    EQUITY_HISTORY.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {"date": d, "equity_usdt": round(v, 6), "source": source},
            ensure_ascii=False,
        )
        for d, v in sorted(hist.items())
    ]
    EQUITY_HISTORY.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- 账户读取


@dataclass(frozen=True)
class IncomeDay:
    date: str
    realized: float
    funding: float
    commission: float
    transfer: float
    other: float

    @property
    def net(self) -> float:
        """当日全部 income 之和（含转账，用于对账权益变化）。"""
        return self.realized + self.funding + self.commission + self.transfer + self.other

    @property
    def trading_pnl(self) -> float:
        """交易口径盈亏：已实现 + 资金费 + 手续费，不含转账。"""
        return self.realized + self.funding + self.commission


def fetch_income(client: BinanceFuturesClient, since_ms: int, until_ms: int) -> list[dict[str, Any]]:
    """按 7 天窗口拉取 income（资金流水），超出窗口自动分段。"""
    rows: list[dict[str, Any]] = []
    cursor = since_ms
    while cursor < until_ms:
        seg_end = min(cursor + INCOME_MAX_SPAN_MS, until_ms)
        batch = client.signed_get(
            "/fapi/v1/income",
            {"startTime": cursor, "endTime": seg_end, "limit": INCOME_PAGE},
        )
        if isinstance(batch, dict):  # 出错时币安返回 {"code":..,"msg":..}
            raise RuntimeError(f"income 接口返回错误：{batch}")
        rows.extend(batch)
        cursor = seg_end + 1
    return rows


def aggregate_income(rows: list[dict[str, Any]]) -> dict[str, IncomeDay]:
    buckets: dict[str, dict[str, float]] = {}
    for r in rows:
        d = day_str(int(r["time"]))
        b = buckets.setdefault(d, {"realized": 0.0, "funding": 0.0, "commission": 0.0, "transfer": 0.0, "other": 0.0})
        amount = float(r["income"])
        typ = r.get("incomeType", "")
        if typ == "REALIZED_PNL":
            b["realized"] += amount
        elif typ == "FUNDING_FEE":
            b["funding"] += amount
        elif typ == "COMMISSION":
            b["commission"] += amount
        elif typ == "TRANSFER":
            b["transfer"] += amount
        else:
            b["other"] += amount
    return {d: IncomeDay(date=d, **v) for d, v in buckets.items()}


# ---- 增量缓存：日聚合落盘，换来的是一次请求代替五次 -------------------------

_INCOME_FIELDS = ("realized", "funding", "commission", "transfer", "other")


def load_income_cache() -> dict[str, Any]:
    """读本地日聚合缓存；损坏或缺失时按空处理，触发一次全窗口重拉。"""
    if not INCOME_CACHE.exists():
        return {"days": {}, "fetched_ms": 0}
    try:
        data = json.loads(INCOME_CACHE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"days": {}, "fetched_ms": 0}
    days = data.get("days")
    if not isinstance(days, dict):
        return {"days": {}, "fetched_ms": 0}
    clean: dict[str, dict[str, float]] = {}
    for d, v in days.items():
        if isinstance(v, dict) and all(isinstance(v.get(k), (int, float)) for k in _INCOME_FIELDS):
            clean[d] = {k: float(v[k]) for k in _INCOME_FIELDS}
    return {"days": clean, "fetched_ms": int(data.get("fetched_ms") or 0)}


def save_income_cache(days: dict[str, IncomeDay], fetched_ms: int) -> None:
    INCOME_CACHE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_ms": fetched_ms,
        "days": {d: {k: round(getattr(v, k), 8) for k in _INCOME_FIELDS} for d, v in sorted(days.items())},
    }
    INCOME_CACHE.write_text(json.dumps(payload, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")


def income_days(client: BinanceFuturesClient, now_ms: int) -> dict[str, IncomeDay]:
    """按日返回近 LOOKBACK_DAYS 天资金流水，增量拉取。

    只有两种情况回落到全窗口（5 次请求）：首次运行没有缓存，或缓存已过期
    （距上次成功抓取超过重拉窗口，中间的空档只拉 3 天补不上）。
    """
    cache = load_income_cache()
    stored = {d: IncomeDay(date=d, **v) for d, v in cache["days"].items()}
    full = not stored or now_ms - cache["fetched_ms"] > INCOME_RECONCILE_DAYS * DAY_MS
    span_days = LOOKBACK_DAYS if full else INCOME_RECONCILE_DAYS
    since = now_ms - span_days * DAY_MS
    fresh = aggregate_income(fetch_income(client, since, now_ms))

    if full:
        merged = fresh
    else:
        boundary = day_str(since)  # 窗口起点当天只覆盖了半天，保留缓存里更完整的那份
        merged = dict(stored)
        for d, v in fresh.items():
            if d > boundary or d not in merged:
                merged[d] = v

    keep_from = day_str(now_ms - LOOKBACK_DAYS * DAY_MS)
    merged = {d: v for d, v in merged.items() if d >= keep_from}
    save_income_cache(merged, now_ms)
    return merged


def disconnected(reason: str, error: str | None = None) -> dict[str, Any]:
    return {
        "connected": False,
        "error": error,
        "reason": reason,
        "scope": "币安 U 本位合约 · 资金流水 + 账户权益 · UTC 日聚合",
        "ref": "A-01",
        "equity_usdt": None,
        "wallet_usdt": None,
        "unrealized_usdt": None,
        "available_usdt": None,
        "positions": [],
        "days": [],
        "today": None,
        "snapshot_days": len(load_equity_history()),
        "clock_skew_ms": None,
    }


def account_snapshot() -> dict[str, Any]:
    """读账户：权益、持仓、近 30 日资金流水、日收益率（仅在有连续快照时计算）。"""
    try:
        client = BinanceFuturesClient.from_env(str(ENV_PATH))
    except Exception as exc:
        return disconnected("读取 .env 失败", f"{type(exc).__name__}: {exc}")

    if not (client.cfg.api_key and client.cfg.api_secret):
        return disconnected("未配置密钥：在 .env 填入 BINANCE_API_KEY / BINANCE_API_SECRET")

    try:
        server_ms = client.get_server_time()
        skew = server_ms - int(time.time() * 1000)
        by_day = income_days(client, server_ms)
        acct = client.signed_get("/fapi/v2/account")
    except Exception as exc:
        return disconnected(None, f"账户 API 请求失败：{type(exc).__name__}: {exc}")

    equity = float(acct.get("totalMarginBalance") or 0.0)
    wallet = float(acct.get("totalWalletBalance") or 0.0)
    unrealized = float(acct.get("totalUnrealizedProfit") or 0.0)
    available = float(acct.get("availableBalance") or 0.0)

    positions = [
        {
            "symbol": p["symbol"],
            "amount": float(p["positionAmt"]),
            "entry_price": float(p["entryPrice"]),
            "unrealized": float(p["unrealizedProfit"]),
            "leverage": p.get("leverage"),
        }
        for p in acct.get("positions", [])
        if float(p.get("positionAmt") or 0) != 0
    ]

    today = day_str(server_ms)
    upsert_equity_snapshot(today, equity, source="binance:/fapi/v2/account")
    hist = load_equity_history()

    dates = sorted(set(by_day) | set(hist))
    days: list[dict[str, Any]] = []
    prev_equity: float | None = None
    for d in dates:
        inc = by_day.get(d)
        eq = hist.get(d)
        ret_pct: float | None = None
        if eq is not None and prev_equity and prev_equity > 0:
            cash_flow = inc.transfer if inc else 0.0
            ret_pct = (eq - prev_equity - cash_flow) / prev_equity
        days.append(
            {
                "date": d,
                "realized": round(inc.realized, 4) if inc else 0.0,
                "funding": round(inc.funding, 4) if inc else 0.0,
                "commission": round(inc.commission, 4) if inc else 0.0,
                "transfer": round(inc.transfer, 4) if inc else 0.0,
                "pnl": round(inc.trading_pnl, 4) if inc else 0.0,
                "equity": round(eq, 4) if eq is not None else None,
                "return_pct": round(ret_pct, 6) if ret_pct is not None else None,
            }
        )
        if eq is not None:
            prev_equity = eq

    today_row = next((x for x in days if x["date"] == today), None)
    return {
        "connected": True,
        "error": None,
        "reason": None,
        "scope": "币安 U 本位合约 · 交易口径=已实现+资金费+手续费 · 日收益=权益变化剔除转账",
        "ref": "A-01",
        "equity_usdt": round(equity, 4),
        "wallet_usdt": round(wallet, 4),
        "unrealized_usdt": round(unrealized, 4),
        "available_usdt": round(available, 4),
        "positions": positions,
        "days": days,
        "today": today_row,
        "snapshot_days": len(hist),
        "clock_skew_ms": skew,
    }


# ---------------------------------------------------------------- 其他模块


def scan_experiments(exp_dir: Path) -> list[dict[str, Any]]:
    """扫描 experiments/：每次实验须含参数与指标（红线 5.11），缺件如实标注。"""
    if not exp_dir.exists():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted((p for p in exp_dir.iterdir() if p.is_dir()), reverse=True):
        entry: dict[str, Any] = {
            "name": d.name,
            "mtime_ms": int(d.stat().st_mtime * 1000),
            "params": None,
            "metrics": None,
            "missing": [],
        }
        for key in ("params", "metrics"):
            f = d / f"{key}.json"
            if f.exists():
                try:
                    entry[key] = json.loads(f.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError) as exc:
                    entry["missing"].append(f"{key}.json 解析失败：{exc}")
            else:
                entry["missing"].append(f"{key}.json 缺失")
        out.append(entry)
    return out


def factor_status(config: dict[str, Any], experiments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """取最新一次实验的 IC/IR 与门槛核对；无实验返回 None（前端显示空状态）。"""
    thresholds = (config.get("research") or {}).get("factor_thresholds") or {}
    for exp in experiments:
        m = exp.get("metrics") or {}
        if {"ic", "ir"} <= set(m):
            ic, ir = float(m["ic"]), float(m["ir"])
            ic_min = float(thresholds.get("ic_min", 0.03))
            ir_min = float(thresholds.get("ir_min", 0.5))
            return {
                "experiment": exp["name"],
                "ic": ic,
                "ir": ir,
                "ic_positive_ratio": m.get("ic_positive_ratio"),
                "thresholds": {"ic_min": ic_min, "ir_min": ir_min},
                "pass": ic > ic_min and ir > ir_min,
                "ref": "R-01",
            }
    return None


def data_coverage(config: dict[str, Any]) -> list[dict[str, Any]]:
    """读 data/meta/ingest_*.json 审计报告，覆盖状态含断档明细（红线 5.5）。"""
    meta_dir = ROOT / (config.get("paths") or {}).get("meta", "data/meta")
    out: list[dict[str, Any]] = []
    for f in sorted(meta_dir.glob("ingest_*.json")):
        try:
            rep = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        out.append(
            {
                "symbol": rep.get("symbol"),
                "freq": rep.get("freq"),
                "n_rows": rep.get("n_rows", 0),
                "n_gaps": rep.get("n_gaps", 0),
                "first_open": rep.get("first_open_ms"),
                "last_open": rep.get("last_open_ms"),
                "ref": f"C-{len(out) + 1:02d}",
            }
        )
    return out


def task_status(config: dict[str, Any]) -> list[dict[str, Any]]:
    """管道各环节状态：仅由磁盘事实推导，未实现的环节如实标注。"""
    raw_dir = ROOT / (config.get("paths") or {}).get("raw", "data/raw")
    n_raw = len(list(raw_dir.glob("**/*.csv"))) if raw_dir.exists() else 0
    coverage = data_coverage(config)
    exp_dir = ROOT / (config.get("paths") or {}).get("experiments", "experiments")
    n_exp = len([p for p in exp_dir.iterdir() if p.is_dir()]) if exp_dir.exists() else 0
    n_opt = len(list(exp_dir.glob("opt_*/run.json"))) if exp_dir.exists() else 0
    return [
        {"name": "下载（归档站）", "state": "done" if n_raw else "empty", "detail": f"data/raw {n_raw} 个 CSV", "ref": "T-01"},
        {"name": "清洗入库", "state": "done" if coverage else "empty", "detail": f"{len(coverage)} 个标的/周期入库", "ref": "T-02"},
        {"name": "研究/训练", "state": "done" if n_exp else "empty", "detail": f"experiments/ {n_exp} 次实验", "ref": "T-03"},
        {"name": "递归寻优", "state": "done" if n_opt else "empty", "detail": f"{n_opt} 次寻优运行（experiments/opt_*）", "ref": "T-04"},
    ]


# ---------------------------------------------------------------- 行情快照


def market_snapshot(symbol: str, interval: str, limit: int) -> dict[str, Any]:
    """单次 REST 快照：K 线 + 标记价 + 24h 统计。带 TTL 缓存以省 weight。"""
    symbol = symbol.strip().upper()
    if not SYMBOL_RE.match(symbol):
        raise ValueError(f"标的名不合法：{symbol!r}")
    if interval not in INTERVAL_MS:
        raise ValueError(f"周期必须是 {sorted(INTERVAL_MS)} 之一")
    limit = max(20, min(500, int(limit)))

    key = (symbol, interval, limit)
    now = time.monotonic()
    with _market_lock:
        hit = _market_cache.get(key)
        if hit and now - hit[0] < MARKET_CACHE_TTL_S:
            payload = dict(hit[1])
            payload["cached"] = True
            payload["age_s"] = round(now - hit[0], 1)
            return payload

    client = new_client()
    server_ms = client.get_server_time()
    df = client.fetch_latest_klines(symbol, interval, limit)
    dropped = 0
    if not df.empty:
        last_open = int(df.iloc[-1]["open_time"])
        if last_open + INTERVAL_MS[interval] > server_ms:  # 红线 5.2：未闭合剔除
            df = df.iloc[:-1]
            dropped = 1
    premium = client.premium_index(symbol)
    ticker = client.ticker_24h(symbol)

    candles = [
        [
            int(row.open_time),
            round(float(row.open), 8),
            round(float(row.high), 8),
            round(float(row.low), 8),
            round(float(row.close), 8),
            round(float(row.volume), 6),
        ]
        for row in df.itertuples(index=False)
    ]
    payload = {
        "symbol": symbol,
        "interval": interval,
        "server_time_ms": server_ms,
        "candles": candles,
        "dropped_unclosed": dropped,
        "mark_price": float(premium.get("markPrice") or 0),
        "index_price": float(premium.get("indexPrice") or 0),
        "funding_rate": float(premium.get("lastFundingRate") or 0),
        "next_funding_ms": int(premium.get("nextFundingTime") or 0),
        "change_24h_pct": float(ticker.get("priceChangePercent") or 0) / 100.0,
        "quote_volume_24h": float(ticker.get("quoteVolume") or 0),
        "high_24h": float(ticker.get("highPrice") or 0),
        "low_24h": float(ticker.get("lowPrice") or 0),
        "ref": "M-01",
        "source": "binance:/fapi/v1/klines + /fapi/v1/premiumIndex + /fapi/v1/ticker/24hr",
        "cached": False,
        "age_s": 0,
    }
    with _market_lock:
        _market_cache[key] = (now, payload)
    return payload


def paper_payload() -> dict[str, Any]:
    client = None
    try:
        client = new_client()
    except Exception:
        client = None
    payload = PAPER.snapshot(client)
    drive = _drive_cfg()
    guard_cfg = _guard_cfg()
    payload["scheduler"] = {
        "enabled": PAPER_AUTO_ENABLED,
        "last_ms": SCHEDULER["last_ms"],
        "next_ms": SCHEDULER["next_ms"],
        "last_as_of_ms": SCHEDULER["last_as_of"],
        "last": SCHEDULER["last"],
        "risk": risk_context(payload.get("marks")),
        "trigger": SCHEDULER["last_trigger"],
        "reason": SCHEDULER["last_reason"],
        "tick_s": int(float(drive["tick_s"])),
        "price_move": float(drive["price_move"]),
        "price_cooldown_s": int(float(drive["price_cooldown_s"])),
        "hour_count": SCHEDULER["hour_count"],
        "max_per_hour": int(float(drive["max_per_hour"])),
        "data": DATA_STATE,
        "drivers": SCHEDULER["log"][-8:],
        # 持仓复核轨：每 eval_s 秒重判「保本移损 / 部分止盈 / 清仓」，参数暴露给大屏。
        "exit": {
            "enabled": EXIT.enabled,
            "eval_s": int(EXIT.eval_s),
            "action_cooldown_s": int(EXIT.action_cooldown_s),
            "ladder_r": list(EXIT.ladder_r),
            "trim_fraction": EXIT.trim_fraction,
            "giveback_r": EXIT.giveback_r,
        },
        # 风控轨独立于重对齐轨：关掉 drive 不等于关掉止损。
        "guard": {
            "immediate": bool(guard_cfg.get("immediate", True)),
            "confirm_ticks": int(guard_cfg["confirm_ticks"]),
            "confirm_bar": str(guard_cfg["confirm_bar"]),
            "first_reduce": float(guard_cfg["first_reduce"]),
            "max_reduce_times": int(guard_cfg["max_reduce_times"]),
            "watching": SCHEDULER["guard"],
        },
        "notify": {
            "enabled": NOTIFIER.available(),
            "last": SCHEDULER["notify"],
        },
        "gate": SCHEDULER.get("gate"),
        "gate_flip": SCHEDULER.get("gate_flip"),
        "forecast": SCHEDULER.get("forecast"),
        "review": SCHEDULER.get("review"),
        "session": SCHEDULER.get("session"),
    }
    return payload


_LIVE_ACCT: dict[str, Any] = {"ts": 0.0, "data": {}}
_LIVE_INCOME: dict[str, Any] = {"ts": 0.0, "date": "", "data": {}}
_LIVE_EQUITY: dict[str, Any] = {"last_ms": 0}
_LIVE_CURVE_CACHE: dict[str, Any] = {"stamp": None, "rows": []}
_LIVE_WATCH_CACHE: dict[str, Any] = {"stamp": None, "data": {}}
_LIVE_WATCH: dict[str, Any] = {"ts_ms": 0, "signature": None, "alerted": {}}
_LIVE_CARD: dict[str, Any] = {"last_ms": 0, "signature": None, "message_id": "", "sent": 0, "patched": 0, "errors": 0}
_LIVE_FUNDING: dict[str, Any] = {"ts_ms": 0}
_LIVE_RISK_SENT: dict[str, float] = {}
_LIVE_PNL_STATE: dict[str, Any] = {"signature": None, "last": None, "ts": 0.0}
_LIVE_AUTO: dict[str, Any] = {"ts_ms": 0}
LIVE_AUTO_LOG = LIVE_DIR / "auto.jsonl"
PENDING_FILE = LIVE_DIR / "pending.json"  # 逆势限价进场的在途挂单（成交前不占名额、不计保证金）
PENDING_LOG = LIVE_DIR / "pending.jsonl"


def _pending_load() -> list[dict[str, Any]]:
    try:
        data = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _pending_save(rows: list[dict[str, Any]]) -> None:
    try:
        PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PENDING_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        tmp.replace(PENDING_FILE)
    except OSError:
        pass  # 落盘失败不影响下单，下一拍会重建
PROTECT_LOG = LIVE_DIR / "protect.jsonl"


def _protect_state() -> dict[str, dict[str, Any]]:
    """每个标的当前的保护单状态（保本止损一旦抬上去，就不能再被 entry 算出原价覆盖）。"""
    out: dict[str, dict[str, Any]] = {}
    for rec in _read_jsonl_path(PROTECT_LOG):
        if rec.get("symbol"):
            out[str(rec["symbol"])] = rec
    return out


PROTECT_ENTRY_TOL = 0.005  # 0.5%：同一笔仓位的均价漂移远小于它，平仓后重开必然超过


def _protect_for(
    symbol: str, entry: float, state: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    """只认「当前这笔仓位」的保本记录。

    protect.jsonl 按标的追加、平仓后不会消失。entry 对不上说明那是上一笔仓位的
    保本价，必须忽略：否则重开时拿旧价挂新止损，同向会把止损距离悄悄放宽，
    反向会被交易所直接拒单（止损挂在错误的一侧）。
    """
    rec = (state if state is not None else _protect_state()).get(symbol) or {}
    stored = float(rec.get("entry_price") or 0)
    if stored <= 0 or entry <= 0:
        return {}
    if abs(stored - entry) / entry > PROTECT_ENTRY_TOL:
        return {}
    return rec


def _place_sl(
    client: BinanceFuturesClient, symbol: str, side: str, entry: float, sl_pct: float
) -> dict[str, Any]:
    """挂止损：优先用保本巡检记下的 trigger，否则按 1.5×ATR 从开仓价重算。"""
    stored = _protect_for(symbol, entry)
    trigger = float(stored.get("stop_trigger") or 0)
    if trigger > 0 and ((side == "BUY" and trigger < entry) or (side == "SELL" and trigger > entry)):
        return place_algo_order(
            client, symbol, "SL", side, trigger, log_dir=LIVE_DIR, entry_price=entry
        )
    return place_protective_stop(client, symbol, side, entry, float(sl_pct), log_dir=LIVE_DIR)


def _breakeven_tick(
    client: BinanceFuturesClient,
    positions: list[dict[str, Any]],
    orders: list[dict[str, Any]] | None,
    can_place: bool,
) -> list[dict[str, Any]]:
    """浮盈到 N×R 后把止损抬到保本：不猜顶，只保证「回吐后不再亏」。

    只做单向保护——止损只会向盈利方向移动，信号反转或价格回落一律不动它，
    否则等于用一次主观判断把 1.5×ATR 的原始止损改坏。
    """
    cfg = load_config().get("live_limits") or {}
    if not bool(cfg.get("breakeven_enabled", True)) or not can_place:
        return []
    trigger_r = float(cfg.get("breakeven_trigger_r") or 0.8)
    buffer = float(cfg.get("breakeven_fee_buffer") or 0.0011)
    state = _protect_state()
    local = algo_registry(LIVE_DIR)
    actions: list[dict[str, Any]] = []
    for pos in positions:
        symbol = str(pos.get("symbol") or "")
        entry = float(pos.get("entry_price") or 0)
        mark = float(pos.get("mark_price") or 0)
        if not symbol or entry <= 0 or mark <= 0:
            continue
        keep = _protect_for(symbol, entry, state)
        if keep.get("stage") == "breakeven":
            continue
        side = "BUY" if pos.get("side") == "LONG" else "SELL"
        close_side = "SELL" if side == "BUY" else "BUY"
        sl_state = _protective_state(symbol, "SL", close_side, orders, local)
        sl_trigger = float(sl_state.get("trigger") or 0)
        if sl_trigger <= 0:
            sl_trigger = float(keep.get("stop_trigger") or 0)
        if sl_trigger <= 0 or not sl_state.get("present"):
            continue
        r_price = abs(entry - sl_trigger)
        if r_price <= 0:
            continue
        gain = (mark - entry) if side == "BUY" else (entry - mark)
        if gain < trigger_r * r_price:
            continue
        target = entry * (1 + buffer) if side == "BUY" else entry * (1 - buffer)
        if (side == "BUY" and sl_trigger >= target) or (side == "SELL" and sl_trigger <= target):
            continue  # 现有止损已经比保本更保守
        trigger = round_price(client, symbol, target)
        old_ids = [
            int(o["algo_id"]) for o in (orders or [])
            if o.get("symbol") == symbol
            and "STOP" in str(o.get("type") or "")
            and "TAKE" not in str(o.get("type") or "")
            and o.get("algo_id")
        ]
        try:
            for algo_id in old_ids:
                cancel_algo_order(client, algo_id)
            rec = place_algo_order(
                client, symbol, "SL", side, trigger, log_dir=LIVE_DIR, entry_price=entry
            )
        except Exception as exc:
            actions.append({"symbol": symbol, "status": "ERROR", "error": _short(exchange_error(exc))})
            try:  # 撤了挂不上 = 裸奔，立刻按原止损补回
                pct = float(_signal_row(symbol).get("sl_pct") or 0)
                if pct:
                    place_protective_stop(client, symbol, side, entry, pct, log_dir=LIVE_DIR)
            except Exception:
                pass
            continue
        rec.update({
            "ts_ms": int(time.time() * 1000), "stage": "breakeven",
            "stop_trigger": trigger, "r_price": round(r_price, 8),
            "gain": round(gain, 6), "cancelled": old_ids,
        })
        _append_log(PROTECT_LOG, rec)
        actions.append({"symbol": symbol, "status": "OK", "trigger": trigger, "r_multiple": round(gain / r_price, 2)})
    return actions
_LIVE_LOCK = threading.Lock()
_LIVE_ACCT_FETCH = threading.Lock()  # 同一时刻只允许一个线程去交易所刷账户
_LIVE_ACCT_ERR: dict[str, Any] = {"ts": 0.0, "payload": None}
_LIVE_ACCT_HTTP: BinanceFuturesClient | None = None


def _live_acct_http() -> BinanceFuturesClient:
    """账户查询专用客户端：6 秒超时、只试一次。

    常规 client 重试 5 次 × 15 秒，一次网络抖动会把 _LIVE_ACCT_FETCH 占住 75 秒，
    期间所有依赖账户数据的卡片都降级成「读取失败」，看起来像推送坏了。
    账户余额晚几拍只是数据旧，拖死推送是真故障，所以这条路径宁可快速失败。
    """
    global _LIVE_ACCT_HTTP
    if _LIVE_ACCT_HTTP is None:
        _LIVE_ACCT_HTTP = BinanceFuturesClient.from_env(
            str(ENV_PATH), max_retries=1, timeout_s=6,
        )
    return _LIVE_ACCT_HTTP


def live_account(ttl_s: float = 2.0) -> dict[str, Any]:
    """实盘账户与持仓（只读）。2 秒缓存——与看板推送同拍，数据才算真的 2 秒一更。

    并发保护：2 秒一拍 + 2 秒 TTL，一次请求慢了就会叠线程去重复打交易所
    （weight 会翻倍）。抢不到锁的线程直接用手上这份旧数据，等下一拍再刷。
    """
    now = time.time()
    if _LIVE_ACCT["data"] and now - float(_LIVE_ACCT["ts"]) < ttl_s:
        return _LIVE_ACCT["data"]
    # 2 秒一拍下，被限频/断网时不能继续每 2 秒重试：错误也缓存 30 秒
    if _LIVE_ACCT_ERR["payload"] is not None and now - float(_LIVE_ACCT_ERR["ts"]) < 30:
        return _LIVE_ACCT_ERR["payload"]
    if not _LIVE_ACCT_FETCH.acquire(blocking=False):
        # 刷新线程卡在交易所请求上时锁会长期不释放（signed_get 最多 5 次 × 15 秒重试），
        # 此时无脑回「刷新中」会让所有依赖账户数据的卡片变成「读取失败」，
        # 看起来像推送坏掉，实际只是数据没刷上来。把已等待多久写进文案，
        # 让人能分清「刚启动还没刷完」和「卡了两分钟」。
        age_s = time.time() - float(_LIVE_ACCT["ts"] or 0.0)
        data = _LIVE_ACCT["data"]
        if data:
            return {**data, "stale": True, "stale_s": round(age_s, 1)}
        return {"positions": [], "error": f"账户数据刷新中（已等待 {age_s:.0f}s）"}
    try:
        # 等锁期间别的线程可能已经刷完，进来先复查一次
        if _LIVE_ACCT["data"] and time.time() - float(_LIVE_ACCT["ts"]) < ttl_s:
            return _LIVE_ACCT["data"]
        try:
            http = _live_acct_http()
            acct = http.signed_get("/fapi/v2/account")
            rows = http.signed_get("/fapi/v2/positionRisk")
        except Exception as exc:
            # 只留币安返回的 code/msg（含 request ip）；str(exc) 会带完整签名 URL，不进群
            payload = {"positions": [], "error": _short(exchange_error(exc), 160)}
            _LIVE_ACCT_ERR.update({"ts": time.time(), "payload": payload})
            return payload
        _LIVE_ACCT_ERR.update({"ts": 0.0, "payload": None})
        positions = []
        for p in rows if isinstance(rows, list) else []:
            amt = float(p.get("positionAmt") or 0)
            if amt == 0:
                continue
            positions.append({
                "symbol": p.get("symbol"),
                "side": "LONG" if amt > 0 else "SHORT",
                "qty": abs(amt),
                "entry_price": float(p.get("entryPrice") or 0),
                "mark_price": float(p.get("markPrice") or 0),
                "unrealized_usdt": round(float(p.get("unRealizedProfit") or 0), 4),
                "leverage": float(p.get("leverage") or 0),
                "liq_price": float(p.get("liquidationPrice") or 0),
            })
        data = {
            "equity_usdt": round(float(acct.get("totalMarginBalance") or 0), 4),
            "available_usdt": round(float(acct.get("availableBalance") or 0), 4),
            "wallet_usdt": round(float(acct.get("totalWalletBalance") or 0), 4),
            "unrealized_usdt": round(float(acct.get("totalUnrealizedProfit") or 0), 4),
            "positions": positions,
        }
        _LIVE_ACCT.update({"ts": time.time(), "data": data})
        return data
    finally:
        _LIVE_ACCT_FETCH.release()


def _live_limits() -> dict[str, Any]:
    """实盘额度（config.yaml → live_limits）。缺失的键用 trading.py 的默认值兜底。"""
    cfg = load_config().get("live_limits") or {}
    return {
        "max_order_margin": cfg.get("max_order_margin", LIVE_MAX_ORDER_MARGIN),
        "max_daily_margin": cfg.get("max_daily_margin", LIVE_MAX_DAILY_MARGIN),
        "max_orders_per_minute": cfg.get("max_orders_per_minute", LIVE_MAX_ORDERS_PER_MINUTE),
        "max_leverage": cfg.get("max_leverage", MAX_LEVERAGE),
        "margin_target_pct": cfg.get("margin_target_pct", 0.9),
        "auto_open": bool(cfg.get("auto_open", False)),
        "auto_interval_s": float(cfg.get("auto_interval_s") or 300),
        "max_positions": int(cfg.get("max_positions") or 3),
        "reopen_cooldown_s": float(cfg.get("reopen_cooldown_s") or 0),
        "entry_limit": {
            "enabled": bool((cfg.get("entry_limit") or {}).get("enabled", True)),
            "offset_atr": float((cfg.get("entry_limit") or {}).get("offset_atr", 0.5)),
            "ttl_s": float((cfg.get("entry_limit") or {}).get("ttl_s", 3600)),
            "v_shape_only": bool((cfg.get("entry_limit") or {}).get("v_shape_only", True)),
            "v_shape_abs_ret_24": float((cfg.get("entry_limit") or {}).get("v_shape_abs_ret_24", 0.03)),
        },
        "price_sentinel": {
            "enabled": bool((cfg.get("price_sentinel") or {}).get("enabled", True)),
            "trigger_atr": float((cfg.get("price_sentinel") or {}).get("trigger_atr", 0.5)),
        },
        "flip_confirm_bars": int(cfg.get("flip_confirm_bars") or 2),
        "trail_profit": {
            "enabled": bool((cfg.get("trail_profit") or {}).get("enabled", True)),
            "activate_pct": float((cfg.get("trail_profit") or {}).get("activate_pct", 0.20)),
            "drawdown_pct": float((cfg.get("trail_profit") or {}).get("drawdown_pct", 0.10)),
        },
    }


def _live_broker(client: BinanceFuturesClient) -> LiveBroker:
    return LiveBroker(client, LIVE_DIR, limits=_live_limits())


def live_payload() -> dict[str, Any]:
    lim = _live_limits()
    limits = {
        "max_order_margin": float(lim["max_order_margin"]),
        "max_daily_margin": float(lim["max_daily_margin"]),
        "max_orders_per_minute": int(lim["max_orders_per_minute"]),
        "max_leverage": float(lim["max_leverage"]),
        "min_notional": MIN_ORDER_NOTIONAL,
        "order_types": ["MARKET"],
    }
    try:
        client = new_client()
    except Exception as exc:
        payload: dict[str, Any] = {
            "enabled": False,
            "base_url": "未读取到 .env",
            "is_mainnet": None,
            "has_keys": False,
            "limits": limits,
            "today": {"date_utc": day_str(int(time.time() * 1000)), "margin_usdt": 0, "open_margin_usdt": 0, "notional_usdt": 0, "orders": 0, "remaining_margin_usdt": float(lim["max_daily_margin"])},
            "recent": [],
            "confirm_hint": "确认串格式：标的:方向，例如 BTCUSDT:BUY",
            "error": f"{type(exc).__name__}: {exc}",
        }
        return _attach_live_extras(payload, client=None)
    acct = live_account()
    # 额度按「当前占用」判，占用必须来自刚读到的持仓，不能拿累计流水顶替
    occupied = sum(_position_margin(client, p) for p in (acct.get("positions") or []))
    payload = _live_broker(client).state(open_margin=occupied)
    payload["auto"] = {
        "enabled": bool(lim["auto_open"]),
        "interval_s": float(lim["auto_interval_s"]),
        "max_positions": int(lim["max_positions"]),
        "margin_target_pct": float(lim["margin_target_pct"]),
        "reopen_cooldown_s": float(lim["reopen_cooldown_s"]),
    }
    # 前端按 live.account 读权益、live.positions 读持仓，两者层级不同，不要合并
    payload["account"] = {k: v for k, v in acct.items() if k != "positions"}
    payload["positions"] = acct.get("positions") or []
    if acct.get("error"):
        payload["error"] = acct["error"]
    return _attach_live_extras(payload, client=client)


_LIVE_ADVICE: dict[str, Any] = {"ts_ms": 0, "data": {}}


def _live_advice(client: BinanceFuturesClient, acct: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """模型建议手数：按 90% 钱包保证金 ÷ 标的数分配预算，再除以标记价换成手数。

    5 分钟缓存——这里要为每个目标多问一次标记价，不能跟着 2 秒的推送走。
    跟随模式下不产出本地模型建议（方向已完全交给机器人）。
    """
    if _follow_enabled():
        return {}
    now_ms = int(time.time() * 1000)
    if now_ms - int(_LIVE_ADVICE["ts_ms"]) < 300_000:
        return dict(_LIVE_ADVICE["data"])
    # 先落时间戳：即使这次算空（没钱/没目标），5 分钟内也不重复打交易所
    _LIVE_ADVICE["ts_ms"] = now_ms
    lim = _live_limits()
    wallet = float(acct.get("wallet_usdt") or 0)
    if wallet <= 0:
        _LIVE_ADVICE["data"] = {}
        return {}
    try:
        targets = signal_targets(signal_cross_section(), {})
    except Exception:
        return dict(_LIVE_ADVICE["data"])
    slots = max(1, int(lim["max_positions"]))
    budget = min(float(lim["max_order_margin"]), wallet * float(lim["margin_target_pct"]) / slots)
    table: dict[str, dict[str, Any]] = {}
    for target in targets:
        symbol = str(target.get("symbol") or "")
        if not symbol:
            continue
        try:
            mark = client.mark_price(symbol)
        except Exception:
            continue
        lev = min(float(leverage_map(client).get(symbol) or 1.0), float(lim["max_leverage"]))
        qty = floor_qty(client, symbol, budget * lev / mark) if mark else 0.0
        table[symbol] = {
            "side": target.get("side"),
            "qty": qty,
            "notional_usdt": round(qty * mark, 2),
            "margin_usdt": round(budget, 2),
            "leverage": lev,
        }
    _LIVE_ADVICE.update({"ts_ms": now_ms, "data": table})
    return table


def _attach_live_extras(payload: dict[str, Any], client: BinanceFuturesClient | None) -> dict[str, Any]:
    """给实盘快照补上「当日盈亏 / 巡检 / 净值曲线 / 空状态原因」四块。

    与主快照分开是为了让 early return（读不到 .env）也走同一条补全路径，
    否则前端得为两种形状各写一套判空。
    """
    now_ms = int(time.time() * 1000)
    payload["today_income"] = live_income(client, now_ms) if client is not None else {
        "date": day_str(now_ms), "realized": None, "commission": None, "funding": None,
        "source": "未读取到 .env",
    }
    payload["watch"] = live_watch_state()
    payload["equity_curve"] = live_equity_curve()
    payload["funding"] = funding_snapshot(client, payload) if client is not None else {
        "items": [], "cost_8h_usdt": None, "cost_day_usdt": None,
        "cost_day_pct_equity": None, "annual_pct_equity": None,
        "paid_today_usdt": None, "paid_7d_usdt": None, "source": "未读取到 .env",
    }
    payload["advice"] = _live_advice(client, payload.get("account") or {}) if client is not None else {}
    payload["state"] = live_state_reason(payload)
    if client is not None and not payload.get("error"):
        equity = (payload.get("account") or {}).get("equity_usdt")
        if equity:
            append_live_equity(equity, (payload.get("account") or {}).get("available_usdt"))
    return payload


def live_state_reason(payload: dict[str, Any]) -> str:
    """空状态原因码（红线 5.10）：无 key / 锁定 / 读取失败 / 无持仓 必须能分辨。"""
    if not payload.get("has_keys"):
        return "no_keys"
    if payload.get("error"):
        return "read_error"
    if not payload.get("enabled"):
        return "locked"
    if not (payload.get("positions") or []):
        return "no_positions"
    return "ok"


def live_income(client: BinanceFuturesClient, now_ms: int) -> dict[str, Any]:
    """当日（UTC）已实现盈亏与手续费，来自 /fapi/v1/income 的日聚合。

    与账户页共用 income_days()：它自带增量缓存，这里只再加一层 5 分钟 TTL，
    否则大屏 2 秒一次推送会把 30 weight 的 income 请求打成限流。
    """
    now = time.time()
    today = day_str(now_ms)
    with _LIVE_LOCK:
        cached = _LIVE_INCOME["data"]
        if cached and now - float(_LIVE_INCOME["ts"]) < LIVE_INCOME_TTL_S and _LIVE_INCOME["date"] == today:
            return cached
    try:
        days = income_days(client, now_ms)
    except Exception as exc:
        return {
            "date": today, "realized": None, "commission": None, "funding": None,
            "error": f"{type(exc).__name__}: {exc}", "source": "binance:/fapi/v1/income",
        }
    day = days.get(today)
    data = {
        "date": today,
        "realized": round(day.realized, 4) if day else 0.0,
        "commission": round(day.commission, 4) if day else 0.0,
        "funding": round(day.funding, 4) if day else 0.0,
        "pnl": round(day.trading_pnl, 4) if day else 0.0,
        "source": "binance:/fapi/v1/income",
    }
    with _LIVE_LOCK:
        _LIVE_INCOME.update({"ts": now, "date": today, "data": data})
    return data


_FUNDING_CACHE: dict[str, Any] = {"ts_ms": 0, "rates": {}}


def funding_rates_cached(client: BinanceFuturesClient, ttl_s: float = 60.0) -> dict[str, float]:
    """全市场资金费率快照（premiumIndex weight=10），60 秒缓存，避免 2 秒推送把它打成限流。"""
    now_ms = int(time.time() * 1000)
    with _LIVE_LOCK:
        if _FUNDING_CACHE["rates"] and now_ms - int(_FUNDING_CACHE["ts_ms"]) < ttl_s * 1000:
            return dict(_FUNDING_CACHE["rates"])
    try:
        rates = client.funding_rates()
    except Exception:
        return dict(_FUNDING_CACHE["rates"])  # 读失败沿用上一次，宁旧不缺
    with _LIVE_LOCK:
        _FUNDING_CACHE.update({"ts_ms": now_ms, "rates": rates})
    return dict(rates)


def funding_snapshot(client: BinanceFuturesClient, payload: dict[str, Any]) -> dict[str, Any]:
    """持仓资金费：按当前费率外推的每 8h / 每天成本，以及交易所流水里的已付金额。

    符号约定：cost > 0 表示净付出，< 0 表示净收取（空头在正费率下收钱）。
    资金费按名义计，杠杆越高同一权益下越贵，这是 12x 下最容易被忽略的成本项。
    """
    acct = payload.get("account") or {}
    equity = float(acct.get("equity_usdt") or 0.0)
    rates = funding_rates_cached(client)
    items: list[dict[str, Any]] = []
    total8 = 0.0
    for p in payload.get("positions") or []:
        symbol = str(p.get("symbol") or "")
        notional = float(p.get("qty") or 0.0) * float(p.get("mark_price") or 0.0)
        rate = float(rates.get(symbol) or 0.0)
        sign = 1.0 if p.get("side") == "LONG" else -1.0
        cost8 = sign * notional * rate
        total8 += cost8
        items.append({
            "symbol": symbol,
            "side": p.get("side"),
            "notional_usdt": round(notional, 2),
            "rate_8h_pct": round(rate * 100, 4),
            "cost_8h_usdt": round(cost8, 4),
        })
    day = total8 * 3  # 每 8 小时结算一次
    today = payload.get("today_income") or {}
    paid_7d: float | None = None
    try:
        days = income_days(client, int(time.time() * 1000))
        paid_7d = round(-sum(d.funding for d in list(days.values())[-7:]), 4)  # income 记负数=付出
    except Exception:
        paid_7d = None
    return {
        "items": items,
        "cost_8h_usdt": round(total8, 4),
        "cost_day_usdt": round(day, 4),
        "cost_day_pct_equity": round(day / equity * 100, 3) if equity else None,
        "annual_pct_equity": round(day / equity * 365 * 100, 1) if equity else None,
        "paid_today_usdt": None if today.get("funding") is None else round(-float(today["funding"]), 4),
        "paid_7d_usdt": paid_7d,
        "source": "binance:/fapi/v1/premiumIndex + /fapi/v1/income",
    }


def append_live_equity(equity_usdt: float, available_usdt: Any = None) -> None:
    """实盘净值快照：默认 5 分钟一条，与模拟盘曲线分开落盘（不混用口径）。"""
    now_ms = int(time.time() * 1000)
    with _LIVE_LOCK:
        last = int(_LIVE_EQUITY["last_ms"]) or _last_live_equity_ms()
        if last and now_ms - last < LIVE_EQUITY_GAP_MS:
            return
        _LIVE_EQUITY["last_ms"] = now_ms
    _append_log(LIVE_EQUITY, {
        "ts_ms": now_ms,
        "equity_usdt": round(float(equity_usdt), 6),
        "available_usdt": None if available_usdt is None else round(float(available_usdt), 6),
        "source": "binance:/fapi/v2/account",
    })


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _read_live_equity() -> list[dict[str, Any]]:
    """按 mtime+size 缓存：大屏 2 秒一推，不能每次都把整个 jsonl 读一遍。"""
    stamp = _file_stamp(LIVE_EQUITY)
    if stamp is None:
        return []
    if _LIVE_CURVE_CACHE["stamp"] == stamp:
        return _LIVE_CURVE_CACHE["rows"]
    rows: list[dict[str, Any]] = []
    for line in LIVE_EQUITY.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            rows.append({"ts_ms": int(rec["ts_ms"]), "equity_usdt": float(rec["equity_usdt"])})
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue  # 损坏行跳过，不猜值
    _LIVE_CURVE_CACHE.update({"stamp": stamp, "rows": rows})
    return rows


def _last_live_equity_ms() -> int:
    rows = _read_live_equity()
    return int(rows[-1]["ts_ms"]) if rows else 0


def live_equity_curve(limit: int = 288) -> list[dict[str, Any]]:
    """大屏用的净值曲线：只回最后 N 条（默认 288 × 5 分钟 ≈ 24 小时）。"""
    return _read_live_equity()[-max(1, int(limit)):]


def live_watch_state() -> dict[str, Any]:
    """最近一次巡检结果 + 近 24 小时的告警（live_watch 每 5 分钟追加一行）。"""
    stamp = _file_stamp(LIVE_WATCH_LOG)
    if stamp is None:
        return {}
    if _LIVE_WATCH_CACHE["stamp"] == stamp:
        return _LIVE_WATCH_CACHE["data"]
    rows: list[dict[str, Any]] = []
    for line in LIVE_WATCH_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    last: dict[str, Any] = dict(rows[-1]) if rows else {}
    since = int(time.time() * 1000) - 86_400_000
    last["recent_alerts"] = [
        alert
        for rec in rows if int(rec.get("ts_ms") or 0) >= since
        for alert in (rec.get("alerts") or [])
    ][-8:]
    _LIVE_WATCH_CACHE.update({"stamp": stamp, "data": last})
    return last



# ---------------------------------------------------------------- 请求体


class PaperOrderBody(BaseModel):
    symbol: str
    side: str
    quantity: float
    order_type: str = "MARKET"
    limit_price: float | None = None
    tp_price: float | None = None
    sl_price: float | None = None


class LiveOrderBody(BaseModel):
    symbol: str
    side: str
    quantity: float
    confirm: str = ""
    reduce_only: bool = False


class OptimizeBody(BaseModel):
    symbol: str = "BTCUSDT"
    freq: str = "1h"
    rounds: int = 3


# ---------------------------------------------------------------- 实时推送
# 看板自用 WS 推送，连接层由 Starlette 自带，不引入新依赖。
# weight 纪律（agents.md §5.4）：只重算「有客户端订阅」的主题，且各主题有独立
# 最小间隔。模拟/实盘快照只读本地账本 + 每个持仓一次 premiumIndex（weight 1），
# 2s 一档 ≈ 每个持仓 30 weight/min，适合盯标记价；账户快照单次 = time 1 +
# income 30（增量，只拉 3 天）+ account 5 = 36 weight，故账户仍留 15s 一档 ≈ 144/min。

ACCOUNT_PUSH_S = 15.0
TRADE_PUSH_S = 2.0
PUSH_TICK_S = 2.0
WS_TOPICS = ("account", "paper", "live", "altcoin")


class WSHub:
    """连接表 + 每连接的订阅主题；推送时只发给相关订阅者。"""

    def __init__(self) -> None:
        self._clients: dict[Any, set[str]] = {}
        self._lock = asyncio.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None

    async def add(self, ws: Any) -> None:
        async with self._lock:
            self._clients[ws] = set()

    async def drop(self, ws: Any) -> None:
        async with self._lock:
            self._clients.pop(ws, None)

    async def subscribe(self, ws: Any, topics: list[str]) -> None:
        async with self._lock:
            if ws in self._clients:
                self._clients[ws] = {t for t in topics if t in WS_TOPICS}

    def subscribed(self) -> set[str]:
        out: set[str] = set()
        for topics in self._clients.values():
            out |= topics
        return out

    async def _send(self, targets: list[Any], payload: dict[str, Any]) -> None:
        dead: list[Any] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:  # 对端已断开：下一轮清理
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.pop(ws, None)

    async def push_all(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self._clients)
        await self._send(targets, payload)

    async def push_topic(self, topic: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = [ws for ws, topics in self._clients.items() if topic in topics]
        await self._send(targets, payload)


HUB = WSHub()


def publish(payload: dict[str, Any]) -> None:
    """同步端点里的即时推送入口：协程丢回事件循环，不阻塞请求线程。"""
    loop = HUB.loop
    if loop is None or loop.is_closed():
        return
    try:
        asyncio.run_coroutine_threadsafe(HUB.push_all(payload), loop)
    except RuntimeError:  # 事件循环正在收尾
        pass


async def push_loop() -> None:
    """按主题最小间隔重算快照；无订阅者时不产生任何交易所请求。"""
    last: dict[str, float] = {}
    while True:
        await asyncio.sleep(PUSH_TICK_S)
        try:
            topics = HUB.subscribed()
            if not topics:
                last.clear()  # 无订阅者时清空计时，重新订阅后立刻推一次
                continue
            now = time.monotonic()
            if "paper" in topics and now - last.get("paper", 0.0) >= TRADE_PUSH_S:
                last["paper"] = now
                await HUB.push_topic("paper", {"type": "paper", "data": await asyncio.to_thread(paper_payload)})
            if "live" in topics and now - last.get("live", 0.0) >= TRADE_PUSH_S:
                last["live"] = now
                await HUB.push_topic("live", {"type": "live", "data": await asyncio.to_thread(live_payload)})
            if "account" in topics and now - last.get("account", 0.0) >= ACCOUNT_PUSH_S:
                last["account"] = now
                await HUB.push_topic("account", {"type": "account", "data": await asyncio.to_thread(account_snapshot)})
        except asyncio.CancelledError:
            raise
        except Exception:  # 单次失败不打断循环，下个周期再试
            continue


# 数据轨：截面读的是 processed parquet 的最后一个 bar，没有东西更新它，
# 加密池就会一直停在 11-30，而 REST 增量过的非加密白名单停在 12-04，
# 两端混进同一张截面排序，排名本身就不成立。这里只补最近几根已收盘 bar，
# 长历史仍然只走归档站（agents.md §5.3）。
BAR_REFRESH_S = 300
DATA_STATE: dict[str, Any] = {
    "checked_ms": 0,
    "as_of_ms": 0,
    "newest_open_ms": 0,
    "oldest_open_ms": 0,
    "behind": 0,
    "checked_symbols": 0,
    "bars_added": 0,
    "updated": 0,
    "errors": [],
}


def refresh_bars_once() -> dict[str, Any]:
    universe = load_config().get("universe") or {}
    symbols = list(dict.fromkeys(
        [str(s).upper() for s in (universe.get("symbols") or [])]
        + [str(s).upper() for s in (universe.get("tradable") or [])]
    ))
    freq = str((universe.get("freqs") or ["1h"])[0])
    summary = bars.refresh_all(new_client(), symbols, ROOT / "data" / "processed", interval=freq)
    DATA_STATE.update({**summary, "checked_ms": int(time.time() * 1000)})
    return summary


async def bar_loop() -> None:
    """每 BAR_REFRESH_S 检查一次：只有本地落后于「最后一根已收盘 bar」才真正去拉。"""
    while True:
        try:
            await asyncio.to_thread(refresh_bars_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 补数据失败不能拖垮驱动，只留痕
            DATA_STATE.update({
                "checked_ms": int(time.time() * 1000),
                "errors": [{"symbol": "-", "error": f"{type(exc).__name__}: {exc}"}],
            })
        await asyncio.sleep(BAR_REFRESH_S)


HEARTBEAT: dict[str, Any] = {"last_ms": 0, "sent": 0, "errors": 0}
# 账户读取失败的通知节流：错误内容不变时 10 分钟最多推一次。
# 账户一坏，心跳/巡检每一拍都会拿到同一条错误，不节流就是把群刷成报错流水。
_ACCT_ERR_NOTICE: dict[str, Any] = {"ts": 0.0, "text": ""}
ACCT_ERR_NOTICE_GAP_S = 600.0


def _acct_error_due(text: str) -> bool:
    """账户类读取失败的推送闸；错误内容变了（换了原因）立即放行。"""
    now = time.time()
    if text != _ACCT_ERR_NOTICE["text"] or now - float(_ACCT_ERR_NOTICE["ts"]) >= ACCT_ERR_NOTICE_GAP_S:
        _ACCT_ERR_NOTICE.update({"ts": now, "text": text})
        return True
    return False


def _heartbeat_s() -> int:
    try:
        return max(0, int(float((_notify_cfg().get("heartbeat_s") or 0))))
    except (TypeError, ValueError):
        return 0


def _paper_equity_series() -> list[tuple[str, float]]:
    """模拟盘日终权益快照 → [(MM-DD, 净值)]，给卡片折线用；不足两点时卡片自动退化。"""
    return [(date[5:], value) for date, value in sorted(load_equity_history().items())]


def _paper_chat() -> str:
    """模拟盘专用群：没配 paper_chat_id 时退回「仓位异动」，保证消息不会丢。"""
    cfg = _notify_cfg()
    return str(cfg.get("paper_chat_id") or cfg.get("chat_id") or "").strip()


def _public_url() -> str:
    """frp 暴露出去的公网地址；留空时摘要不带链接（config.notify.public_url）。"""
    try:
        return str(_notify_cfg().get("public_url") or "").strip()
    except Exception:
        return ""


def _heartbeat_due() -> bool:
    """心跳是否到期：由驱动循环每拍检查，不再依赖独立协程常驻。"""
    wait = _heartbeat_s()
    if wait <= 0:
        return False
    last = int(HEARTBEAT.get("last_ms") or 0)
    return (int(time.time() * 1000) - last) >= wait * 1000


async def notify_heartbeat() -> None:
    """定时推一条「还活着」：用户在飞书就能判断模型是在跟市场，还是卡住了。"""
    if not NOTIFIER.available():
        return
    paper = paper_payload()
    try:
        live = await asyncio.to_thread(live_payload)
    except Exception as exc:  # 实盘读失败不能连累模拟盘摘要
        live = {"error": _short(exchange_error(exc), 160)}
    ts_text = time.strftime("%m-%d %H:%M:%S")
    url = _public_url()
    live_series = [
        (time.strftime("%H:%M", time.localtime(int(row.get("ts_ms") or 0) / 1000)), row.get("equity_usdt"))
        for row in (live.get("equity_curve") or [])
    ]
    paper_series = _paper_equity_series()
    # 实盘与模拟盘分群推送：模拟盘那条进 paper_chat_id，不占「仓位异动」的版面
    # 账户还读不到时这张实盘心跳只剩一行错误：10 分钟内报过就跳过，别把群刷满
    live_error = str(live.get("error") or "")
    if not live_error or _acct_error_due(live_error):
        await asyncio.to_thread(
            NOTIFIER.send_card,
            build_live_brief_card(live=live, series=live_series, url=url, ts_text=ts_text),
        )
    # 模拟盘跟随停用时不再推模拟盘摘要，避免「Quanty 模拟盘」群继续收到空账本心跳。
    if bool(_follow_cfg().get("paper")):
        await asyncio.to_thread(
            NOTIFIER.send_card,
            build_paper_brief_card(paper=paper, series=paper_series, url=url, ts_text=ts_text),
            _paper_chat(),
        )
    HEARTBEAT["last_ms"] = int(time.time() * 1000)
    HEARTBEAT["sent"] += 1


async def bot_loop() -> None:
    """常驻监听群消息：@机器人 或发「仓位」→ 回一张仓位卡 + 限时原地重绘。

    走 `lark-cli event consume im.message.receive_v1 --as bot`（长连接），
    失败就退避重连；判断逻辑在 src/web/bot.py，这里只管进程与调度。
    """
    cfg = _notify_cfg()
    if not bool(cfg.get("bot_listen", False)) or not NOTIFIER.available():
        return
    keywords = tuple(str(k) for k in (cfg.get("detail_keywords") or bot.DEFAULT_KEYWORDS))
    chats = {str(cfg.get("detail_chat_id") or "").strip(), str(cfg.get("chat_id") or "").strip()} - {""}
    interval = float(cfg.get("detail_interval_s") or 30)
    refresh_s = float(cfg.get("detail_refresh_s") or 0)

    def render_paper() -> dict[str, Any]:
        return build_detail_card(paper=paper_payload(), url=_public_url())

    def render_live() -> dict[str, Any]:
        live = live_payload()
        return build_live_card(live=live, watch=live.get("watch") or {}, url=_public_url())

    renders = {"paper": render_paper, "live": render_live}

    argv = [NOTIFIER.cli_path, "event", "consume", "im.message.receive_v1", "--as", "bot"]
    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
        except OSError:
            await asyncio.sleep(10)
            continue
        try:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                text = raw.decode("utf-8", "replace").strip()
                if not text.startswith("{"):
                    continue
                try:
                    event = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not bot.should_reply(event, keywords=keywords, chats=chats):
                    continue
                await asyncio.to_thread(
                    bot.reply_with_cards,
                    event,
                    notifier=NOTIFIER,
                    renders=renders,
                    interval=interval,
                    refresh_s=refresh_s,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # 单条事件处理失败不能拖垮监听
            pass
        finally:
            with suppress(ProcessLookupError):
                proc.terminate()
            with suppress(Exception):
                await proc.wait()
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    HUB.loop = asyncio.get_running_loop()
    ALT_FEED.start()
    task = asyncio.create_task(push_loop())
    auto = asyncio.create_task(scheduler_loop())
    feed = asyncio.create_task(bar_loop())
    talk = asyncio.create_task(bot_loop())
    live_card = asyncio.create_task(live_card_loop())
    live_auto = asyncio.create_task(live_auto_loop())
    live_pending = asyncio.create_task(live_pending_loop())
    follow_task = asyncio.create_task(follow_loop())
    altcoin_task = asyncio.create_task(altcoin_loop())
    altalert_task = asyncio.create_task(altalert_loop())
    try:
        yield
    finally:
        task.cancel()
        auto.cancel()
        feed.cancel()
        talk.cancel()
        live_card.cancel()
        live_auto.cancel()
        live_pending.cancel()
        follow_task.cancel()
        altcoin_task.cancel()
        altalert_task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        with suppress(asyncio.CancelledError):
            await auto
        with suppress(asyncio.CancelledError):
            await feed
        with suppress(asyncio.CancelledError):
            await talk
        with suppress(asyncio.CancelledError):
            await live_card
        with suppress(asyncio.CancelledError):
            await live_auto
        with suppress(asyncio.CancelledError):
            await live_pending
        with suppress(asyncio.CancelledError):
            await follow_task
        with suppress(asyncio.CancelledError):
            await altcoin_task
        with suppress(asyncio.CancelledError):
            await altalert_task
        await ALT_FEED.stop()
        HUB.loop = None


# ---------------------------------------------------------------- 路由


app = FastAPI(title="Quanty 看板", docs_url=None, redoc_url=None, lifespan=lifespan)


# ---------------------------------------------------------------- 公网访问口令
# 本机 127.0.0.1 不需要口令（WEB_ACCESS_TOKEN 留空即完全保持原行为）；
# 一旦用 frp / 隧道把 8600 暴露到公网，必须在 .env 设 WEB_ACCESS_TOKEN，
# 否则任何拿到链接的人都能读模拟盘账本，还能调用 /api/paper/order 下单演练。
# 口令只从 .env 读，不落前端文件、不写进 config.yaml（agents.md §4）。

ACCESS_TOKEN_ENV = "WEB_ACCESS_TOKEN"
ACCESS_COOKIE = "quanty_access"
ACCESS_COOKIE_MAX_AGE = 30 * 86_400
ACCESS_FORM_PATH = "/__auth"
# 免口令路径：文字动画页只有几个字，不带任何账本数据，方便直接把链接发出去
PUBLIC_PATHS = {"/show"}


def access_token() -> str:
    return (os.environ.get(ACCESS_TOKEN_ENV) or "").strip()


def _token_ok(supplied: Any, expected: str) -> bool:
    text = str(supplied or "").strip()
    return bool(expected) and bool(text) and secrets.compare_digest(text, expected)


def _is_local_access(client_host: str, host_header: str) -> bool:
    """本机直连免口令：客户端地址和 Host 都必须是回环。

    只放开 127.0.0.1 / ::1 / localhost，且要求 Host 头也是回环——frp/隧道会把
    公网请求也转成 127.0.0.1 进来，单看客户端地址等于给公网开了后门。
    """
    if (client_host or "").strip() not in {"127.0.0.1", "::1", "localhost"}:
        return False
    name = (host_header or "").split(",")[0].strip()
    if name.startswith("["):
        name = name[1:name.find("]")] if "]" in name else name
    else:
        name = name.rsplit(":", 1)[0] if ":" in name else name
    return name.lower() in {"127.0.0.1", "localhost", "::1"}


def _with_access_cookie(response: Any, token: str) -> Any:
    response.set_cookie(ACCESS_COOKIE, token, max_age=ACCESS_COOKIE_MAX_AGE, httponly=True, samesite="lax")
    return response


def _login_page(message: str = "") -> str:
    tip = f'<p class="tip">{message}</p>' if message else ""
    return (
        "<!doctype html><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Quanty 看板</title>"
        "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
        "background:#0f1115;color:#e6e8ee;font:15px/1.6 system-ui,sans-serif}"
        "form{background:#171a21;padding:24px;border-radius:12px;border:1px solid #262b36;"
        "width:min(320px,86vw)}h1{font-size:15px;margin:0 0 14px;font-weight:600}"
        "input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;"
        "border:1px solid #2d3340;background:#0f1115;color:#e6e8ee;font-size:15px}"
        "button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:8px;"
        "background:#3b6cf0;color:#fff;font-size:15px;cursor:pointer}"
        ".tip{margin:10px 0 0;color:#ff7b72;font-size:13px}</style>"
        f"<form method='post' action='{ACCESS_FORM_PATH}'>"
        "<h1>输入访问口令</h1>"
        "<input name='token' type='password' autocomplete='current-password' autofocus>"
        f"<button type='submit'>进入看板</button>{tip}</form>"
    )


@app.middleware("http")
async def access_gate(request: Request, call_next):
    if request.url.path in PUBLIC_PATHS:
        return await call_next(request)
    expected = access_token()
    if not expected:
        return await call_next(request)
    if _is_local_access(
        request.client.host if request.client else "",
        request.headers.get("host") or "",
    ):
        return await call_next(request)
    if request.method == "POST" and request.url.path == ACCESS_FORM_PATH:
        # 只用 urlencoded 单字段，不引 python-multipart
        body = (await request.body()).decode("utf-8", "replace")
        form = parse_qs(body)
        if _token_ok((form.get("token") or [""])[0], expected):
            return _with_access_cookie(RedirectResponse("/", status_code=303), expected)
        return HTMLResponse(_login_page("口令不对"), status_code=401)
    query_token = request.query_params.get("token")
    if _token_ok(query_token, expected):
        # 口令只用于首次进入：换 cookie 后从 URL 上摘掉，避免链接被转发时带口令
        url = str(request.url.remove_query_params("token"))
        return _with_access_cookie(RedirectResponse(url, status_code=303), expected)
    if _token_ok(request.cookies.get(ACCESS_COOKIE), expected) or _token_ok(
        request.headers.get("x-access-token"), expected
    ):
        return await call_next(request)
    return HTMLResponse(_login_page(), status_code=401)


@app.websocket("/ws")
async def ws_stream(websocket: WebSocket) -> None:
    expected = access_token()
    local = _is_local_access(
        websocket.client.host if websocket.client else "",
        websocket.headers.get("host") or "",
    )
    if expected and not local and not (
        _token_ok(websocket.cookies.get(ACCESS_COOKIE), expected)
        or _token_ok(websocket.query_params.get("token"), expected)
    ):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    await HUB.add(websocket)
    try:
        while True:
            msg = await websocket.receive_json()
            if isinstance(msg, dict) and msg.get("type") == "subscribe":
                topics = msg.get("topics") or []
                await HUB.subscribe(websocket, [t for t in topics if isinstance(t, str)])
    except WebSocketDisconnect:
        pass
    except Exception:  # 非法帧或异常断开：静默清理
        pass
    finally:
        await HUB.drop(websocket)


@app.get("/api/overview")
def overview() -> dict[str, Any]:
    config = load_config()
    experiments = scan_experiments(ROOT / (config.get("paths") or {}).get("experiments", "experiments"))
    return {
        "generated_at_ms": int(time.time() * 1000),
        "tz_note": "展示为北京时间，底层存储为 UTC（agents.md §4）",
        "account": account_snapshot(),
        "factors": factor_status(config, experiments),
        "experiments": experiments,
        "coverage": data_coverage(config),
        "tasks": task_status(config),
        "paper": paper_payload(),
        "live": live_payload(),
        "optimize": OPTIMIZER.status(config),
    }


@app.get("/api/market")
def market(symbol: str = "BTCUSDT", interval: str = "1h", limit: int = 180) -> dict[str, Any]:
    try:
        return market_snapshot(symbol, interval, limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # 网络/代理/交易所错误一律显式返回，不编造行情
        raise HTTPException(status_code=502, detail=f"行情读取失败：{type(exc).__name__}: {exc}") from exc


@app.get("/api/paper")
def paper_state() -> dict[str, Any]:
    return paper_payload()


@app.post("/api/paper/order")
def paper_order(body: PaperOrderBody) -> dict[str, Any]:
    try:
        client = new_client()
        receipt = PAPER.place_order(
            client,
            body.symbol.strip().upper(),
            body.side.strip().upper(),
            body.quantity,
            body.order_type,
            body.limit_price,
            body.tp_price,
            body.sl_price,
        )
    except TradeRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"模拟盘下单失败：{type(exc).__name__}: {exc}") from exc
    paper = paper_payload()
    publish({"type": "paper", "data": paper})  # 其他窗口无需刷新即可看到这笔成交
    return {"ok": True, "receipt": receipt, "paper": paper}


@app.post("/api/paper/reset")
def paper_reset(cash: float | None = None, reason: str = "") -> dict[str, Any]:
    PAPER.reset(cash, reason=reason)
    paper = paper_payload()
    publish({"type": "paper", "data": paper})
    return {"ok": True, "paper": paper}


@app.get("/api/news/accuracy")
def news_accuracy() -> dict[str, Any]:
    """整点保底预测的事后成绩单：1h/4h/24h 命中率、多空平均收益、秩相关。"""
    return {"ok": True, "accuracy": news_gate.accuracy()}


# ---------------------------------------------------------------- 因子建仓（演练）
# 把截面因子读数落成纸面建仓：只写 data/paper 账本，不碰实盘。
# 因子有效性来自 experiments/ 的实测报告，不在代码里硬编码好看的 IC/IR（红线 5.11）；
# 报告里 passed=false 时照样允许演练，但响应与页面都明写「未过门槛」。

PAPER_SIGNAL_FACTOR = "feat_lowvol_20"
MOMENTUM_FACTOR = "feat_log_ret_24"   # 方向依据：24 根动量，不再用波动率排名定多空
# 仓位规模不再固定：单笔 1R 由组合风险预算决定（config.portfolio / risk_context），
# 名义 = 1R ÷ 止损宽度，再受单笔保证金上限与组合总预算约束。
# 归档通过的因子是 feat_vol_20（预登记 direction=negative，run_cycle 判定 PASS）。
# features.py 里 feat_lowvol_20 = -feat_vol_20，排序完全等价，所以下单读 lowvol，
# 证据读 vol_20 的归档报告并按预登记方向取反——不能指向从未预登记的 lowvol 报告。
PAPER_SIGNAL_REPORT = ROOT / "experiments" / "research_cs_feat_vol_20_holdout.json"
PAPER_SIGNAL_EVIDENCE_FEATURE = "feat_vol_20"
PAPER_SIGNAL_EVIDENCE_DIRECTION = "negative"
SIGNAL_LOG = ROOT / "data" / "paper" / "signals.jsonl"

# 保护价位按波动自适应：1h ATR(14) 的 sl_atr_mult 倍做止损（=1R）、tp_atr_mult 倍做止盈；
# ATR 占比过小会被手续费吃掉，过大等于没保护，所以夹在 0.2%–5% 之间。
# 5×ATR ≈ 3.3R：止盈必须比复核轨的 +3R 清仓更远，否则阶梯止盈走不到就被整笔兑现。
ATR_WINDOW = 14
# rank_enter/exit_pct 自方向改由动量决定后已不参与判定，保留只为兼容旧配置文件；
# 真正决定多空的是 mom_enter_pct（见 _momentum_side）。
DEFAULT_SIGNAL: dict[str, Any] = {
    "sl_atr_mult": 1.5,
    "tp_atr_mult": 5.0,
    "tp_widen_min_r": 0.05,
    "rank_enter_pct": 0.40,
    "rank_exit_pct": 0.60,
    "mom_enter_pct": 0.01,
}
ATR_RATIO_MIN = 0.002
ATR_RATIO_MAX = 0.05
# 排序门槛：ATR 太小说明这根 K 线基本没波动（死标的/长期停盘），
# 这类标的会被 lowvol20 排到最前面，但它们不是「低波」，而是「没成交」，必须剔出截面。
MIN_ATR_RATIO = 0.0005
# 白名单最多 6 个标的，每边上限就按白名单规模给；MAX_AUTO_TARGETS 是防呆闸，
# 目标数超过它说明白名单被改坏或排序串了，宁可不动也不许一次开一堆仓。
AUTO_TARGETS_PER_SIDE = 6
MAX_AUTO_TARGETS = 6


def _atr_ratio(df: pd.DataFrame) -> float | None:
    """最后一根已入库 K 线上的 ATR / close；不足窗口就返回 None，不硬凑。"""
    if len(df) < ATR_WINDOW + 1:
        return None
    prev_close = df["close"].shift(1)
    true_range = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    atr = true_range.rolling(ATR_WINDOW, min_periods=ATR_WINDOW).mean().iloc[-1]
    close = float(df["close"].iloc[-1])
    if not close or pd.isna(atr):
        return None
    return float(atr) / close


def signal_evidence() -> dict[str, Any]:
    """读归档报告里的因子指标与 config 里的门槛，缺失就留空，不猜。

    报告里存的是 feat_vol_20 原值（IC 为负）；下单用的是它的负数 lowvol，
    所以这里按预登记方向取反后再判定，避免看板把「负 IC」直接当成未通过。
    """
    thresholds = (load_config().get("research") or {}).get("factor_thresholds") or {}
    out: dict[str, Any] = {
        "factor": PAPER_SIGNAL_FACTOR,
        "evidence_factor": PAPER_SIGNAL_EVIDENCE_FEATURE,
        "direction": PAPER_SIGNAL_EVIDENCE_DIRECTION,
        "report": str(PAPER_SIGNAL_REPORT.relative_to(ROOT)),
        "thresholds": thresholds,
        "ic_mean": None,
        "ic_ir": None,
        "ic_positive_ratio": None,
        "passed": None,
        "label": None,
        "n_periods": None,
    }
    try:
        rows = json.loads(PAPER_SIGNAL_REPORT.read_text(encoding="utf-8"))
    except Exception:  # 报告缺失时前端显示缺口，而不是编一个指标
        return out
    for row in rows:
        if row.get("feature") != PAPER_SIGNAL_EVIDENCE_FEATURE:
            continue
        ic, ir, pos = row.get("ic_mean"), row.get("ic_ir"), row.get("ic_positive_ratio")
        flip = PAPER_SIGNAL_EVIDENCE_DIRECTION == "negative"
        ic = -ic if (flip and ic is not None) else ic
        ir = -ir if (flip and ir is not None) else ir
        pos = 1 - pos if (flip and pos is not None) else pos
        out.update({
            "ic_mean": ic,
            "ic_ir": ir,
            "ic_positive_ratio": pos,
            "label": row.get("label"),
            "n_periods": row.get("n_periods"),
            "passed": _evidence_passed(thresholds, ic, ir, pos),
        })
        break
    return out


def _evidence_passed(
    thresholds: dict[str, Any],
    ic: float | None,
    ir: float | None,
    pos: float | None,
) -> bool | None:
    """按 agents.md §5.8 的门槛判定；IC 与 IR 取绝对值，符号由预登记方向固定。"""
    if ic is None or ir is None or pos is None:
        return None
    return bool(
        abs(ic) >= float(thresholds.get("ic_min", 0.03))
        and abs(ir) >= float(thresholds.get("ir_min", 0.5))
        and pos >= float(thresholds.get("ic_positive_ratio_min", 0.55))
    )


_SIGNAL_CACHE: dict[str, Any] = {"key": None, "data": None}


def _signal_stamp(symbols: list[str]) -> tuple[float, int]:
    """用 parquet/配置的 mtime 做缓存键：数据没变就不重复读 92 个文件。"""
    base = ROOT / "data" / "processed" / "1h"
    latest = 0.0
    count = 0
    for s in symbols:
        try:
            latest = max(latest, (base / f"{s}.parquet").stat().st_mtime)
            count += 1
        except OSError:
            continue
    try:
        latest = max(latest, CONFIG_PATH.stat().st_mtime)
    except OSError:
        pass
    return (round(latest, 3), count)


def signal_cross_section() -> dict[str, Any]:
    """截面读数：每个标的取本地最新已入库 1h K 线的因子值。

    feat_lowvol_20 = -std(log_ret, 20)，IC 为正 → 低波动一端预期收益更高，
    故按因子值从高到低排序，前半做多、后半做空。
    本地 parquet 不保证含当天 K 线（REST 补洞不在本接口职责内），as_of_ms 明示截面时点。
    """
    universe_cfg = load_config().get("universe") or {}
    base_symbols = [str(s).upper() for s in (universe_cfg.get("symbols") or [])]
    tradable_symbols = [str(s).upper() for s in (universe_cfg.get("tradable") or [])]
    # 白名单标的可能不在归档池里（上市晚/非加密），但其数据已用 REST 落到同一目录，
    # 必须一起参与截面排序，否则它们永远没有排名、也就永远没有方向。
    symbols = list(dict.fromkeys(base_symbols + tradable_symbols))
    stamp = _signal_stamp(symbols)
    if _SIGNAL_CACHE["key"] == stamp and _SIGNAL_CACHE["data"] is not None:
        cached = _SIGNAL_CACHE["data"]
        return {**cached, "rows": [dict(r) for r in cached["rows"]], "cached": True}
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for symbol in symbols:
        path = ROOT / "data" / "processed" / "1h" / f"{symbol}.parquet"
        if not path.exists():
            missing.append(symbol)
            continue
        try:
            frame = pd.read_parquet(path, columns=[PAPER_SIGNAL_FACTOR, MOMENTUM_FACTOR])
        except (KeyError, ValueError):
            # 老数据可能还没算动量列；缺它只影响方向，不影响排名
            frame = pd.read_parquet(path, columns=[PAPER_SIGNAL_FACTOR])
            frame[MOMENTUM_FACTOR] = float("nan")
        series = frame[PAPER_SIGNAL_FACTOR].dropna()
        if series.empty:
            missing.append(symbol)
            continue
        mom = frame[MOMENTUM_FACTOR].dropna()
        atr = _atr_ratio(pd.read_parquet(path, columns=["high", "low", "close"]))
        rows.append({
            "symbol": symbol,
            "factor": round(float(series.iloc[-1]), 8),
            "mom_24": None if mom.empty else round(float(mom.iloc[-1]), 8),
            "atr_pct": None if atr is None else round(min(max(atr, ATR_RATIO_MIN), ATR_RATIO_MAX), 6),
            "atr_raw": None if atr is None else round(atr, 8),
            "as_of_ms": int(series.index[-1].timestamp() * 1000),
        })

    rows.sort(key=lambda r: r["factor"], reverse=True)
    excluded = [r["symbol"] for r in rows if r["atr_raw"] is None or r["atr_raw"] < MIN_ATR_RATIO]
    rows = [r for r in rows if r["atr_raw"] is not None and r["atr_raw"] >= MIN_ATR_RATIO]

    tradable = {str(s).upper() for s in ((load_config().get("universe") or {}).get("tradable") or [])}
    signal_cfg = _signal_cfg()
    risk = risk_context()
    for i, row in enumerate(rows, start=1):
        row["rank"] = i
        row["tradable"] = not tradable or row["symbol"] in tradable
        # 方向来自 24 根动量，不再由排名决定；排名只负责展示顺序与选池
        side = _momentum_side(row.get("mom_24"), None, signal_cfg)
        row.update(_priced_row(row, side, signal_cfg))
        row.update(sized_row(row, risk))

    stamps = {r["as_of_ms"] for r in rows}
    result = {
        "factor": PAPER_SIGNAL_FACTOR,
        "risk": risk,
        "rows": rows,
        "excluded_count": len(excluded),
        "universe_size": len(symbols),
        "missing_count": len(missing),
        "missing_sample": missing[:5],
        "aligned": len(stamps) <= 1,
        "as_of_ms": max(stamps) if stamps else None,
        "evidence": signal_evidence(),
        "cached": False,
    }
    _SIGNAL_CACHE["key"] = stamp
    _SIGNAL_CACHE["data"] = {**result, "rows": [dict(r) for r in rows]}
    return result


def leverage_for(sl_pct: float | None) -> float:
    """模型按波动定杠杆：要求强平距离至少 2 倍止损距离，再封顶 MAX_LEVERAGE。

    止损越宽 → 允许的杠杆越低；算出来不足 1 倍就按 1 倍（现货口径）。
    """
    if not sl_pct:
        return 1.0
    raw = 1.0 / (2 * abs(sl_pct))
    return float(max(1, min(int(MAX_LEVERAGE), int(raw))))


DEFAULT_PORTFOLIO: dict[str, Any] = {
    "enabled": True,
    "sizing": "risk",          # risk：按 1R 反推名义；margin：按保证金占用目标反推名义
    "margin_target_pct": 0.0,  # sizing=margin 时，总保证金占权益比例（1.0 = 全部权益做保证金）
    "risk_per_trade_pct": 0.005,
    "total_risk_pct": 0.03,
    "margin_cap_pct": 0.10,
    "derisk_dd_pct": 0.05,
    "halt_dd_pct": 0.10,
    "peak_tolerance": 0.01,
}


def _portfolio_cfg() -> dict[str, Any]:
    return {**DEFAULT_PORTFOLIO, **(load_config().get("portfolio") or {})}


def _gate_cfg() -> dict[str, Any]:
    cfg = load_config()
    gate = dict(cfg.get("news_gate") or {})
    # lark-cli 通常只装在插件目录里，不在服务进程的 PATH 上：
    # 闸门没写死路径时沿用 notify 段那份绝对路径，否则服务进程里永远取不到新闻。
    if not str(gate.get("cli_path") or "").strip():
        gate["cli_path"] = (cfg.get("notify") or {}).get("cli_path") or "lark-cli"
    return news_gate._cfg(gate)


def _daily_cfg() -> dict[str, Any]:
    return {
        "enabled": False, "hour_bj": 8, "chat_id": "",
        "csv": "data/meta/daily_review.csv",
        **(load_config().get("daily_review") or {}),
    }


def _run_daily_review(now_ms: int, cfg: dict[str, Any]) -> dict[str, Any]:
    """结算 → 追加 CSV → 推「持仓复盘」群。通知失败只记录，不影响驱动。"""
    payload = paper_payload()
    try:
        live = live_payload()
    except Exception as exc:  # 实盘读失败也要出模拟盘复盘，字段留空即可
        live = {"error": _short(exchange_error(exc), 160)}
    rep = daily.build(
        payload, ROOT / "data" / "paper", now_ms,
        news=news_gate.accuracy(), live=live, live_dir=LIVE_DIR,
    )
    csv_path = ROOT / str(cfg.get("csv") or "data/meta/daily_review.csv")
    if daily.has_day(csv_path, rep["date"]):
        return {"ts_ms": now_ms, "day": rep["date"], "skipped": "当天已复盘"}
    daily.append_csv(csv_path, rep)
    ncfg = _notify_cfg()
    notifier = FeishuNotifier(
        chat_id=str(cfg.get("chat_id") or ""),
        identity=str(ncfg.get("identity") or "bot"),
        enabled=bool(ncfg.get("enabled", True)),
        log_path=NOTIFY_LOG,
        cli_path=str(ncfg.get("cli_path") or ""),
    )
    sent = notifier.send(daily.markdown(rep), "daily_review")
    return {"ts_ms": now_ms, "day": rep["date"], "csv": str(csv_path), "ok": bool(sent.get("ok"))}


def risk_context(marks: dict[str, float] | None = None) -> dict[str, Any]:
    """组合层风险预算：权益、单笔 1R、组合总预算、回撤降档系数。

    权益按标记价重估；某个标的没取到标记价就退回建仓价（未实现按 0 计），
    宁可少算不可虚高。峰值落盘带容差，避免每拍写 state.json。
    """
    cfg = _portfolio_cfg()
    state = PAPER.load()
    marks = marks or {}
    unrealized = 0.0
    for symbol, pos in (state.get("positions") or {}).items():
        qty = float(pos.get("qty") or 0)
        if qty == 0:
            continue
        entry = float(pos.get("entry_price") or 0)
        unrealized += (float(marks.get(symbol) or entry) - entry) * qty
    equity = float(state.get("cash_usdt") or 0) + unrealized
    peak = PAPER.mark_peak(equity, float(cfg["peak_tolerance"]))
    dd = (peak - equity) / peak if peak > 0 else 0.0
    if not cfg["enabled"]:
        scale = 1.0
    elif dd >= float(cfg["halt_dd_pct"]):
        scale = 0.0
    elif dd >= float(cfg["derisk_dd_pct"]):
        scale = 0.5
    else:
        scale = 1.0
    return {
        "enabled": bool(cfg["enabled"]),
        "equity_usdt": round(equity, 4),
        "peak_equity_usdt": round(peak, 4),
        "drawdown_pct": round(dd, 6),
        "scale": scale,
        "halted": scale == 0.0,
        "r_usdt": round(float(cfg["risk_per_trade_pct"]) * equity * scale, 4),
        "total_risk_usdt": round(float(cfg["total_risk_pct"]) * equity * scale, 4),
        "margin_cap_usdt": round(float(cfg["margin_cap_pct"]) * equity, 4),
    }


def open_risk_usdt(positions: dict[str, Any]) -> float:
    """组合当前占用的初始风险：每笔按「建仓价 → 当前止损」计，移损到保本后归零。"""
    total = 0.0
    for pos in positions.values():
        qty = float(pos.get("qty") or 0)
        sl = pos.get("sl_price")
        if qty == 0 or sl is None:
            continue
        entry = float(pos.get("entry_price") or 0)
        per_unit = (entry - float(sl)) if qty > 0 else (float(sl) - entry)
        total += max(0.0, per_unit) * abs(qty)
    return total


def sized_row(row: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """把风险预算换算成名义与保证金，写回 row。

    1R 固定为 ctx.r_usdt，所以名义 = r / 止损宽度：宽止损的标的名义更小，
    低波标的被单笔保证金上限截断（风险随之低于预算，而不是反过来放大杠杆）。
    """
    sl_pct = row.get("sl_pct")
    lev = float(row.get("leverage") or 1.0)
    if sl_pct in (None, 0) or ctx["equity_usdt"] <= 0 or ctx["r_usdt"] <= 0:
        return {**row, "notional_usdt": 0.0, "margin_usdt": 0.0, "risk_usdt": 0.0}
    risk_pct = abs(float(sl_pct))
    margin_each = float(ctx.get("margin_each_usdt") or 0.0)
    if margin_each > 0:  # 保证金模式：先分配保证金，再由模型按 ATR 定的杠杆换算名义
        margin = min(margin_each, float(ctx["margin_cap_usdt"]))
        notional = margin * lev
    else:                # 风险模式：1R 固定，反推名义
        notional = min(ctx["r_usdt"] / risk_pct, ctx["margin_cap_usdt"] * lev)
        margin = notional / lev
    return {
        **row,
        "notional_usdt": round(notional, 2),
        "margin_usdt": round(margin, 2),
        "risk_usdt": round(notional * risk_pct, 2),
    }


def _momentum_side(
    mom: float | None,
    held: str | None,
    cfg: dict[str, Any],
) -> str | None:
    """按 24 根动量给方向；动量落在阈值内时维持原方向，空仓则不给方向。

    旧逻辑用波动率排名决定多空（前半做多、后半做空），等于按波动率开空：
    标的波动放大时排到后面就吃空单，而波动放大常发生在下跌末端，
    结果是在低点继续加空。方向改由动量决定，波动率只保留排名与选池作用。
    """
    if mom is None:
        return held
    enter = float(cfg.get("mom_enter_pct", 0.01))
    if mom > enter:
        return "BUY"
    if mom < -enter:
        return "SELL"
    return held


def _signal_cfg_for(symbol: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    """按标的取 ATR 倍数；没配覆盖就原样返回全局 cfg。

    为什么必须能覆盖：同一个倍数在不同标的上代表完全不同的难度。
    TQQQ 的 1h ATR 只有 1.27%，5×ATR 止盈要跌 6.38%，24 根内仅 29% 概率触及；
    同一倍数在 BTC 上约 5%，一天内常见。全局一套参数会让低波动标的的止盈永远够不着。
    """
    overrides = cfg.get("symbol_overrides")
    if not isinstance(overrides, dict):
        return cfg
    over = overrides.get(str(symbol or "").upper())
    if not isinstance(over, dict):
        return cfg
    merged = dict(cfg)
    merged.update(over)
    return merged


def _priced_row(row: dict[str, Any], side: str | None, cfg: dict[str, Any]) -> dict[str, Any]:
    """按方向重算保护价与杠杆：缓冲区沿用旧方向时，止损/止盈的符号必须跟着翻。

    side 为 None 表示动量没有给出方向，此时不产生保护价，调用方应跳过下单。
    """
    if side is None:
        return {"side": None, "sl_pct": None, "tp_pct": None, "leverage": None}
    cfg = _signal_cfg_for(row.get("symbol"), cfg)
    atr = row.get("atr_pct")
    sl_mult = float(cfg["sl_atr_mult"])
    tp_mult = float(cfg["tp_atr_mult"])
    out: dict[str, Any] = {"side": side}
    if atr is None:
        out["sl_pct"] = None
        out["tp_pct"] = None
    else:  # 空头方向相反：止损在上、止盈在下
        out["sl_pct"] = round(sl_mult * atr, 6) if side == "SELL" else round(-sl_mult * atr, 6)
        out["tp_pct"] = round(-tp_mult * atr, 6) if side == "SELL" else round(tp_mult * atr, 6)
    out["leverage"] = leverage_for(out["sl_pct"])
    return out


def _held_sides() -> dict[str, str]:
    """当前持仓方向：供缓冲区判定，空仓的标的不会出现在这里。"""
    positions = PAPER.load().get("positions") or {}
    out: dict[str, str] = {}
    for symbol, pos in positions.items():
        qty = float(pos.get("qty", 0))
        if qty != 0:
            out[symbol] = "BUY" if qty > 0 else "SELL"
    return out


def signal_targets(signal: dict[str, Any], held: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """可下单的目标：白名单标的 + 动量方向 + 每边最多 AUTO_TARGETS_PER_SIDE 个。

    方向由 24 根动量决定，不再是「排名前半做多、后半做空」：后者等于按波动率开空，
    标的波动放大时会被排到后半而吃空单，而波动放大常发生在下跌末端，
    结果是在低点继续加空（TQQQ 就吃过这个亏）。
    动量回落到阈值内时维持原方向（缓冲），没有持仓则不进目标集，避免阈值附近来回翻仓。
    """
    cfg = _signal_cfg()
    risk = risk_context()
    rows = [r for r in signal.get("rows", []) if r.get("tradable")]
    longs: list[dict[str, Any]] = []
    shorts: list[dict[str, Any]] = []
    for row in rows:
        side = _momentum_side(row.get("mom_24"), (held or {}).get(row["symbol"]), cfg)
        if side is None:
            continue
        priced = sized_row({**row, **_priced_row(row, side, cfg)}, risk)
        (longs if side == "BUY" else shorts).append(priced)
    return longs[:AUTO_TARGETS_PER_SIDE] + shorts[:AUTO_TARGETS_PER_SIDE]


class PaperSignalBody(BaseModel):
    margin_usdt: float | None = None  # 显式传值 = 手工覆盖；留空走组合风险预算
    reset: bool = False


@app.get("/api/paper/signal")
def paper_signal() -> dict[str, Any]:
    return signal_cross_section()


@app.post("/api/paper/signal-build")
def paper_signal_build(body: PaperSignalBody) -> dict[str, Any]:
    signal = signal_cross_section()
    targets = signal_targets(signal, _held_sides())
    if not targets:
        raise HTTPException(
            status_code=409,
            detail="没有可交易标的落在目标侧：白名单 universe.tradable 内无标的进入前/后 3，本次不建仓",
        )
    if len(targets) > MAX_AUTO_TARGETS:
        raise HTTPException(
            status_code=409,
            detail=f"目标 {len(targets)} 个，超过上限 {MAX_AUTO_TARGETS}，拒绝建仓（检查 universe.tradable）",
        )
    margin = None if body.margin_usdt is None else float(body.margin_usdt)
    if margin is not None and not 1 <= margin <= 10_000:
        raise HTTPException(status_code=400, detail=f"单标的保证金需在 1–10000 USDT，收到 {margin}")
    risk = risk_context()
    if margin is None and risk["halted"]:
        raise HTTPException(
            status_code=409,
            detail=f"权益回撤 {risk['drawdown_pct']:.1%} 触发组合熔断（halt_dd_pct），本次只平不开",
        )
    try:
        client = new_client()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取 .env 失败：{type(exc).__name__}: {exc}") from exc

    if body.reset:
        PAPER.reset()

    receipts: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for row in targets:
        try:
            lev = float(row.get("leverage") or 1.0)
            notional = margin * lev if margin is not None else float(row.get("notional_usdt") or 0)
            mark = client.mark_price(row["symbol"])
            quantity = round(notional / mark, 8)
            tp_pct = row.get("tp_pct")
            sl_pct = row.get("sl_pct")
            tp_price = round(mark * (1 + tp_pct), 8) if tp_pct is not None else None
            sl_price = round(mark * (1 + sl_pct), 8) if sl_pct is not None else None
            receipt = PAPER.place_order(
                client, row["symbol"], row["side"], quantity, "MARKET", None, tp_price, sl_price, lev,
                base_qty=quantity,
            )
            receipts.append({
                "symbol": row["symbol"],
                "side": row["side"],
                "rank": row["rank"],
                "factor": row["factor"],
                "atr_pct": row.get("atr_pct"),
                "leverage": lev,
                "mark_price": mark,
                "quantity": quantity,
                "notional_usdt": round(quantity * mark, 4),
                "tp_price": tp_price,
                "sl_price": sl_price,
                "ts_ms": receipt.get("ts_ms"),
            })
        except Exception as exc:  # 单标的失败不拖垮其余，错误原样返回
            errors.append({"symbol": row["symbol"], "side": row["side"], "error": f"{type(exc).__name__}: {exc}"})

    record = {
        "ts_ms": int(time.time() * 1000),
        "action": "SIGNAL_BUILD",
        "margin_usdt": margin,
        "risk": risk,
        "per_position_notional": {r["symbol"]: r.get("notional_usdt") for r in receipts},
        "reset": bool(body.reset),
        "signal": {k: signal[k] for k in ("factor", "as_of_ms", "aligned", "rows", "universe_size", "missing_count", "missing_sample", "evidence")},
        "receipts": receipts,
        "errors": errors,
    }
    try:
        SIGNAL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with SIGNAL_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        errors.append({"symbol": "-", "side": "-", "error": "信号记录写入失败（成交已发生，需手工补记录）"})

    paper = paper_payload()
    publish({"type": "paper", "data": paper})
    return {"ok": not errors, "signal": signal, "receipts": receipts, "errors": errors, "paper": paper}


# ---------------------------------------------------------------- 驱动层（只针对纸面账本）
# 五层职责，改一层不影响其余：
#   传感器（何时算）→ 仲裁（去重/冷却/预算）→ 风控闸（能不能动）→ 执行（幂等对齐）→ 通知（飞书）
#
# 三条传感器轨：
#   1) 定时 tick_s：价格不动也按最新截面对齐，顺手补 PROTECT / 漏单；
#   2) 价格异动：已持仓标的相对上次采样 ≥price_move 触发，单标的冷却 price_cooldown_s；
#   3) 保护价越线：风控轨，由 src/web/guard.py 的 ProtectiveGuard 判定，
#      **永远在线**——关掉重对齐不等于关掉止损。
# 另有持仓复核轨（src/web/exit_rules.py）：与风控共用同一批标记价，每 eval_s 秒
# 判一次「保本移损 / 阶梯止盈 / 峰值回吐」，只动持仓层，不改截面排名。
# 后期加轨：在 DRIVERS 里注册一个返回 DriverEvent 的函数即可，主循环不用改。
# 本地模型的模拟盘重对齐。跟随机器人后置 false：不再用因子截面自动建仓，
# 只保留守卫/复核把已有模拟仓位收尾，避免同时跑两套互相矛盾的策略。
PAPER_AUTO_ENABLED = bool(((load_config().get("drive") or {}).get("paper_auto", True)))

DEFAULT_DRIVE: dict[str, Any] = {
    "tick_s": 60,
    "active_tick_s": 30,          # 活跃时段的对齐节拍：量能 ≥ active_volume_ratio 时生效
    "active_volume_ratio": 1.2,   # 最近 1h 量 ÷ 前 20 根均量，白名单平均
    "poll_s": 5,
    "price_move": 0.01,
    "price_cooldown_s": 300,
    "max_per_hour": 12,
    "reopen_cooldown_s": 0,
    "restore_tolerance": 0.02,
}
DEFAULT_GUARD: dict[str, Any] = {
    "immediate": True,
    "confirm_ticks": 3,
    "confirm_bar": "1m",
    "first_reduce": 0.5,
    "max_reduce_times": 2,
    "step_cooldown_s": 60,
}
# 持仓复核轨（src/web/exit_rules.py）：每 60 秒重判「继续持有 / 移动止损 / 部分止盈 / 清仓」。
# 只决定持仓层怎么落袋，不改截面排名——排名仍按每小时已收盘的 1h bar 更新（红线 5.2）。
DEFAULT_EXIT: dict[str, Any] = {
    "enabled": True,
    "eval_s": 60,
    "action_cooldown_s": 300,
    "ladder_r": [1.0, 2.0, 3.0],
    "trim_fraction": 0.5,
    "giveback_r": 0.5,
}
DEFAULT_NOTIFY: dict[str, Any] = {
    "enabled": True,
    "chat_id": "",
    "identity": "bot",
    "min_interval_s": 60,
}

DRIVER_LOG = ROOT / "data" / "paper" / "drivers.jsonl"
REBALANCE_LOG = ROOT / "data" / "paper" / "rebalance.jsonl"
GUARD_LOG = ROOT / "data" / "paper" / "guard.jsonl"
NOTIFY_LOG = ROOT / "data" / "paper" / "notify.jsonl"


def _drive_cfg() -> dict[str, Any]:
    return {**DEFAULT_DRIVE, **(load_config().get("drive") or {})}


def _guard_cfg() -> dict[str, Any]:
    return {**DEFAULT_GUARD, **(load_config().get("guard") or {})}


def _exit_cfg() -> dict[str, Any]:
    return {**DEFAULT_EXIT, **(load_config().get("exit") or {})}


def _signal_cfg() -> dict[str, Any]:
    return {**DEFAULT_SIGNAL, **(load_config().get("signal") or {})}


def _notify_cfg() -> dict[str, Any]:
    return {**DEFAULT_NOTIFY, **(load_config().get("notify") or {})}


# 运行时开关：不用改配置、不用重启就能停掉逐拍推送
NOTIFY_RUNTIME: dict[str, Any] = {"every_tick": None}


def _every_tick() -> bool:
    if NOTIFY_RUNTIME["every_tick"] is not None:
        return bool(NOTIFY_RUNTIME["every_tick"])
    return bool(_notify_cfg().get("every_tick"))


@app.post("/api/notify/every-tick")
def set_every_tick(enabled: bool) -> dict[str, Any]:
    NOTIFY_RUNTIME["every_tick"] = bool(enabled)
    return {"ok": True, "every_tick": _every_tick()}


GUARD = ProtectiveGuard(
    immediate=bool(_guard_cfg().get("immediate", True)),
    confirm_ticks=int(_guard_cfg().get("confirm_ticks") or 3),
    first_reduce=float(_guard_cfg().get("first_reduce") or 0.5),
    max_reduce_times=int(_guard_cfg().get("max_reduce_times") or 2),
    step_cooldown_s=float(_guard_cfg().get("step_cooldown_s") or 60),
)
EXIT = exit_rules.ExitReviewer(
    enabled=bool(_exit_cfg().get("enabled", True)),
    eval_s=float(_exit_cfg().get("eval_s") or 60),
    action_cooldown_s=float(_exit_cfg().get("action_cooldown_s") or 300),
    ladder_r=[float(x) for x in (_exit_cfg().get("ladder_r") or [1.0, 2.0, 3.0])],
    trim_fraction=float(_exit_cfg().get("trim_fraction") or 0.5),
    giveback_r=float(_exit_cfg().get("giveback_r") or 0.5),
    time_stop_days=float(_exit_cfg().get("time_stop_days") or 0),
)
# 本帧被主动止盈动过的标的 → 动作时刻。截面没换帧之前 rebalance 不回补、也不重开，
# 否则刚落袋的仓位下一拍就被「补回目标规模 / 重新建仓」买回来，止盈等于白做。
EXIT_LOCK: dict[str, int] = {}
# 本帧被止损清仓的标的 → 止损时刻。止损后该标的在这一帧彻底封杀（死亡冷却），
# 禁止立刻反手或再次买入；下一帧截面重算后自动复活。
DEATH_LOCK: dict[str, int] = {}
NOTIFIER = FeishuNotifier(
    chat_id=str(_notify_cfg().get("chat_id") or ""),
    identity=str(_notify_cfg().get("identity") or "bot"),
    enabled=bool(_notify_cfg().get("enabled", True)),
    min_interval_s=float(_notify_cfg().get("min_interval_s") or 60),
    log_path=NOTIFY_LOG,
    cli_path=str(_notify_cfg().get("cli_path") or ""),
)

SCHEDULER: dict[str, Any] = {
    "last_ms": 0,
    "next_ms": 0,
    "last_as_of": 0,
    "last": None,
    "last_trigger": None,
    "last_reason": "",
    "log": [],
    "guard": [],
    "notify": None,
    "gate": None,
    "gate_flip": None,
    "forecast_hour": None,
    "forecast": None,
    "review_day": None,
    "review": None,
    "session": None,
    "_marks": {},
    "_move_at": {},
    "hour": None,
    "hour_count": 0,
}


@dataclass(frozen=True)
class DriverEvent:
    """传感器产出的「该算一次了」信号；只描述为什么算，不描述算什么。"""

    name: str
    reason: str


_SESSION_CACHE: dict[str, Any] = {"ts": 0.0, "value": {}}


def active_session(now: float | None = None) -> dict[str, Any]:
    """活跃时段：不看日历，看市场自己的量。

    口径：白名单标的最近一根已收盘 1h bar 的成交量 ÷ 前 20 根均量，取平均。
    ≥ active_volume_ratio（默认 1.2）判为活跃，此时对齐节拍从 tick_s 收到 active_tick_s。
    只用本地 parquet，不发请求；60 秒缓存，避免每 5 秒读一遍盘。
    """
    now = time.time() if now is None else now
    if _SESSION_CACHE["value"] and now - float(_SESSION_CACHE["ts"]) < 60:
        return _SESSION_CACHE["value"]
    drive = _drive_cfg()
    ratios: list[float] = []
    for symbol in _tradable_symbols():
        path = ROOT / "data" / "processed" / "1h" / f"{symbol}.parquet"
        if not path.exists():
            continue
        try:
            vol = pd.read_parquet(path, columns=["volume"])["volume"].astype(float)
        except Exception:
            continue
        if len(vol) < 25:
            continue
        base = float(vol.iloc[-21:-1].mean())
        if base > 0:
            ratios.append(float(vol.iloc[-1]) / base)
    ratio = sum(ratios) / len(ratios) if ratios else None
    threshold = float(drive.get("active_volume_ratio") or 1.2)
    value = {
        "active": bool(ratio is not None and ratio >= threshold),
        "ratio": round(ratio, 3) if ratio is not None else None,
        "threshold": threshold,
        "symbols": len(ratios),
        "tick_s": float(drive.get("active_tick_s") or 30) if ratio is not None and ratio >= threshold
        else float(drive.get("tick_s") or 60),
    }
    _SESSION_CACHE.update({"ts": now, "value": value})
    return value


def drv_timer(ctx: dict[str, Any]) -> DriverEvent | None:
    """定时轨：距上次对齐满 tick_s 就来一次；活跃时段自动收成 active_tick_s。"""
    session = active_session()
    SCHEDULER["session"] = session
    tick_s = float(session.get("tick_s") or ctx["drive"]["tick_s"])
    tick_ms = tick_s * 1000
    if ctx["now_ms"] - SCHEDULER["last_ms"] < tick_ms:
        return None
    tag = "（活跃时段）" if session.get("active") else ""
    return DriverEvent("timer", f"距上次对齐已满 {int(tick_s)} 秒{tag}")


def drv_price(ctx: dict[str, Any]) -> DriverEvent | None:
    """价格异动轨：已持仓标的相对上次采样越线就触发，单标的独立冷却。

    逐拍比较（采样间隔约 10 秒），所以阈值语义是「短时间内跳了 1%」，
    缓慢阴跌不会反复触发——那种情况由定时轨负责对齐。
    """
    move = float(ctx["drive"]["price_move"])
    cooldown = float(ctx["drive"]["price_cooldown_s"])
    hits: list[tuple[str, float]] = []
    for symbol, price in ctx["marks"].items():
        old = ctx["prev"].get(symbol)
        if not old:
            continue
        change = price / old - 1
        if abs(change) < move:
            continue
        if ctx["now"] - SCHEDULER["_move_at"].get(symbol, 0.0) < cooldown:
            continue
        hits.append((symbol, change))
    if not hits:
        return None
    for symbol, _ in hits:  # 冷却逐个盖章，否则未中选标的下拍会重复命中
        SCHEDULER["_move_at"][symbol] = ctx["now"]
    symbol, change = max(hits, key=lambda item: abs(item[1]))
    return DriverEvent("price", f"{symbol} 相对上次采样 {change * 100:+.2f}%（{len(hits)} 个标的越线）")


# 注册顺序即优先级：价格异动优先于定时（异动更有信息量，定时兜底）。
DRIVERS: dict[str, Any] = {"price": drv_price, "timer": drv_timer}


def audit_positions(
    signal: dict[str, Any],
    blocked_symbols: set[str] | None = None,
    trimmed_symbols: set[str] | None = None,
) -> list[dict[str, Any]]:
    """每拍体检：逐个持仓判断「是否仍符合建仓条件」，只判断、不产生任何副作用。

    这是驱动真正产出判断的地方——不是比对截面时点，而是回答每个持仓有没有违背：
    掉出目标集、方向反了、规模被减过、保护价缺失、还是被风控锁住。
    """
    blocked = blocked_symbols or set()
    trimmed = trimmed_symbols or set()
    wanted = {r["symbol"]: r for r in signal_targets(signal, _held_sides())}
    restore_tol = float(_drive_cfg()["restore_tolerance"])
    out: list[dict[str, Any]] = []
    for symbol, pos in PAPER.load()["positions"].items():
        qty = float(pos.get("qty", 0))
        if qty == 0:
            continue
        row = wanted.get(symbol)
        base = float(pos.get("base_qty") or 0)
        size_pct = round(100.0 * abs(qty) / base, 1) if base > 0 else 100.0
        item = {
            "symbol": symbol,
            "side": "LONG" if qty > 0 else "SHORT",
            "qty": round(qty, 8),
            "base_qty": round(base, 8),
            "size_pct": size_pct,
            "rank": (row or {}).get("rank"),
            "verdict": "OK",
            "advice": "HOLD",
            "reason": "",
        }
        if row is None:
            item.update(verdict="VIOLATE", advice="CLOSE", reason="已掉出目标集")
        elif (qty > 0) != (row["side"] == "BUY"):
            item.update(verdict="VIOLATE", advice="FLIP", reason=f"方向反转，目标 {row['side']}")
        elif pos.get("tp_price") is None or pos.get("sl_price") is None:
            item.update(verdict="VIOLATE", advice="PROTECT", reason="缺止盈止损")
        elif base > 0 and base - abs(qty) > base * restore_tol:
            if symbol in blocked:
                item.update(verdict="WATCH", advice="WAIT", reason="低于目标规模，止损越线观察中暂不补")
            elif symbol in trimmed:
                item.update(verdict="WATCH", advice="WAIT", reason="已主动止盈减仓，本帧不补回")
            else:
                item.update(verdict="VIOLATE", advice="RESTORE", reason="低于目标规模，应补回")
        else:
            item["reason"] = f"排名 {row['rank']} · 方向与规模一致"
        out.append(item)
    out.sort(key=lambda x: (x["verdict"] == "OK", x["symbol"]))
    return out


def rebalance_paper(blocked_symbols: set[str] | None = None, marks: dict[str, float] | None = None) -> dict[str, Any]:
    """把纸面持仓对齐到截面目标；返回本次动作明细，供页面展示。

    `blocked_symbols`：风控闸正在观察（越线未确认）的标的。这些标的即使方向正确、
    数量不足也不回补——价格还在止损外面的时候补仓等于逆着插针加仓。
    `marks`：本拍的标记价，用于把权益按市价重估（组合风险预算的分母）。
    """
    signal = signal_cross_section()
    rows = signal["rows"]
    drive = _drive_cfg()
    reopen_cooldown_s = float(drive["reopen_cooldown_s"])
    restore_tol = float(drive["restore_tolerance"])
    blocked_symbols = blocked_symbols or set()
    # 主动止盈动过的标的：本帧截面内不回补、不重开，换帧后自动解除。
    as_of = int(signal.get("as_of_ms") or 0)
    locked = {s for s, ts in EXIT_LOCK.items() if as_of and ts >= as_of}
    dead = {s for s, ts in DEATH_LOCK.items() if as_of and ts >= as_of}
    audit = audit_positions(signal, blocked_symbols, locked)
    thresholds = (load_config().get("research") or {}).get("factor_thresholds") or {}
    min_symbols = int(thresholds.get("min_symbols_per_cross_section") or 5)
    now_ms = int(time.time() * 1000)
    if len(rows) < min_symbols:
        return {
            "ok": False,
            "blocked": f"截面只有 {len(rows)} 个标的，低于门槛 {min_symbols}，不重算（agents.md §5.8）",
            "ran_ms": now_ms,
            "actions": [],
            "audit": audit,
            "errors": [],
        }

    wanted = {r["symbol"]: r for r in signal_targets(signal, _held_sides())}
    if not wanted:
        return {"ok": False, "blocked": "白名单内没有标的进入前/后 3，无需再平衡", "ran_ms": now_ms, "actions": [], "audit": audit, "errors": []}
    # 安全闸：目标数超过「每边上限 × 2」说明白名单/排序出了问题，
    # 宁可不动作，也不允许一次开出几十个仓位。
    if len(wanted) > MAX_AUTO_TARGETS:
        return {
            "ok": False,
            "blocked": f"目标 {len(wanted)} 个，超过上限 {MAX_AUTO_TARGETS}，拒绝执行（检查 universe.tradable）",
            "ran_ms": now_ms,
            "actions": [],
            "audit": audit,
            "errors": [],
        }
    try:
        client = new_client()
    except Exception as exc:
        return {"ok": False, "blocked": f"读取 .env 失败：{type(exc).__name__}: {exc}", "ran_ms": now_ms, "actions": [], "audit": audit, "errors": []}

    # 组合层风险预算：权益按本拍标记价重估，回撤降档在这里一次性定档。
    risk = risk_context(marks)
    _pcfg = _portfolio_cfg()
    if str(_pcfg.get("sizing") or "risk") == "margin":
        # 保证金模式：把目标保证金按「待开标的数」均分，杠杆仍由 ATR 决定。
        # 已有持仓也算作一份占用，避免加仓时把总保证金顶穿目标。
        slots = max(1, len(wanted))
        risk = {
            **risk,
            "margin_each_usdt": (
                risk["equity_usdt"] * float(_pcfg.get("margin_target_pct") or 0) * float(risk["scale"]) / slots
            ),
        }
    actions: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    notes: list[str] = []
    closed_at: dict[str, int] = {}
    for f in PAPER.load().get("fills") or []:  # 倒序，取每个标的最新的止盈/止损
        sym, typ = f.get("symbol"), f.get("type")
        if typ in ("TP", "SL") and sym and sym not in closed_at:
            closed_at[sym] = int(f.get("ts_ms") or 0)

    # 1) 先平掉不在目标里的
    for symbol, pos in list(PAPER.load()["positions"].items()):
        qty = float(pos.get("qty", 0))
        if qty == 0 or symbol in wanted:
            continue
        try:
            PAPER.place_order(client, symbol, "SELL" if qty > 0 else "BUY", abs(qty), "MARKET")
            actions.append({"symbol": symbol, "action": "CLOSE", "quantity": round(abs(qty), 8)})
        except Exception as exc:
            errors.append({"symbol": symbol, "action": "CLOSE", "error": f"{type(exc).__name__}: {exc}"})

    # 2) 再按目标建仓 / 反向翻仓；方向已对就跳过，但保护价缺失要补齐
    def levels(mark: float, row: dict[str, Any]) -> tuple[float | None, float | None]:
        tp_pct, sl_pct = row.get("tp_pct"), row.get("sl_pct")
        tp = round(mark * (1 + tp_pct), 8) if tp_pct is not None else None
        sl = round(mark * (1 + sl_pct), 8) if sl_pct is not None else None
        return tp, sl

    for symbol, row in wanted.items():
        pos = PAPER.load()["positions"].get(symbol)
        qty = float(pos.get("qty", 0)) if pos else 0.0
        want_long = row["side"] == "BUY"
        if qty != 0 and (qty > 0) == want_long:
            if pos and (pos.get("tp_price") is None or pos.get("sl_price") is None):
                try:
                    mark = client.mark_price(symbol)
                    tp, sl = levels(mark, row)
                    PAPER.set_protective(symbol, tp, sl)
                    actions.append({"symbol": symbol, "action": "PROTECT", "tp_price": tp, "sl_price": sl})
                except Exception as exc:
                    errors.append({"symbol": symbol, "action": "PROTECT", "error": f"{type(exc).__name__}: {exc}"})
            # 止盈只向更宽方向对齐（基准是建仓价，不是现价，避免变成追踪止盈）：
            # ATR 定出的目标比现有 TP 更远时外移，让复核轨 +1R/+2R/+3R 先跑；
            # 反向（TP 更近）不收紧——收紧止盈等于改策略，不做静默变更。
            # 移动量不足 tp_widen_min_r 个 R 视为噪声（建仓那两笔标记价差），不动。
            tp_pct = row.get("tp_pct")
            entry = float((pos or {}).get("entry_price") or 0)
            current_tp = (pos or {}).get("tp_price")
            one_r = abs(entry - float((pos or {}).get("base_sl") or (pos or {}).get("sl_price") or 0))
            if tp_pct is not None and entry > 0 and one_r > 0 and pos is not None:
                want_tp = round(entry * (1 + tp_pct), 8)
                min_move = one_r * float(_signal_cfg()["tp_widen_min_r"])
                if current_tp is None:
                    improve = min_move
                else:
                    improve = (want_tp - float(current_tp)) if qty > 0 else (float(current_tp) - want_tp)
                if improve >= min_move:
                    try:
                        PAPER.set_protective(symbol, want_tp, None)
                        actions.append({
                            "symbol": symbol, "action": "WIDEN_TP",
                            "tp_price": want_tp, "old_tp": current_tp,
                        })
                    except Exception as exc:
                        errors.append({"symbol": symbol, "action": "WIDEN_TP", "error": f"{type(exc).__name__}: {exc}"})
            # 首触减半之后把仓位补回原规模：以建仓时的 base_qty 为目标，
            # 不用当前价重算数量，否则价格漂移会天天产生无意义的小额补单。
            base_qty = float((pos or {}).get("base_qty") or 0)
            gap = base_qty - abs(qty)
            if base_qty > 0 and gap > base_qty * restore_tol:
                if symbol in blocked_symbols:
                    notes.append(f"{symbol} 仍在止损越线观察中，本次不补回 {gap:.8g}")
                    continue
                if symbol in locked:
                    notes.append(f"{symbol} 已主动止盈减仓，本帧不补回（换帧后按目标规模回补）")
                    continue
                if (pos or {}).get("trimmed_ms"):
                    notes.append(f"{symbol} 已按阶梯止盈减过仓，不再补回原规模")
                    continue
                try:
                    mark = client.mark_price(symbol)
                    PAPER.place_order(
                        client, symbol, row["side"], round(gap, 8), "MARKET",
                        leverage=float(pos.get("leverage") or row.get("leverage") or 1.0),
                    )
                    actions.append({
                        "symbol": symbol,
                        "action": "RESTORE",
                        "side": row["side"],
                        "quantity": round(gap, 8),
                        "mark_price": mark,
                    })
                except Exception as exc:
                    errors.append({"symbol": symbol, "action": "RESTORE", "error": f"{type(exc).__name__}: {exc}"})
            continue
        if qty != 0:
            try:
                PAPER.place_order(client, symbol, "SELL" if qty > 0 else "BUY", abs(qty), "MARKET")
                actions.append({"symbol": symbol, "action": "FLIP_CLOSE", "quantity": round(abs(qty), 8)})
            except Exception as exc:
                errors.append({"symbol": symbol, "action": "FLIP_CLOSE", "error": f"{type(exc).__name__}: {exc}"})
                continue
        if symbol in dead:
            notes.append(f"{symbol} 本帧已止损离场，封杀到下一根 1h 截面再评估")
            continue
        last_stop = closed_at.get(symbol, 0)
        if last_stop and now_ms - last_stop < reopen_cooldown_s * 1000:
            left = int((reopen_cooldown_s * 1000 - (now_ms - last_stop)) / 60000)
            notes.append(f"{symbol} 刚被止盈/止损平掉，冷却剩余 {left} 分钟，本次不开")
            continue
        if symbol in locked:
            notes.append(f"{symbol} 本帧已主动止盈离场，等下一根 1h 截面再决定是否重开")
            continue
        if risk["halted"]:
            notes.append(
                f"{symbol} 权益已从峰值回撤 {risk['drawdown_pct']:.1%}，触发组合熔断，本帧只平不开"
            )
            continue
        # 消息面：每个标的独立判一次（同一条资讯对 BTC 和黄金的含意不同），
        # 逆着消息面按 opposed_action 处理——half 半仓开（保留分散度）、block 直接不开。
        gate = news_gate.assess(
            symbol, row["side"],
            {"price": (marks or {}).get(symbol), "atr_pct": row.get("atr_pct"), "rank": row.get("rank")},
            _gate_cfg(),
        )
        if gate.get("opposed") and gate.get("action") == "block":
            notes.append(
                f"{symbol} 消息面逆势否决 {row['side']}（{gate.get('score')}）："
                f"{gate.get('reason') or '无理由'}，样本 {gate.get('items')} 条"
            )
            continue
        sized = sized_row(row, risk)
        if gate.get("opposed"):  # 逆势但保留仓位：名义/保证金/风险一并减半
            sized = {
                **sized,
                "notional_usdt": round(float(sized["notional_usdt"]) * 0.5, 2),
                "margin_usdt": round(float(sized["margin_usdt"]) * 0.5, 2),
                "risk_usdt": round(float(sized["risk_usdt"]) * 0.5, 2),
            }
        notional = float(sized.get("notional_usdt") or 0)
        if notional < MIN_ORDER_NOTIONAL:
            notes.append(
                f"{symbol} 按风险预算只允许 {notional:.2f} USDT 名义，低于交易所最小 "
                f"{MIN_ORDER_NOTIONAL:.0f}，跳过"
            )
            continue
        # 组合总预算：按「建仓价 → 当前止损」的剩余风险累加，移损到保本的那笔不再占额度。
        used_risk = open_risk_usdt(PAPER.load()["positions"])
        if used_risk + float(sized["risk_usdt"]) > risk["total_risk_usdt"] + 1e-9:
            notes.append(
                f"{symbol} 组合风险已用 {used_risk:.2f}，再加 {sized['risk_usdt']:.2f} 超过预算 "
                f"{risk['total_risk_usdt']:.2f} USDT，跳过"
            )
            continue
        try:
            lev = float(row.get("leverage") or 1.0)
            mark = client.mark_price(symbol)
            quantity = round(notional / mark, 8)
            tp, sl = levels(mark, row)
            PAPER.place_order(
                client, symbol, row["side"], quantity, "MARKET",
                None, tp, sl, lev, base_qty=quantity, base_sl=sl,
            )
            actions.append({
                "symbol": symbol,
                "action": "OPEN",
                "side": row["side"],
                "quantity": quantity,
                "price": mark,
                "leverage": lev,
                "notional_usdt": round(quantity * mark, 4),
                "risk_usdt": sized["risk_usdt"],
                "tp_price": tp,
                "sl_price": sl,
                "gate": gate if gate.get("items") else None,   # 开仓时依据的消息面判断，随推送发到群里
            })
        except Exception as exc:
            errors.append({"symbol": symbol, "action": "OPEN", "error": f"{type(exc).__name__}: {exc}"})

    result = {
        "ok": not errors,
        "blocked": None,
        "ran_ms": now_ms,
        "as_of_ms": signal["as_of_ms"],
        "risk": risk,
        "actions": actions,
        "errors": errors,
        "notes": notes,
        "audit": audit,
    }
    try:
        with REBALANCE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**result, "signal_rows": rows}, ensure_ascii=False) + "\n")
    except Exception:
        result["log_error"] = "再平衡记录写入失败"
    return result


def drv_marks(client: BinanceFuturesClient) -> dict[str, float]:
    """采样已持仓标的的标记价：风控与异动都只关心手上有仓的东西。

    先用批量端点（1 次请求，weight 10）取全部，失败再退回逐个取；
    止损判定必须用标记价，不能用最新成交价（插针会误杀）。
    """
    symbols = list(PAPER.load().get("positions") or {})
    if not symbols:
        return {}
    try:
        marks = client.mark_prices(symbols)
        if marks:
            return marks
    except Exception:
        pass  # 批量失败不能拖垮这一拍，退回逐个取
    out: dict[str, float] = {}
    for symbol in symbols:
        try:
            out[symbol] = client.mark_price(symbol)
        except Exception:
            continue  # 单个标的取价失败不影响其余
    return out


def closed_bar_close(client: BinanceFuturesClient, symbol: str, interval: str) -> float | None:
    """最近一根**已收盘** K 线的收盘价（红线 5.2：未完结蜡烛必须丢弃）。

    插针的判定依据就是这个值：标记价瞬时越线、但这根 K 线收盘已回到止损内侧，
    说明是插针而不是真突破。
    """
    span_ms = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}.get(interval)
    try:
        df = client.fetch_latest_klines(symbol, interval, limit=3)
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if span_ms is not None:
        now_ms = int(time.time() * 1000)
        df = df[df["open_time"].astype("int64") + span_ms <= now_ms]
    elif len(df) > 1:
        df = df.iloc[:-1]
    if df.empty:
        return None
    return float(df["close"].iloc[-1])


def guard_pass(client: BinanceFuturesClient, marks: dict[str, float]) -> dict[str, Any]:
    """风控轨：按保护价判观察/减仓/清仓。永远在线，不受 PAPER_AUTO_ENABLED 影响。"""
    interval = str(_guard_cfg().get("confirm_bar") or "1m")
    positions = PAPER.load().get("positions") or {}
    GUARD.prune(set(positions))
    now_ms = int(time.time() * 1000)
    fills: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    watching: dict[str, dict[str, Any]] = {}

    for symbol, pos in list(positions.items()):
        qty = float(pos.get("qty", 0) or 0)
        mark = marks.get(symbol)
        if qty == 0 or mark is None:
            continue
        verdict = GUARD.evaluate(
            symbol, qty, pos.get("tp_price"), pos.get("sl_price"), mark, now_ms,
            bar_close_getter=lambda s=symbol: closed_bar_close(client, s, interval),
        )
        if verdict.action == ACTION_WATCH:
            watching[symbol] = verdict.as_dict(symbol, mark)
            continue
        if verdict.action not in (ACTION_REDUCE, ACTION_CLOSE):
            continue
        close_qty = round(abs(qty) * verdict.fraction, 8)
        if close_qty <= 0:
            continue
        try:
            receipt = PAPER.place_order(
                client, symbol, "SELL" if qty > 0 else "BUY", close_qty, "MARKET",
                leverage=float(pos.get("leverage") or 1.0),
                reason=verdict.kind,
            )
        except Exception as exc:
            errors.append({"symbol": symbol, "action": verdict.kind, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if verdict.action == ACTION_CLOSE:
            GUARD.release(symbol)
            if verdict.kind == KIND_SL:
                # 止损即死亡：本帧不允许反手或再次买入，等下一帧截面重算才复活。
                DEATH_LOCK[symbol] = now_ms
        fills.append({
            "symbol": symbol,
            "action": verdict.action,
            "kind": verdict.kind,
            "fraction": verdict.fraction,
            "quantity": close_qty,
            "price": receipt.get("price"),
            "realized_pnl_usdt": receipt.get("realized_pnl_usdt"),
            "level": verdict.level,
            "reason": verdict.reason,
        })

    SCHEDULER["guard"] = list(watching.values())
    exits = exit_review(client, marks, acted={f["symbol"] for f in fills}, now_ms=now_ms, errors=errors)
    if fills or exits or errors:
        _append_log(GUARD_LOG, {"ts_ms": now_ms, "fills": fills, "exits": exits, "errors": errors})
    return {"fills": fills, "errors": errors, "watching": list(watching.values()), "exits": exits}


def exit_review(
    client: BinanceFuturesClient,
    marks: dict[str, float],
    *,
    acted: set[str],
    now_ms: int,
    errors: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """持仓复核轨：每 60 秒判一次「保本移损 / 部分止盈 / 清仓」，与保护价共用标记价。

    与风控轨同一拍已经动过的标的不再叠加，避免一次采样里被平两次。
    """
    positions = PAPER.load().get("positions") or {}
    EXIT.prune(set(positions))
    # 锁只对「当前这一帧」有效，过期即可回收；清仓后的标的已不在 positions 里，
    # 不能按持仓剪枝，否则下一个 60 秒就会把它重新开回来。
    for locks in (EXIT_LOCK, DEATH_LOCK):
        for symbol, ts in list(locks.items()):
            if now_ms - ts > 2 * 3_600_000:
                locks.pop(symbol, None)
    out: list[dict[str, Any]] = []
    for symbol, pos in list(positions.items()):
        if symbol in acted:
            continue
        qty = float(pos.get("qty", 0) or 0)
        mark = marks.get(symbol)
        if qty == 0 or mark is None:
            continue
        opened = pos.get("opened_ms")
        if not opened:
            # 老仓位没有建仓时间：从本次启动起计时，时间止损才不会永远不生效。
            opened = now_ms
            try:
                PAPER.set_opened(symbol, opened)
            except Exception:
                pass
        verdict = EXIT.evaluate(
            symbol, qty, float(pos.get("entry_price") or 0),
            pos.get("base_sl") or pos.get("sl_price"), mark, now_ms,
            opened_ms=int(opened),
        )
        if verdict.action == exit_rules.ACTION_HOLD:
            continue
        if verdict.action == exit_rules.ACTION_TRAIL:
            current = pos.get("sl_price")
            better = current is None or (
                qty > 0 and float(verdict.sl_price) > float(current)
            ) or (qty < 0 and float(verdict.sl_price) < float(current))
            if not better:
                continue
            try:
                PAPER.set_protective(symbol, None, verdict.sl_price)
            except Exception as exc:
                errors.append({"symbol": symbol, "action": "TRAIL", "error": f"{type(exc).__name__}: {exc}"})
                continue
            out.append({
                **verdict.as_dict(symbol, mark),
                "quantity": None,
                "price": None,
                "realized_pnl_usdt": None,
            })
            continue

        close_qty = round(abs(qty) * verdict.fraction, 8)
        if close_qty <= 0:
            continue
        try:
            receipt = PAPER.place_order(
                client, symbol, "SELL" if qty > 0 else "BUY", close_qty, "MARKET",
                leverage=float(pos.get("leverage") or 1.0),
                reason="PTP",
            )
        except Exception as exc:
            errors.append({"symbol": symbol, "action": verdict.action, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if verdict.action == exit_rules.ACTION_CLOSE:
            GUARD.release(symbol)
            EXIT.release(symbol)
        elif verdict.action == exit_rules.ACTION_TRIM:
            try:
                PAPER.set_trimmed(symbol, now_ms)
            except Exception:
                pass
        # 减仓与清仓都要锁住本帧：否则 rebalance 下一拍会按目标规模补回 / 重新开仓
        EXIT_LOCK[symbol] = now_ms
        out.append({
            **verdict.as_dict(symbol, mark),
            "quantity": close_qty,
            "price": receipt.get("price"),
            "realized_pnl_usdt": receipt.get("realized_pnl_usdt"),
        })

    return out


def _append_log(path: Path, record: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def drv_log(entry: dict[str, Any]) -> None:
    SCHEDULER["log"] = (SCHEDULER["log"] + [entry])[-40:]
    _append_log(DRIVER_LOG, entry)


DRIVER_LABELS = {"price": "价格异动", "timer": "定时对齐", "guard": "风控触发"}

# 上次推送过的消息面方向。重启后为空，于是重启后第一次有方向的判断就会推一条，
# 让群里立刻能看到 DeepSeek 在判什么；之后只在方向翻转时才发。
GATE_STATE: dict[str, str] = {"pushed_bias": ""}


def _tradable_symbols() -> list[str]:
    return [str(s).upper() for s in ((load_config().get("universe") or {}).get("tradable") or [])]


async def gate_watch() -> None:
    """每拍核一次消息面（内部 5 分钟缓存），只在方向翻转时推一条。

    与开仓闸门共用同一次判断：这里先算好落到缓存，rebalance 里再取就是零成本，
    所以「开仓附带依据」和「翻转提醒」看到的是同一个分数，不会互相打架。
    """
    cfg = _gate_cfg()
    if not cfg.get("enabled"):
        return
    gate = await asyncio.to_thread(news_gate.market, cfg)
    SCHEDULER["gate"] = gate
    bias = gate.get("bias") or "neutral"
    if bias == "neutral" or bias == GATE_STATE["pushed_bias"]:
        return
    prev = GATE_STATE["pushed_bias"]
    GATE_STATE["pushed_bias"] = bias
    SCHEDULER["gate_flip"] = {"from": prev, "to": bias, "ts_ms": int(time.time() * 1000)}
    if not NOTIFIER.available():
        return
    SCHEDULER["notify"] = await asyncio.to_thread(
        NOTIFIER.send_card,
        build_gate_card(gate, prev, str(cfg.get("opposed_action") or "half")),
    )


async def notify_driver(
    *,
    trigger: str,
    reason: str,
    result: dict[str, Any],
    guard: dict[str, Any],
) -> None:
    """只有真产生了动作 / 风控触发 / 失败才推；纯定时空跑不推，避免刷群。"""
    if not (
        result.get("actions") or result.get("errors")
        or guard.get("fills") or guard.get("exits") or guard.get("errors")
    ):
        return
    # 合并窗口按「消息类型」分键：止损/止盈这类仓内动作不能被同一分钟内的
    # 定时对齐消息吞掉，否则群里的动作记录会缺一条。
    key = "guard" if (guard.get("fills") or guard.get("exits")) else trigger
    if not NOTIFIER.changed(key):
        SCHEDULER["notify"] = {"ok": False, "skipped": "合并窗口内已推送一次"}
        return
    paper = paper_payload()
    card = build_driver_card(
        trigger=DRIVER_LABELS.get(trigger, trigger),
        reason=reason,
        ts_text=time.strftime("%m-%d %H:%M:%S", time.localtime()),
        actions=list(result.get("actions") or []),
        guard_fills=list(guard.get("fills") or []),
        errors=list(result.get("errors") or []) + list(guard.get("errors") or []),
        notes=list(result.get("notes") or []),
        account=paper,
        exit_actions=list(guard.get("exits") or []),
        series=_paper_equity_series(),
    )
    outcome = await asyncio.to_thread(NOTIFIER.send_card, card, _paper_chat())
    SCHEDULER["notify"] = outcome


async def notify_tick(trigger: str, reason: str, result: dict[str, Any], guard: dict[str, Any]) -> None:
    """每一拍都推的体检消息：把「模型这一拍判断了什么」原样发出去。"""
    if not NOTIFIER.available():
        return
    audit = result.get("audit") or []
    ok = sum(1 for a in audit if a.get("verdict") == "OK")
    label = {"timer": "定时", "price": "异动", "guard": "风控"}.get(trigger, trigger)
    rows: list[str] = []
    for a in audit:
        tail = "" if a.get("verdict") == "OK" else f" — {a.get('reason')}"
        rows.append(
            "{} {} {} R{} {}%{}".format(
                {"OK": "合规", "WATCH": "观察"}.get(a.get("verdict"), "违背"),
                a.get("symbol"),
                "多" if a.get("side") == "LONG" else "空",
                a.get("rank") or "-",
                a.get("size_pct"),
                tail,
            )
        )
    acts = result.get("actions") or []
    extras: list[str] = [
        "动作 " + ("无" if not acts else " · ".join(f"{x.get('action')} {x.get('symbol')}" for x in acts))
    ]
    if guard.get("fills"):
        extras.append("保护价 " + " · ".join(f"{f.get('symbol')} {f.get('type')}" for f in guard["fills"]))
    if guard.get("exits"):
        exit_labels = {"TRAIL": "移损", "TRIM": "减半", "CLOSE": "清仓"}
        extras.append("复核 " + " · ".join(
            f"{exit_labels.get(x.get('action'), x.get('action'))} {x.get('symbol')}"
            for x in guard["exits"]
        ))
    if result.get("errors"):
        extras.append(f"错误 {len(result['errors'])} 条")
    await asyncio.to_thread(
        NOTIFIER.send_card,
        build_notice_card(
            title=f"体检 · {ok}/{len(audit)} 合规",
            template="grey",
            fields=[("触发", label), ("时间", time.strftime("%H:%M:%S"))],
            sections=[("原因", [reason])] + ([("逐标的", rows)] if rows else []),
            note="\n".join(extras),
            ts_text=time.strftime("%m-%d %H:%M:%S"),
        ),
        _paper_chat(),
    )


async def driver_tick() -> None:
    """一拍驱动：采样 → 风控 → 仲裁 → 执行 → 通知。"""
    now = time.time()
    now_ms = int(now * 1000)
    drive = _drive_cfg()
    try:
        client = await asyncio.to_thread(new_client)
    except Exception as exc:
        SCHEDULER["last"] = {
            "ok": False, "blocked": f"读取 .env 失败：{type(exc).__name__}: {exc}",
            "actions": [], "errors": [],
        }
        return

    marks = await asyncio.to_thread(drv_marks, client)
    # 1) 风控轨先跑：止损保护不该等再对齐预算，也不该被小时上限卡住。
    #    同一拍里还会做持仓复核（保本移损 / 阶梯止盈 / 回吐兜底）。
    guard = await asyncio.to_thread(guard_pass, client, marks)
    if guard["fills"] or guard["exits"] or guard["errors"]:
        publish({"type": "paper", "data": paper_payload()})

    # 消息面：即使没有任何开仓候选也要判（否则仓位满员时几小时看不到一次），
    # 只在方向翻转时推，顺带把结果缓存给下面的开仓分支复用。
    await gate_watch()

    # 整点保底：白名单每个标的强制判一次并落盘，随后回填已到期的 1h/4h/24h 真实收益。
    # 与开仓路径解耦——这样「新闻到底准不准」不会因为没开仓而永远没样本。
    hour = int(now // 3600)
    if SCHEDULER.get("forecast_hour") != hour:
        SCHEDULER["forecast_hour"] = hour
        try:
            fresh = await asyncio.to_thread(news_gate.forecast, _tradable_symbols(), _gate_cfg(), marks)
            settled = await asyncio.to_thread(news_gate.settle, client)
            SCHEDULER["forecast"] = {"ts_ms": now_ms, "fresh": len(fresh), **settled}
        except Exception as exc:  # 保底轨失败不影响本拍的对齐与风控
            SCHEDULER["forecast"] = {"ts_ms": now_ms, "error": f"{type(exc).__name__}: {exc}"}

    # 每日复盘：北京时间 hour_bj 点结算前 24 小时 → 追加一行 CSV → 推「持仓复盘」群。
    # 用「日期」而不是「过了 24 小时」判重，进程当天重启也不会重复推。
    dcfg = _daily_cfg()
    bj = time.localtime(now)
    day_key = time.strftime("%Y-%m-%d", bj)
    if (
        dcfg.get("enabled")
        and bj.tm_hour == int(dcfg.get("hour_bj") or 8)
        and SCHEDULER.get("review_day") != day_key
    ):
        SCHEDULER["review_day"] = day_key
        try:
            SCHEDULER["review"] = await asyncio.to_thread(_run_daily_review, now_ms, dcfg)
        except Exception as exc:
            SCHEDULER["review"] = {"ts_ms": now_ms, "error": f"{type(exc).__name__}: {exc}"}

    # 2) 仲裁：按注册顺序取第一个触发的传感器；价格异动优先于定时。
    event: DriverEvent | None = None
    starved = ""
    if PAPER_AUTO_ENABLED:
        ctx = {"now": now, "now_ms": now_ms, "marks": marks, "prev": SCHEDULER["_marks"], "drive": drive}
        hour = int(now // 3600)
        if SCHEDULER["hour"] != hour:
            SCHEDULER["hour"] = hour
            SCHEDULER["hour_count"] = 0
        # 按注册顺序取第一个可用的事件。事件轨预算用尽不能直接 return，
        # 否则异动把 12 次额度打满之后，定时轨会被一起饿死到下一个整点。
        cap = int(drive["max_per_hour"])
        for name, fn in DRIVERS.items():
            candidate = fn(ctx)
            if candidate is None:
                continue
            if name != "timer" and SCHEDULER["hour_count"] >= cap:
                starved = f"{candidate.reason}（本小时已达 {cap} 次上限，跳过；定时轨继续）"
                continue
            event = candidate
            break
        SCHEDULER["_marks"] = marks
        if starved:
            SCHEDULER["last_reason"] = starved

    if event is None:
        # 风控/复核单独动作时也要推：止损离场与止盈落袋都该让人立刻知道。
        if guard["fills"] or guard["exits"] or guard["errors"]:
            await notify_driver(
                trigger="guard",
                reason=(
                    f"仓内动作 {len(guard['fills']) + len(guard['exits'])} 笔"
                    if guard["fills"] or guard["exits"] else "风控轨执行失败"
                ),
                result={"actions": [], "errors": []},
                guard=guard,
            )
        return

    # 定时轨不占小时预算：它本来就是幂等对齐，截面没变就不下单，
    # 卡住它只会让「每分钟对齐一次」变成「每小时 12 次」。
    if event.name != "timer":
        SCHEDULER["hour_count"] += 1
    SCHEDULER["last_trigger"] = event.name
    SCHEDULER["last_reason"] = event.reason
    # 3) 执行：唯一的对齐动作，幂等；风控正在观察的标的不回补。
    result = await asyncio.to_thread(rebalance_paper, GUARD.active(), marks)
    as_of = result.get("as_of_ms") or 0
    if SCHEDULER["last_as_of"] and as_of and as_of == SCHEDULER["last_as_of"] and not result.get("actions"):
        result = {**result, "skipped": "截面时点与目标一致，本次不动作", "actions": [], "errors": []}
    # 用决策时刻而不是执行完成时刻：否则 60 秒要再加上本次执行耗时与 10 秒轮询粒度，
    # 实际节拍会漂到 ~70 秒。
    SCHEDULER["last_ms"] = now_ms
    SCHEDULER["next_ms"] = now_ms + int(float((active_session().get("tick_s") or drive["tick_s"])) * 1000)
    SCHEDULER["last_as_of"] = as_of or SCHEDULER["last_as_of"]
    SCHEDULER["last"] = result
    drv_log({
        "ts_ms": SCHEDULER["last_ms"],
        "trigger": event.name,
        "reason": event.reason,
        "actions": result.get("actions", []),
        "blocked": result.get("blocked"),
        "skipped": result.get("skipped"),
        "as_of_ms": as_of,
        "guard_fills": guard["fills"],
        "exits": guard.get("exits") or [],
        "audit": result.get("audit") or [],
    })
    if result.get("actions"):
        publish({"type": "paper", "data": paper_payload()})
    # 4) 通知：逐拍体检模式下一拍一条，否则只在真有动作时推
    if _every_tick():
        await notify_tick(event.name, event.reason, result, guard)
    else:
        await notify_driver(trigger=event.name, reason=event.reason, result=result, guard=guard)


async def scheduler_loop() -> None:
    """驱动循环：poll_s 一拍（默认 5 秒），拍内由 DRIVERS 决定要不要真算一次。

    止损判定必须跟着采样走：60 秒一轮在暴跌里足够跌穿止损很深，滑点会明显放大。
    重对齐仍由定时轨的 tick_s（默认 60 秒）控制，两者解耦。
    """
    while True:
        try:
            await driver_tick()
            # 心跳挂在驱动拍上：独立协程一旦异常退出就再也没有「还活着」的消息，
            # 而驱动拍本来就在跑，顺带检查到期最稳。
            try:
                if _heartbeat_due():
                    await notify_heartbeat()
            except Exception:
                HEARTBEAT["errors"] += 1
            # 实盘保护单巡检挂在同一个拍上：独立协程挂了不会有人发现，
            # 而这一拍本来就在跑；间隔由 LIVE_WATCH_S 控制（5 分钟）。
            try:
                if _live_watch_due():
                    await live_watch_tick()
            except Exception as exc:
                _LIVE_WATCH["ts_ms"] = int(time.time() * 1000)
                detail = _short(exchange_error(exc), 160)
                _append_log(LIVE_WATCH_LOG, {
                    "ts_ms": _LIVE_WATCH["ts_ms"], "source": "none",
                    "items": [], "alerts": [], "recon": [],
                    "errors": [{"symbol": "", "error": detail}],
                    "error": detail,
                })
            await asyncio.sleep(float(_drive_cfg().get("poll_s") or 5))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 单次失败不打断驱动循环
            msg = f"{type(exc).__name__}: {exc}"
            SCHEDULER["last"] = {"ok": False, "blocked": msg, "actions": [], "errors": []}
            # 静默死掉的驱动最难查：这里按分钟级节流把异常写进 drivers.jsonl，
            # 否则风控还在跑、日志却停在几十分钟前，看起来像「模型不发消息」。
            now_s = time.time()
            if msg != SCHEDULER.get("_err_msg") or now_s - float(SCHEDULER.get("_err_at") or 0) >= 60:
                SCHEDULER["_err_msg"] = msg
                SCHEDULER["_err_at"] = now_s
                drv_log({
                    "ts_ms": int(now_s * 1000),
                    "trigger": "error",
                    "reason": msg,
                    "actions": [],
                    "blocked": msg,
                    "errors": [{"action": "DRIVER", "error": msg}],
                })
            await asyncio.sleep(float(_drive_cfg().get("poll_s") or 5))


@app.get("/api/live")
def live_state() -> dict[str, Any]:
    return live_payload()


def _signal_row(symbol: str) -> dict[str, Any]:
    """当前截面里该标的的那一行（含带符号的 sl_pct / tp_pct）；取不到返回空字典。

    signal_cross_section() 自带 mtime 缓存，手工单这种低频调用不会重复读 92 个 parquet。
    """
    try:
        signal = signal_cross_section()
    except Exception:
        return {}
    want = symbol.upper()
    for row in signal.get("rows") or []:
        if str(row.get("symbol") or "").upper() == want:
            return row
    return {}


def _protective_presence(client: BinanceFuturesClient, symbol: str) -> tuple[set[str], str]:
    """该标的有哪些保护单：返回 (已有类型集合, 对账来源)。

    交易所查得到就以交易所为准；查不到时退回本地 algo.jsonl，但只标记「本地有」，
    不把「本地没记录」当成「交易所没挂单」——那条结论必须由交易所数据来下。
    """
    orders = open_algo_orders(client, symbol)
    if orders is not None:
        kinds: set[str] = set()
        for order in orders:
            if order.get("symbol") != symbol:
                continue
            kind_type = str(order.get("type") or "")
            if "STOP" in kind_type:
                kinds.add("SL")
            elif "TAKE_PROFIT" in kind_type:
                kinds.add("TP")
        return kinds, "exchange"
    kinds = {
        str(rec.get("kind"))
        for rec in algo_registry(LIVE_DIR).values()
        if rec.get("symbol") == symbol and rec.get("status") == "NEW"
    }
    return kinds, "local"


def _auto_protective(
    client: BinanceFuturesClient,
    symbol: str,
    side: str,
    entry: float,
) -> dict[str, Any]:
    """下单成功后自动补 SL(1.5×ATR) / TP(5×ATR)；已有同类条件单不重复挂。"""
    out: dict[str, Any] = {"sl": None, "tp": None, "source": "exchange", "notes": [], "failed": []}
    present, source = _protective_presence(client, symbol)
    out["source"] = source
    if source == "local":
        out["notes"].append("交易所条件单查询失败，按本地 algo.jsonl 判断是否已挂")
    row = _signal_row(symbol)
    sl_pct = row.get("sl_pct")
    tp_pct = row.get("tp_pct")
    if sl_pct is None or tp_pct is None:
        out["notes"].append("该标的没有当前 ATR（不在截面内），未自动挂保护单")
        out["failed"].append("缺当前 ATR，止损/止盈都没有挂上")
        return out
    if "SL" in present:
        out["notes"].append("已有止损条件单，未重复挂")
    else:
        try:
            rec = _place_sl(client, symbol, side, entry, float(sl_pct))
            out["sl"] = {"algo_id": rec.get("algo_id"), "trigger": rec.get("trigger")}
        except TradeRejected as exc:
            out["notes"].append(_short(f"止损挂单失败：{exc}"))
            out["failed"].append(_short(f"止损挂单失败：{exc}"))
    if "TP" in present:
        out["notes"].append("已有止盈条件单，未重复挂")
    else:
        try:
            rec = place_protective_tp(client, symbol, side, entry, float(tp_pct), log_dir=LIVE_DIR)
            out["tp"] = {"algo_id": rec.get("algo_id"), "trigger": rec.get("trigger")}
        except TradeRejected as exc:
            out["notes"].append(_short(f"止盈挂单失败：{exc}"))
            out["failed"].append(_short(f"止盈挂单失败：{exc}"))
    return out


def _short(text: Any, limit: int = 120) -> str:
    """告警文案落盘/上屏前截断：交易所 msg 偶尔很长，会把右侧面板撑爆。"""
    out = str(text or "")
    return out if len(out) <= limit else out[:limit] + "…"


def _delayed_live_card(seconds: float) -> None:
    """成交后 2 秒补一次卡片：此时交易所持仓已刷新，卡片上的浮盈不是下单前那一帧。"""
    time.sleep(max(0.0, seconds))
    try:
        push_live_card()
    except Exception:
        pass


@app.post("/api/live/order")
def live_order(body: LiveOrderBody) -> dict[str, Any]:
    symbol = body.symbol.strip().upper()
    side = body.side.strip().upper()
    try:
        client = new_client()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"实盘下单失败：{type(exc).__name__}: {exc}") from exc

    # 消息面先判：结论随单一起落 orders.jsonl，事后能回答「这笔为什么逆势开」。
    # 实盘是人工决策，闸门只记录、不拦截。
    row = _signal_row(symbol)
    try:
        ctx = {
            "price": client.mark_price(symbol),
            "atr_pct": row.get("atr_pct"),
            "rank": row.get("rank"),
        }
    except Exception:
        ctx = {"atr_pct": row.get("atr_pct"), "rank": row.get("rank")}
    try:
        gate = news_gate.assess(symbol, side, ctx, _gate_cfg())
    except Exception as exc:
        gate = {
            "symbol": symbol, "side": side, "score": None, "confidence": None,
            "reason": f"闸门调用失败：{type(exc).__name__}: {exc}", "opposed": False,
            "action": "", "items": 0, "ts_ms": int(time.time() * 1000), "cached": False,
        }

    try:
        record = _live_broker(client).place_market_order(
            symbol, side, body.quantity, body.confirm, body.reduce_only, gate=gate,
        )
    except TradeRejected as exc:
        # 拒单必须进「仓位异动」：只回浏览器的话，人不在页面上就完全不知道单没下出去
        _push_live_failure("实盘下单被拒", symbol, side, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"实盘下单失败：{type(exc).__name__}: {exc}") from exc

    live = live_payload()
    # 减仓单不动保护单：closePosition 的条件单在仓位归零后自然失效，
    # 这时候补挂只会留下两张空单。只有下单后确实存在同向持仓才补。
    protective: dict[str, Any] = {}
    want_side = "LONG" if side == "BUY" else "SHORT"
    held = next(
        (p for p in (live.get("positions") or [])
         if str(p.get("symbol")) == symbol and p.get("side") == want_side),
        None,
    )
    if body.reduce_only:
        protective = {}
    elif held is None:
        protective = {"notes": ["下单后该标的不存在同向持仓（可能是平仓单），未挂保护单"]}
    else:
        entry = (record.get("fill") or {}).get("price") or record.get("mark_price")
        try:
            protective = _auto_protective(client, symbol, side, float(entry))
        except Exception as exc:
            protective = {"notes": [f"自动保护单失败：{type(exc).__name__}: {exc}"]}

    publish({"type": "live", "data": live})
    if protective.get("failed"):
        _push_live_failure("保护单未全部挂上", symbol, side, "；".join(protective["failed"]))
    # 实盘是手工单，没有任何驱动会替它发消息；不在这里推，群里就永远看不到成交
    try:
        NOTIFIER.send_card(build_live_order_card(record, gate, protective, live), _live_event_chat())
    except Exception:
        pass
    threading.Thread(target=_delayed_live_card, args=(2.0,), daemon=True).start()
    return {"ok": True, "order": record, "gate": gate, "protective": protective, "live": live}


# ---------------------------------------------------------------- 实盘巡检与卡片
# 实盘是手工开仓，但保护单不能靠手工维持：这里每 5 分钟核对一次「每笔持仓是否仍有
# 对应的 SL/TP 条件单」，缺失就以交易所数据为准补挂并告警；顺带对账本地成交流水
# 与交易所持仓，数量/方向不一致也告警（B3/B4）。


def _protective_state(
    symbol: str,
    kind: str,
    close_side: str,
    orders: list[dict[str, Any]] | None,
    local: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """某标的一类保护单是否存在。

    present=True/False 是「确定有 / 确定没有」；present=None 是「交易所查不到、
    本地也没登记」——不知道不能当成没有，否则会误补第二张止损单。
    """
    want = "STOP_MARKET" if kind == "SL" else "TAKE_PROFIT_MARKET"
    if orders is not None:
        for order in orders:
            if order.get("symbol") != symbol:
                continue
            if want not in str(order.get("type") or ""):
                continue
            if order.get("side") not in ("", close_side):
                continue
            return {"present": True, "trigger": order.get("trigger"), "algo_id": order.get("algo_id"), "source": "exchange"}
        return {"present": False, "trigger": None, "algo_id": "", "source": "exchange"}
    for algo_id, rec in local.items():
        if rec.get("symbol") != symbol or str(rec.get("kind")) != kind:
            continue
        if rec.get("status") != "NEW" or rec.get("close_side") not in (None, close_side):
            continue
        return {"present": True, "trigger": rec.get("trigger"), "algo_id": algo_id, "source": "local"}
    return {
        "present": None, "trigger": None, "algo_id": "", "source": "local",
        "reason": "交易所条件单查询失败（/fapi/v1/openAlgoOrders），本地无登记",
    }


def _reconcile(positions: list[dict[str, Any]], local_net: dict[str, float]) -> list[dict[str, Any]]:
    """本地成交流水推出的净持仓 vs 交易所持仓；本地完全没有该标的记录时不判定。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pos in positions:
        symbol = str(pos.get("symbol") or "")
        seen.add(symbol)
        local = local_net.get(symbol)
        if local is None:
            continue  # 手工/更早的仓位不在本账本里，无从对账
        qty = float(pos.get("qty") or 0) * (1 if pos.get("side") == "LONG" else -1)
        if (local > 0) != (qty > 0) or abs(local - qty) > 1e-8:
            out.append({"symbol": symbol, "local": round(local, 8), "exchange": round(qty, 8)})
    for symbol, local in local_net.items():
        if symbol not in seen:
            out.append({"symbol": symbol, "local": round(local, 8), "exchange": 0.0})
    return out


def live_watch() -> dict[str, Any]:
    """保护单巡检 + 持仓对账；结果追加到 data/live/watch.jsonl，异常只落盘不抛。"""
    now_ms = int(time.time() * 1000)
    result: dict[str, Any] = {
        "ts_ms": now_ms, "source": "exchange", "items": [], "alerts": [],
        "recon": [], "errors": [],
    }
    try:
        client = new_client()
    except Exception as exc:
        result.update({"error": _short(exchange_error(exc), 160), "source": "none"})
        _append_log(LIVE_WATCH_LOG, result)
        return result
    if not (client.cfg.api_key and client.cfg.api_secret):
        result.update({"error": "未配置密钥", "source": "none"})
        _append_log(LIVE_WATCH_LOG, result)
        return result

    acct = live_account(ttl_s=0.0)  # 巡检要最新持仓，不吃大屏那 10 秒缓存
    if acct.get("error"):
        result.update({"error": acct["error"]})
        _append_log(LIVE_WATCH_LOG, result)
        return result
    positions = acct.get("positions") or []
    orders = open_algo_orders(client)
    if orders is None:
        result["source"] = "local"
    # 通道锁着时只核对与告警，不发任何交易类请求（保护单也算交易请求）
    broker = _live_broker(client)
    can_place = broker.enabled()
    follow_on = _follow_enabled()
    follow_levels = follow.levels() if follow_on else {}
    local = algo_registry(LIVE_DIR)
    previous = live_watch_state()
    prev_items = {str(i.get("symbol")): i for i in (previous.get("items") or [])}
    prev_recon = {f"{r.get('symbol')}:{r.get('local')}:{r.get('exchange')}" for r in (previous.get("recon") or [])}

    for pos in positions:
        symbol = str(pos.get("symbol") or "")
        side = "BUY" if pos.get("side") == "LONG" else "SELL"
        close_side = "SELL" if side == "BUY" else "BUY"
        entry = float(pos.get("entry_price") or 0)
        item: dict[str, Any] = {
            "symbol": symbol, "side": pos.get("side"), "qty": pos.get("qty"),
            "entry": entry, "mark": pos.get("mark_price"), "sl": {}, "tp": {},
        }
        for kind in ("SL", "TP"):
            state = _protective_state(symbol, kind, close_side, orders, local)
            cur = state.get("present")
            if cur is False and orders is not None and can_place:
                # 只有「交易所确认没有」才补挂；查不到就只告警，避免挂出重复止损单
                if follow_on:
                    # 跟随模式：用机器人最近一次播报的价位补挂，绝不按 ATR 重算——
                    # ATR 止损与机器人的结构止损是两套价格，混用会让仓位按错的价位离场。
                    level = follow_levels.get(symbol) or {}
                    trigger = level.get("sl") if kind == "SL" else level.get("tp")
                    if not trigger:
                        state["action"] = "跟随模式：机器人未给该保护价，未补挂"
                    else:
                        try:
                            with _PROTECT_LOCK:
                                rec = place_algo_order(
                                    client, symbol, kind, side, float(trigger),
                                    log_dir=LIVE_DIR, entry_price=float(level.get("entry") or entry),
                                )
                            state["action"] = f"按机器人价位补挂 @ {_price_text(rec.get('trigger'))}"
                            state.update({"present": True, "algo_id": rec.get("algo_id"), "trigger": rec.get("trigger")})
                        except TradeRejected as exc:
                            state["action"] = _short(f"补挂失败：{exc}")
                else:
                    row = _signal_row(symbol)
                    pct = row.get("sl_pct") if kind == "SL" else row.get("tp_pct")
                    if pct is None:
                        state["action"] = "无法补挂：缺当前 ATR"
                    else:
                        try:
                            if kind == "SL":
                                rec = _place_sl(client, symbol, side, entry, float(pct))
                            else:
                                rec = place_protective_tp(client, symbol, side, entry, float(pct), log_dir=LIVE_DIR)
                            state["action"] = f"已补挂 @ {_price_text(rec.get('trigger'))}"
                            state.update({"present": True, "algo_id": rec.get("algo_id"), "trigger": rec.get("trigger")})
                        except TradeRejected as exc:
                            state["action"] = _short(f"补挂失败：{exc}")
            elif cur is False and not can_place:
                state["action"] = "通道未开闸，未补挂"
            prev_item = prev_items.get(symbol)
            prev_state = (prev_item or {}).get("sl" if kind == "SL" else "tp") or {}
            # 只在「有→无 / 无→未知 / 新持仓」时告警：同一状态每 5 分钟重复推就是噪音
            if cur is not True and (prev_item is None or prev_state.get("present") is not cur):
                result["alerts"].append({
                    "ts_ms": now_ms, "symbol": symbol, "kind": kind,
                    "message": f"{'止损' if kind == 'SL' else '止盈'}{'缺失' if cur is False else '无法核对'}",
                })
            item["sl" if kind == "SL" else "tp"] = state
        result["items"].append(item)

    local_net = expected_positions(LIVE_DIR)
    result["recon"] = _reconcile(positions, local_net)
    # 手工开的仓没有本地成交流水，对账无从谈起；把这个状态说清楚，
    # 否则「对账一致」会被误读成「交易所持仓已被核对过」。
    result["recon_checked"] = sum(1 for p in positions if str(p.get("symbol")) in local_net)
    if orders is None:
        result["errors"].append({"symbol": "", "error": "openAlgoOrders 查询失败，已退回本地 algo.jsonl"})

    # 成交回报：持仓里的标的 + 上一拍还持有的标的（这一拍可能刚被止损扫掉）+ 挂过条件单的标的
    scope = {str(p.get("symbol")) for p in positions if p.get("symbol")}
    scope |= {str(s) for s in prev_items if s}
    scope |= {str(rec.get("symbol")) for rec in local.values() if rec.get("symbol")}
    try:
        fresh_trades = _live_trade_scan(client, scope, local)
    except Exception as exc:
        fresh_trades = []
        result["errors"].append({"symbol": "", "error": f"成交扫描失败：{type(exc).__name__}"})
    result["trades"] = len(fresh_trades)
    if fresh_trades and NOTIFIER.available():
        NOTIFIER.send_card(
            build_trade_receipt_card(fresh_trades, ts_text=time.strftime("%m-%d %H:%M:%S", time.localtime())),
            _live_event_chat(),
        )

    _live_funding_scan(client)

    try:
        # 跟随模式不做保本上移：止损价位由机器人播报决定，本地再抬一次会提前离场。
        result["breakeven"] = [] if follow_on else _breakeven_tick(client, positions, orders, can_place)
    except Exception as exc:
        result["breakeven"] = []
        result["errors"].append({"symbol": "", "error": f"保本止损失败：{_short(exchange_error(exc))}"})
    for action in result["breakeven"]:
        if action.get("status") == "OK" and NOTIFIER.available():
            NOTIFIER.send_card(
                build_notice_card(
                    title=f"保本止损已上移 · {action.get('symbol')}",
                    template="turquoise",
                    fields=[
                        ("浮盈", f"{action.get('r_multiple')}R"),
                        ("新止损", _price_text(action.get("trigger"))),
                    ],
                    note="此后回到开仓价即离场，不再亏本金",
                    ts_text=time.strftime("%m-%d %H:%M:%S"),
                ),
                _live_event_chat(),
            )

    risk = _live_risk_items(acct, positions, result["items"], broker.state().get("today") or {}, _live_risk_cfg())
    result["risk"] = risk
   # _live_risk_push(risk)

    _append_log(LIVE_WATCH_LOG, result)

    fresh_recon = [r for r in result["recon"] if f"{r.get('symbol')}:{r.get('local')}:{r.get('exchange')}" not in prev_recon]
    prev_errors = {str(e.get("error")) for e in (previous.get("errors") or [])}
    fresh_errors = [e for e in result["errors"] if str(e.get("error")) not in prev_errors]
    if (result["alerts"] or fresh_recon or fresh_errors) and NOTIFIER.available():
        card = build_live_watch_card({
            **result,
            "recon": fresh_recon,
            "errors": fresh_errors,
            # 本地流水看不到手工平仓，这类不一致核对后忽略即可
            "note": "注：本地流水看不到手工平仓；手工单导致的不一致核对后忽略即可。" if fresh_recon and not result["alerts"] else "",
            "ts_text": time.strftime("%m-%d %H:%M:%S", time.localtime()),
        })
        if NOTIFIER.changed("live_watch", time.time()):
            NOTIFIER.send_card(card)
    return result


def _live_watch_due() -> bool:
    return int(time.time() * 1000) - int(_LIVE_WATCH["ts_ms"]) >= LIVE_WATCH_S * 1000


def _read_jsonl_path(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            rows.append(rec)
    return rows


def _live_event_chat() -> str:
    """「仓位异动」群：成交回报、保护单失败、风控告警都走这里，不进「仓位详情」。"""
    return str(_notify_cfg().get("chat_id") or "").strip()


def _push_live_failure(title: str, symbol: str, side: str, detail: str) -> None:
    if not NOTIFIER.available():
        return
    NOTIFIER.send_card(
        build_notice_card(
            title=title,
            template="red",
            fields=[("标的", symbol), ("方向", side)],
            note=_short(detail, 200),
            ts_text=time.strftime("%m-%d %H:%M:%S"),
        ),
        _live_event_chat(),
    )


def _cfg_num(cfg: dict[str, Any], key: str, default: float) -> float:
    """数值配置：显式写 0 要当 0（关掉冷却/阈值），只有缺省或写错才用默认值。"""
    value = cfg.get(key)
    try:
        return float(default if value is None else value)
    except (TypeError, ValueError):
        return float(default)


def _live_risk_cfg() -> dict[str, Any]:
    cfg = load_config().get("live_risk") or {}
    try:
        quota = [float(x) for x in (cfg.get("quota_alert_pct") or [60, 90])]
    except (TypeError, ValueError):
        quota = [60.0, 90.0]
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "position_loss_pct": _cfg_num(cfg, "position_loss_pct", 10.0),
        "liq_distance_mult": _cfg_num(cfg, "liq_distance_mult", 2.0),
        "drawdown_pct": _cfg_num(cfg, "drawdown_pct", 8.0),
        "quota_alert_pct": quota,
        "cooldown_s": _cfg_num(cfg, "cooldown_s", 3600.0),
        "pnl_alert_usdt": _cfg_num(cfg, "pnl_alert_usdt", 1.0),
        "pnl_cooldown_s": _cfg_num(cfg, "pnl_cooldown_s", 900.0),
    }


# 成交价与条件单触发价的相对偏差容忍度：STOP_MARKET / TAKE_PROFIT_MARKET 触发后
# 按市价成交，滑点远小于这个量级；用它区分「是哪张条件单触发的」。
TRADE_SOURCE_PRICE_TOL = 0.003


def _trade_source(trade: dict[str, Any], local: dict[str, dict[str, Any]]) -> str:
    """这笔平仓是谁触发的：在仍挂着的条件单里找触发价最接近成交价的那张。

    旧实现只比较 symbol + close_side 就返回遍历到的第一张，同一标的同时挂着
    SL 与 TP 时等于随机贴标签（实测 ETH +1.3504 被标成 SL、TQQQ -0.7818 被标成 TP）。
    条件单触发后交易所生成的是普通订单，orderId 与 algoId 不同，无法按单号精确对上，
    所以改用「成交价 ≈ 触发价」作为判据，并取偏差最小的一张。
    对不上任何一张时返回 manual —— 宁可漏标，不可错标。
    """
    px = float(trade.get("price") or 0)
    if px <= 0:
        return "manual"
    best_kind, best_gap = "manual", None
    for rec in local.values():
        if rec.get("status") != "NEW":
            continue
        if rec.get("symbol") != trade.get("symbol"):
            continue
        if rec.get("close_side") != trade.get("side"):
            continue
        kind = str(rec.get("kind") or "")
        if kind not in ("SL", "TP"):
            continue
        try:
            trig = float(rec.get("trigger") or 0)
        except (TypeError, ValueError):
            continue
        if trig <= 0:
            continue
        gap = abs(px - trig) / trig
        if gap > TRADE_SOURCE_PRICE_TOL:
            continue
        if best_gap is None or gap < best_gap:
            best_kind, best_gap = kind, gap
    return best_kind


def _live_trade_scan(
    client: BinanceFuturesClient,
    symbols: set[str],
    local: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """扫交易所成交（含条件单触发）。首次运行只播种不推送，避免部署当下补发一堆旧成交。"""
    path = live_trades_path(LIVE_DIR)
    seeding = not path.exists()
    seen = {str(r.get("id")) for r in _read_jsonl_path(path)}
    own = {
        str(r.get("order_id"))
        for r in _read_jsonl_path(LIVE_DIR / "fills.jsonl")
        if r.get("order_id") is not None
    }
    since = int(time.time() * 1000) - LIVE_TRADE_LOOKBACK_MS
    fresh: list[dict[str, Any]] = []
    for symbol in sorted(symbols):
        try:
            trades = recent_user_trades(client, symbol, since)
        except Exception:
            continue  # 单个标的查询失败不影响其他标的
        for trade in trades:
            tid = str(trade.get("id") or "")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            if str(trade.get("order_id")) in own:
                _append_log(path, {**trade, "source": "own", "notified": False})
                continue
            source = _trade_source(trade, local)
            _append_log(path, {**trade, "source": source, "notified": not seeding})
            if seeding:
                continue
            if source in ("SL", "TP") or abs(float(trade.get("realized") or 0)) > 1e-9:
                fresh.append({**trade, "source": source})
    return fresh


def _pnl_alert(live: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any] | None:
    """合计浮盈较上次提醒变化 ≥ 阈值才出一条；持仓集合变了只重置基准，不提醒。"""
    threshold = float(cfg.get("pnl_alert_usdt") or 0.0)
    if threshold <= 0:
        return None
    positions = live.get("positions") or []
    signature = tuple(sorted(str(p.get("symbol")) for p in positions))
    total = sum(float(p.get("unrealized_usdt") or 0) for p in positions)
    state = _LIVE_PNL_STATE
    now = time.time()
    if signature != state["signature"]:
        state.update({"signature": signature, "last": total, "ts": now})
        return None
    if state["last"] is None:
        state.update({"last": total, "ts": now})
        return None
    delta = total - float(state["last"])
    if abs(delta) < threshold:
        return None
    if now - float(state["ts"]) < _cfg_num(cfg, "pnl_cooldown_s", 900.0):
        return None
    state.update({"last": total, "ts": now})
    rows = [
        f"{pos.get('symbol')} {float(pos.get('unrealized_usdt') or 0):+.2f}"
        for pos in positions[:5]
    ]
    return build_notice_card(
        title=f"实盘浮盈变化 {delta:+.2f} USDT",
        template="green" if delta >= 0 else "red",
        fields=[("合计浮盈", f"{total:+.2f} USDT"), ("较上次", f"{delta:+.2f} USDT"), ("阈值", f"{threshold:g} USDT")],
        sections=[("逐标的", rows)] if rows else [],
        ts_text=time.strftime("%m-%d %H:%M:%S"),
    )


def _live_pnl_watch(live: dict[str, Any]) -> None:
    card = _pnl_alert(live, _live_risk_cfg())
    if card and NOTIFIER.available():
        NOTIFIER.send_card(card, _live_event_chat())


def _live_funding_scan(client: BinanceFuturesClient) -> None:
    """资金费到账（每 8 小时一次）：首次播种，之后只推新增，避免重启补发历史。"""
    now_ms = int(time.time() * 1000)
    if now_ms - int(_LIVE_FUNDING["ts_ms"]) < LIVE_FUNDING_SCAN_S * 1000:
        return
    _LIVE_FUNDING["ts_ms"] = now_ms
    path = live_funding_path(LIVE_DIR)
    seeding = not path.exists()
    seen = {str(r.get("id")) for r in _read_jsonl_path(path)}
    try:
        rows = recent_funding(client, now_ms - LIVE_FUNDING_LOOKBACK_MS)
    except Exception:
        return
    fresh: list[dict[str, Any]] = []
    for row in rows:
        rid = str(row.get("id") or "")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        _append_log(path, {**row, "notified": not seeding})
        if not seeding and abs(float(row.get("income") or 0)) > 0:
            fresh.append(row)
    if fresh and NOTIFIER.available():
        total = sum(float(row.get("income") or 0) for row in fresh)
        NOTIFIER.send_card(
            build_notice_card(
                title="资金费到账",
                template="green" if total >= 0 else "red",
                fields=[("合计", f"{total:+.4f} USDT"), ("笔数", f"{len(fresh)} 笔")],
                sections=[("逐笔", [
                    f"{row.get('symbol') or '—'} {float(row.get('income') or 0):+.4f} {row.get('asset') or 'USDT'}"
                    for row in fresh
                ])],
                ts_text=time.strftime("%m-%d %H:%M:%S"),
            ),
            _live_event_chat(),
        )


def _live_risk_items(
    account: dict[str, Any],
    positions: list[dict[str, Any]],
    watch_items: list[dict[str, Any]],
    today: dict[str, Any],
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    """浮亏 / 强平距离 / 权益回撤 / 当日额度四项阈值检查；每项各有冷却，不刷屏。"""
    if not cfg.get("enabled"):
        return []
    now_s = time.time()
    items: list[dict[str, Any]] = []

    def due(key: str) -> bool:
        if now_s - float(_LIVE_RISK_SENT.get(key, 0.0)) < float(cfg["cooldown_s"]):
            return False
        _LIVE_RISK_SENT[key] = now_s
        return True

    by_symbol = {str(i.get("symbol")): i for i in watch_items}
    for pos in positions:
        symbol = str(pos.get("symbol") or "")
        mark = float(pos.get("mark_price") or 0)
        notional = abs(float(pos.get("qty") or 0)) * mark
        pnl = float(pos.get("unrealized_usdt") or 0)
        if notional > 0 and pnl <= -notional * float(cfg["position_loss_pct"]) / 100:
            if due(f"loss:{symbol}"):
                items.append({"key": "loss", "text": f"{symbol} 浮亏 {pnl:+.2f} USDT（名义的 {pnl / notional * 100:.1f}%）"})
        liq = pos.get("liq_price")
        sl = ((by_symbol.get(symbol) or {}).get("sl") or {}).get("trigger")
        if mark > 0 and liq and sl:
            liq_dist = abs(mark - float(liq)) / mark
            sl_dist = abs(mark - float(sl)) / mark
            if sl_dist > 0 and liq_dist < sl_dist * float(cfg["liq_distance_mult"]):
                if due(f"liq:{symbol}"):
                    items.append({
                        "key": "liq",
                        "text": (
                            f"{symbol} 强平距离 {liq_dist * 100:.2f}% < "
                            f"{float(cfg['liq_distance_mult']):.1f}× 止损距离 {sl_dist * 100:.2f}%"
                        ),
                    })

    equity = float(account.get("equity_usdt") or 0)
    curve = live_equity_curve(288)
    if equity > 0 and curve:
        peak = max(float(r.get("equity_usdt") or 0) for r in curve)
        if peak > 0 and (peak - equity) / peak * 100 >= float(cfg["drawdown_pct"]):
            if due("drawdown"):
                items.append({
                    "key": "drawdown",
                    "text": f"权益回撤 {(peak - equity) / peak * 100:.2f}%（当前 {equity:.2f} / 24h 峰值 {peak:.2f} USDT）",
                })

    used = float(today.get("open_margin_usdt") or 0)
    daily_cap = float(_live_limits()["max_daily_margin"])
    if daily_cap > 0:
        pct = used / daily_cap * 100
        for threshold in cfg["quota_alert_pct"]:
            # 额度是一次性跨线提醒：按 UTC 日期定 key，当天只提一次
            key = f"quota:{today.get('date_utc')}:{threshold:g}"
            if pct >= threshold and key not in _LIVE_RISK_SENT:
                _LIVE_RISK_SENT[key] = now_s
                items.append({
                    "key": "quota",
                    "text": f"当前占用保证金 {pct:.0f}%（{used:.2f} / {daily_cap:g} USDT）",
                })
    return items


def _live_risk_push(items: list[dict[str, Any]]) -> None:
    if not items or not NOTIFIER.available():
        return
    NOTIFIER.send_card(
        build_notice_card(
            title="实盘风险提醒",
            template="orange",
            sections=[("触发项", [item["text"] for item in items])],
            ts_text=time.strftime("%m-%d %H:%M:%S"),
        ),
        _live_event_chat(),
    )


def _position_margin(client: BinanceFuturesClient, pos: dict[str, Any]) -> float:
    """该笔已占用的保证金：名义 ÷ 交易所杠杆。"""
    lev = float(leverage_map(client).get(str(pos.get("symbol"))) or 1.0)
    return abs(float(pos.get("qty") or 0)) * float(pos.get("mark_price") or 0) / max(lev, 1.0)


_LIVE_HELD_SNAP: dict[str, str] = {}  # 上一拍看到的持仓（标的 → 方向）
_LIVE_EXIT_TS: dict[str, int] = {}    # 标的 → 观察到平仓的时刻（毫秒）


_TAKE_PROFIT_PATH = ROOT / "data" / "live" / "take_profit.json"


def _take_profit_cfg() -> dict[str, Any]:
    cfg = load_config().get("live_take_profit") or {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "target_pct": float(cfg.get("target_pct", 0.10)),
        "reset_on_flatten": bool(cfg.get("reset_on_flatten", True)),
        "cooldown_s": float(cfg.get("cooldown_s", 0) or 0),
    }


def _take_profit_cooldown_left() -> int:
    """落袋后的冷却剩余秒数。0 = 不在冷却，可以开仓。"""
    cd = _take_profit_cfg()["cooldown_s"]
    if cd <= 0:
        return 0
    fired = float(_take_profit_read().get("fired_at_ms") or 0)
    if fired <= 0:
        return 0
    left = cd - (time.time() * 1000 - fired) / 1000.0
    return max(0, int(left))


def _take_profit_read() -> dict[str, Any]:
    if not _TAKE_PROFIT_PATH.exists():
        return {}
    try:
        return json.loads(_TAKE_PROFIT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _take_profit_write(state: dict[str, Any]) -> None:
    _TAKE_PROFIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _TAKE_PROFIT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_TAKE_PROFIT_PATH)


def _live_take_profit(
    broker: Any,
    client: BinanceFuturesClient,
    acct: dict[str, Any],
    positions: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """权益相对本轮基准涨到目标比例 → 全平落袋。

    基准只在「首次运行」与「每次落袋后」重置，不逐拍跟随权益：
    跟随会让基准被 pegged 在峰值，「涨上去又跌回来」就永远等不到触发。
    这一步只减敞口，不占单笔/日额度，也不受 reopen 冷却约束。
    """
    cfg = _take_profit_cfg()
    if not cfg["enabled"]:
        return None
    equity = float(acct.get("equity_usdt") or 0)
    if equity <= 0:
        return None

    state = _take_profit_read()
    baseline = float(state.get("baseline_usdt") or 0)
    if baseline <= 0:
        # 首次运行：把当前权益记为基准，避免一笔历史涨幅被误判成这一轮赚的
        _take_profit_write({"baseline_usdt": equity, "armed_at_ms": int(time.time() * 1000)})
        return None

    gain = equity / baseline - 1.0
    if gain < cfg["target_pct"] or not positions:
        return None

    flattened: list[str] = []
    errors: list[str] = []
    for pos in positions:
        symbol = str(pos.get("symbol") or "")
        qty = abs(float(pos.get("qty") or 0))
        if not symbol or qty <= 0:
            continue
        side = "SELL" if pos.get("side") == "LONG" else "BUY"
        try:
            broker.place_market_order(
                symbol, side, qty, f"{symbol}:{side}",
                reduce_only=True, origin="take_profit",
            )
            flattened.append(symbol)
        except Exception as exc:
            errors.append(f"{symbol}: {_short(exchange_error(exc))}")

    after = baseline
    if cfg["reset_on_flatten"]:
        after = float(live_account(ttl_s=0).get("equity_usdt") or equity)
    _take_profit_write({
        "baseline_usdt": after,
        "fired_at_ms": int(time.time() * 1000),
        "last_gain": round(gain, 6),
    })

    if NOTIFIER.available():
        NOTIFIER.send_card(
            build_notice_card(
                title="止盈落袋",
                template="green",
                fields=[
                    ("权益", f"{equity:.2f} USDT"),
                    ("基准", f"{baseline:.2f} USDT"),
                    ("涨幅", f"{gain:.1%}"),
                    ("已平", f"{len(flattened)} 个"),
                ],
                sections=[("已平标的", [", ".join(flattened) if flattened else "无"])]
                + ([("失败", errors)] if errors else []),
                ts_text=time.strftime("%m-%d %H:%M:%S"),
            ),
            _live_event_chat(),
        )
    return {
        "acted": True,
        "gain": round(gain, 6),
        "equity": equity,
        "baseline": baseline,
        "new_baseline": after,
        "flattened": flattened,
        "errors": errors,
    }


def _note_exits(held: dict[str, str]) -> None:
    """记录「上一拍还在、这一拍没了」的标的，用于平仓后的重开冷却。

    持仓每拍从交易所重建，平掉就能立刻再开；但止损离场后在同一个小时内马上重开，
    等于把一次 1R 亏损变成一天里连续几次 1R。冷却拦的是这个，不是拦机会本身。
    """
    now_ms = int(time.time() * 1000)
    for symbol in list(_LIVE_HELD_SNAP):
        if symbol not in held:
            _LIVE_EXIT_TS[symbol] = now_ms
            _LIVE_HELD_SNAP.pop(symbol, None)
    _LIVE_HELD_SNAP.update(held)


def _reopen_blocked(symbol: str, cooldown_s: float) -> int:
    """平仓冷却剩余秒数；0 表示可以开。"""
    if cooldown_s <= 0:
        return 0
    exit_ms = _LIVE_EXIT_TS.get(symbol)
    if not exit_ms:
        return 0
    left = cooldown_s - (time.time() * 1000 - exit_ms) / 1000
    return int(max(0.0, left))


SENTINEL_FILE = PENDING_FILE.parent / "sentinel.json"


def _sentinel_load() -> dict[str, Any]:
    try:
        data = json.loads(SENTINEL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _sentinel_save(state: dict[str, Any]) -> None:
    try:
        SENTINEL_FILE.parent.mkdir(parents=True, exist_ok=True)
        SENTINEL_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _sentinel_wake(signal: dict[str, Any], client: Any, cfg: dict[str, Any]) -> tuple[bool, str]:
    """价格哨兵：判断这一拍值不值得做完整决策。

    唤醒条件（任一满足）：
    - 截面时间 as_of_ms 变了（换了一根 1h K 线）；
    - 任一可交易标的的实时价相对上次决策位移动超过 trigger_atr×ATR。
    都不满足就返回 False，调用方直接跳过：不选目标、不算仓位、不挂单、不撤单。
    """
    state = _sentinel_load()
    as_of = int(signal.get("as_of_ms") or 0)
    if as_of and as_of != int(state.get("as_of_ms") or 0):
        return True, "新 K 线"
    marks = state.get("marks") or {}
    thr = float(cfg.get("trigger_atr", 0.5))
    rows = [r for r in (signal.get("rows") or []) if r.get("tradable")]
    if not rows:
        return True, "无候选标的"
    for row in rows:
        symbol = str(row.get("symbol") or "")
        atr_pct = float(row.get("atr_pct") or 0.0)
        if not symbol or atr_pct <= 0:
            continue
        try:
            px = float(client.mark_price(symbol))
        except Exception:
            continue
        prev = float(marks.get(symbol) or 0.0)
        if prev <= 0:
            return True, f"首次记录 {symbol}"
        move = abs(px - prev) / prev if prev else 0.0
        if move >= thr * atr_pct:
            return True, f"{symbol} 移动 {move:.2%} ≥ {thr:.1f}×ATR"
    return False, f"同一根 K 线且价格未动 {thr:.1f}×ATR"


def _sentinel_mark(signal: dict[str, Any], client: Any) -> dict[str, Any]:
    """决策后刷新基准：记下截面时间与各可交易标的的实时价。"""
    marks: dict[str, float] = {}
    for row in (signal.get("rows") or []):
        symbol = str(row.get("symbol") or "")
        if not symbol or not row.get("tradable"):
            continue
        try:
            marks[symbol] = float(client.mark_price(symbol))
        except Exception:
            continue
    return {
        "ts_ms": int(time.time() * 1000),
        "as_of_ms": int(signal.get("as_of_ms") or 0),
        "marks": marks,
    }


TRAIL_FILE = PENDING_FILE.parent / "trail.json"


def _trail_load() -> dict[str, Any]:
    try:
        data = json.loads(TRAIL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _trail_save(state: dict[str, Any]) -> None:
    try:
        TRAIL_FILE.parent.mkdir(parents=True, exist_ok=True)
        TRAIL_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _trail_tick(
    broker: Any,
    positions: list[dict[str, Any]],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """单笔移动止盈：浮盈冲高后回撤就落袋。

    与 live_take_profit 的区别必须分清：
    - live_take_profit 看「账户权益 / 基准」，是整体口径；
    - 本函数看「该仓位的未实现盈亏 / 保证金」，是单笔口径。
    单笔赚 40% 可能只让总权益涨 3%，所以整体止盈永远等不到；这里补的就是这一层。

    浮盈 pct 用保证金收益率：unrealized / (qty × entry / leverage)。
    峰值只增不减，回撤超过 drawdown_pct 个百分点就 reduce_only 平仓。
    """
    if not cfg.get("enabled", True):
        return {}
    act = float(cfg.get("activate_pct", 0.20))
    dd = float(cfg.get("drawdown_pct", 0.10))
    state = _trail_load()
    fired: list[dict[str, Any]] = []
    errors: list[str] = []
    for pos in positions:
        symbol = str(pos.get("symbol") or "")
        if not symbol:
            continue
        entry = float(pos.get("entry_price") or 0)
        qty = abs(float(pos.get("qty") or 0))
        # 杠杆缺失时按 10 兜底：用 1 会把保证金高估 10 倍、浮盈比例被压成 1/10，永不触发
        lev = float(pos.get("leverage") or 0) or 10.0
        margin = qty * entry / lev
        if margin <= 0:
            continue
        pct = float(pos.get("unrealized_usdt") or 0) / margin
        rec = state.get(symbol) or {}
        peak = max(float(rec.get("peak") or 0.0), pct)
        state[symbol] = {"peak": round(peak, 4), "ts_ms": int(time.time() * 1000)}
        if peak < act or pct > peak - dd:
            continue
        close_side = "SELL" if pos.get("side") == "LONG" else "BUY"
        try:
            broker.place_market_order(
                symbol, close_side, qty, f"{symbol}:{close_side}",
                reduce_only=True, origin="trail",
            )
            fired.append({"symbol": symbol, "peak": round(peak, 4), "now": round(pct, 4)})
            state.pop(symbol, None)
        except Exception as exc:
            errors.append(f"{symbol} 移动止盈失败：{_short(exchange_error(exc))}")
    _trail_save(state)
    out: dict[str, Any] = {}
    if fired:
        out["fired"] = fired
    if errors:
        out["errors"] = errors
    return out


FLIP_FILE = PENDING_FILE.parent / "flip.json"


def _flip_load() -> dict[str, Any]:
    try:
        data = json.loads(FLIP_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _flip_save(state: dict[str, Any]) -> None:
    try:
        FLIP_FILE.parent.mkdir(parents=True, exist_ok=True)
        FLIP_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _flip_clear(symbol: str) -> None:
    state = _flip_load()
    if state.pop(symbol, None) is not None:
        _flip_save(state)


def _flip_confirm(symbol: str, opp_side: str, as_of_ms: int, need: int) -> tuple[bool, int]:
    """反向信号按「新 K 线」累计，返回 (是否够数, 已累计根数)。

    同一根 K 线内重复判定不重复计数；方向变了要从 1 重新数。
    用 as_of_ms 而不是墙钟时间，是为了和截面共用同一个「根」的概念。
    """
    need = max(1, int(need))
    state = _flip_load()
    rec = state.get(symbol) or {}
    same = str(rec.get("opp_side") or "") == opp_side
    prev_bars = int(rec.get("bars") or 0)
    if same and int(rec.get("as_of_ms") or 0) == as_of_ms:
        return prev_bars >= need, prev_bars
    bars = prev_bars + 1 if same else 1
    state[symbol] = {"opp_side": opp_side, "bars": bars, "as_of_ms": as_of_ms}
    _flip_save(state)
    return bars >= need, bars


def live_auto_tick() -> dict[str, Any]:
    """模型自动开仓一拍：按截面目标、90% 保证金预算、单笔/日额度开市价单并补挂 SL/TP。

    默认受三重约束：config.live_limits.auto_open、.env 的 LIVE_TRADING_ENABLED、
    以及单笔/同时占用保证金上限。任何一步失败只告警，不重试、不回滚已有仓位。
    """
    lim = _live_limits()
    result: dict[str, Any] = {"ts_ms": int(time.time() * 1000), "placed": [], "skipped": "", "errors": []}
    _LIVE_AUTO["ts_ms"] = result["ts_ms"]
    if _follow_enabled():
        # 跟随模式：方向与仓位只认群里机器人的播报，本地模型不再开仓。
        # 这里保留 return 而不是删除函数：关掉 follow.enabled 即可原地回退旧逻辑。
        result["skipped"] = "跟随模式：本地模型自动开仓已停用"
        return result
    if not lim["auto_open"]:
        result["skipped"] = "auto_open 关闭"
        return result
    try:
        client = new_client()
    except Exception as exc:
        result["skipped"] = f"无密钥：{type(exc).__name__}"
        return result
    broker = _live_broker(client)
    if not broker.enabled():
        result["skipped"] = "LIVE_TRADING_ENABLED 未开闸"
        return result

    acct = live_account(ttl_s=0)
    positions = acct.get("positions") or []

    # 落袋优先于开仓：这一拍既然决定全平，就不该再叠加新单
    decided = _live_take_profit(broker, client, acct, positions)
    if decided:
        result["take_profit"] = decided
        return result

    trail = _trail_tick(broker, positions, lim.get("trail_profit") or {})
    if trail.get("fired"):
        result["trail"] = trail["fired"]
        return result
    if trail.get("errors"):
        result["errors"].extend(trail["errors"])

    left = _take_profit_cooldown_left()
    if left > 0:
        result["skipped"] = f"落袋冷却中（剩 {left}s）"
        return result

    max_positions = int(lim["max_positions"])
    held = {str(p.get("symbol")): ("BUY" if p.get("side") == "LONG" else "SELL") for p in positions}
    _note_exits(held)
    if len(held) > max_positions:
        result["skipped"] = f"已持有 {len(held)}/{max_positions} 个标的"
        return result

    try:
        signal = signal_cross_section()
    except Exception as exc:
        result["errors"].append(f"截面读取失败：{type(exc).__name__}")
        return result

    # 价格哨兵：1h K 线没换、价格也没走到触发位时不做完整决策。
    # 每 5 分钟重跑「选目标→算仓位→挂限价」等于用同一根 K 线反复下单和撤单，
    # 这也正是之前「挂单一直成交不了、5 分钟一撤」的根源。
    sentinel = lim.get("price_sentinel") or {}
    if sentinel.get("enabled", True):
        wake, why = _sentinel_wake(signal, client, sentinel)
        if not wake:
            result["skipped"] = f"价格哨兵待命：{why}"
            return result
        result["sentinel"] = why

    try:
        targets = signal_targets(signal, held)
    except Exception as exc:
        result["errors"].append(f"截面读取失败：{type(exc).__name__}")
        return result
    _sentinel_save(_sentinel_mark(signal, client))
    if not targets:
        result["skipped"] = "截面没有落在目标侧的白名单标的"
        return result

    wallet = float(acct.get("wallet_usdt") or 0)  # 只用 U 本位合约钱包里的钱，不含浮盈
    if wallet <= 0:
        result["skipped"] = "钱包余额为 0"
        return result
    held_margin = {str(p.get("symbol")): _position_margin(client, p) for p in positions}
    committed = sum(held_margin.values())
    target_margin = wallet * float(lim["margin_target_pct"])
    target_each = target_margin / max(1, max_positions)
    free = max(0.0, target_margin - committed)
    # 日额度按「当前占用」判：平仓即释放，止损/保本离场后当天仍能再开
    daily_left = max(0.0, float(lim["max_daily_margin"]) - committed)
    if free <= 0.05 or daily_left <= 0:
        result["skipped"] = (
            f"保证金预算已用尽（占用 {committed:.2f} / 目标 {target_margin:.2f}，"
            f"日上限余 {daily_left:.2f}）"
        )
        return result

    for target in targets:
        symbol = str(target.get("symbol") or "")
        side = str(target.get("side") or "")
        if not symbol or side not in ("BUY", "SELL"):
            continue
        if symbol in held and held[symbol] == side:
            _flip_clear(symbol)  # 方向回到持仓侧，之前累计的反向根数作废
        if symbol in held and held[symbol] != side:
            # 翻向确认：反向信号要连续 N 根 K 线才离场。
            # 单根就反手会在震荡里变成「平多→开空→再平空」的连续 1R 亏损。
            need = int(lim["flip_confirm_bars"])
            ok, bars = _flip_confirm(symbol, side, int(signal.get("as_of_ms") or 0), need)
            if not ok:
                result["flip_wait"] = f"{symbol} 反向 {bars}/{need} 根，继续持有"
                continue
            pos = next((p for p in positions if p.get("symbol") == symbol), None)
            if pos is None:
                continue
            close_side = "SELL" if held[symbol] == "BUY" else "BUY"
            try:
                broker.place_market_order(
                    symbol, close_side, abs(float(pos.get("qty") or 0)), f"{symbol}:{close_side}",
                    reduce_only=True, origin="flip",
                )
                result.setdefault("closed", []).append({"symbol": symbol, "side": close_side, "reason": "flip"})
                _flip_clear(symbol)
            except Exception as exc:
                result["errors"].append(f"{symbol} 翻向平仓失败：{_short(exchange_error(exc))}")
            continue
        if symbol not in held and len(held) >= max_positions:
            continue
        # 加仓：补到「目标保证金 / 满仓数」为止，而不是新开一仓
        deficit = target_each - held_margin.get(symbol, 0.0)
        if deficit <= 0.05:
            continue
        if symbol not in held:
            left = _reopen_blocked(symbol, float(lim["reopen_cooldown_s"]))
            if left > 0:
                result["skipped"] = f"{symbol} 平仓冷却中（剩 {left}s）"
                continue
        try:
            mark = client.mark_price(symbol)
            cap = float(lim["max_leverage"])
            ex_lev = broker.leverage(symbol)
            lev = min(ex_lev, cap)
            # 交易所杠杆高于本地硬顶时必须先压下来：名义按 lev 算，交易所却按 ex_lev
            # 收保证金，强平价会跑到止损之前（ETHUSDT 150x 被强平实测过）。
            if ex_lev > cap and symbol not in held:
                try:
                    lev = set_leverage(client, symbol, int(cap))
                except Exception as exc:
                    result["errors"].append(f"{symbol} 设置杠杆失败：{_short(exchange_error(exc))}")
                    continue
                if lev <= 0 or lev > cap:
                    result["errors"].append(
                        f"{symbol} 交易所杠杆 {lev:g}x 仍高于上限 {cap:g}x，跳过不建仓"
                    )
                    continue
            budget = min(float(lim["max_order_margin"]), deficit, free, daily_left)
            if budget <= 0.05:
                # 这里必须写原因：静默 continue 会让日志出现「什么都没做、也没原因」的空白拍，
                # 排查时只能靠猜。钱包余额是最常见的根因，一并打出来。
                result["skipped"] = (
                    f"{symbol} 预算 {budget:.2f} USDT ≤ 0.05，开不出最小一手；"
                    f"钱包 {wallet:.2f} / 目标保证金 {target_margin:.2f} / 已占用 {committed:.2f}"
                )
                continue
            ctx = {"price": mark, "atr_pct": target.get("atr_pct"), "rank": target.get("rank")}
            try:
                gate = news_gate.assess(symbol, side, ctx, _gate_cfg())
            except Exception:
                gate = {"action": "", "score": None, "reason": "闸门调用失败", "opposed": False, "items": 0}
            if str(gate.get("action") or "") == "block":
                result["skipped"] = f"{symbol} 被新闻闸门拦截"
                continue
            if str(gate.get("action") or "") == "half":
                budget *= 0.5
            qty = floor_qty(client, symbol, budget * lev / mark if mark else 0)
            need = symbol_min_notional(client, symbol)
            if qty * mark < need:
                min_qty = ceil_qty(client, symbol, need / mark) if mark else 0
                need_margin = min_qty * mark / max(lev, 1.0)
                result["skipped"] = (
                    f"{symbol} 最小一手 {min_qty:g} = {min_qty * mark:.2f} USDT 名义，"
                    f"占 {need_margin:.2f} 保证金，超出本次预算 {budget:.2f}"
                )
                continue
            # 兜底：取整后名义仍可能超单笔上限（步长粗的标的），这里再卡一次
            if qty * mark / max(lev, 1.0) > float(lim["max_order_margin"]) + 1e-9:
                result["skipped"] = f"{symbol} 一个最小步长就超过单笔保证金上限 {lim['max_order_margin']} USDT"
                continue
            # 逆势限价进场：方向不变，价格不回来就不成交（GTX 只做挂单方，不打穿追价）
            el = lim["entry_limit"]
            # V 字才挂单：24 根涨跌幅越极端，回撤概率越高，挂单才等得到；
            # 温和趋势下价格不回头，挂单只会 5 分钟一撤、反复错过进场。
            v_shape = abs(float(target.get("mom_24") or 0.0)) >= float(el["v_shape_abs_ret_24"])
            use_limit = bool(el["enabled"]) and (not el["v_shape_only"] or v_shape)
            pending = _pending_load()
            if any(str(p.get("symbol")) == symbol for p in pending):
                continue  # 同一标的已有在途挂单，等它成交或超时
            if use_limit:
                off = float(el["offset_atr"]) * float(target.get("atr_pct") or 0.0) * mark
                px = round_price(client, symbol, mark - off if side == "BUY" else mark + off)
                if px <= 0:
                    continue
                try:
                    rec = broker.place_market_order(
                        symbol, side, qty, f"{symbol}:{side}", gate=gate, origin="auto",
                        leverage=lev, limit_price=px,
                    )
                except TradeRejected as exc:
                    result["errors"].append(f"{symbol} 限价挂单被拒：{exc}")
                    continue
                pending.append({
                    "ts_ms": int(rec.get("ts_ms") or time.time() * 1000),
                    "symbol": symbol,
                    "side": side,
                    "qty": qty,
                    "limit_price": px,
                    "mark_price": mark,
                    "order_id": (rec.get("exchange_response") or {}).get("orderId"),
                })
                _pending_save(pending)
                result["placed"].append({
                    "symbol": symbol, "side": side, "qty": qty, "pending_price": px,
                    "note": "逆势限价挂单，成交后才挂 SL/TP",
                })
                if NOTIFIER.available():
                    NOTIFIER.send_card(
                        build_notice_card(
                            title="模型挂单 · 等价格回撤",
                            template="orange",
                            fields=[
                                ("标的", symbol),
                                ("方向", side),
                                ("数量", f"{qty:g}"),
                                ("限价", f"{px:g}"),
                                ("标记价", f"{mark:g}"),
                            ],
                            note=(
                                f"偏移 {el['offset_atr']}×ATR · {int(float(el['ttl_s']) // 60)} 分钟内不成交就撤单；"
                                "成交后才补 SL/TP"
                            ),
                            ts_text=time.strftime("%m-%d %H:%M:%S"),
                        ),
                        _live_event_chat(),
                    )
                continue
            record = broker.place_market_order(
                symbol, side, qty, f"{symbol}:{side}", gate=gate, origin="auto", leverage=lev,
            )
            filled = float(record.get("avg_price") or record.get("mark_price") or mark)
            added = symbol in held
            protective = _auto_protective(client, symbol, side, filled)
            result["placed"].append({
                "symbol": symbol, "side": side, "qty": qty, "added": added,
                "margin_usdt": record.get("margin_usdt"), "protection": protective,
            })
            spent = float(record.get("margin_usdt") or budget)
            free -= spent
            daily_left -= spent
            held_margin[symbol] = held_margin.get(symbol, 0.0) + spent
            if symbol not in held:
                held[symbol] = side
            _LIVE_HELD_SNAP[symbol] = side  # 自己开的仓也要记进快照，否则平仓那拍认不出来
            if NOTIFIER.available():
                sl = (protective.get("sl") or {}).get("trigger")
                tp = (protective.get("tp") or {}).get("trigger")
                NOTIFIER.send_card(
                    build_notice_card(
                        title=("模型自动加仓 · " if added else "模型自动开仓 · ") + str(symbol),
                        template="blue",
                        fields=[
                            ("方向", side),
                            ("数量", f"{qty:g}"),
                            ("成交价", f"{filled:g}"),
                            ("保证金", f"{record.get('margin_usdt')} USDT"),
                            ("杠杆", f"{lev:g}×"),
                            ("名义", f"{record.get('notional_usdt')} USDT"),
                            ("该标的累计", f"{held_margin[symbol]:.2f} / 目标 {target_each:.2f}"),
                            ("止损", "—" if sl is None else str(sl)),
                            ("止盈", "—" if tp is None else str(tp)),
                        ],
                        note=f"新闻面 {gate.get('score')} / {gate.get('reason') or '无'}",
                        ts_text=time.strftime("%m-%d %H:%M:%S"),
                    ),
                    _live_event_chat(),
                )
        except TradeRejected as exc:
            result["errors"].append(f"{symbol} 拒单：{exc}")
        except Exception as exc:
            result["errors"].append(f"{symbol} 失败：{type(exc).__name__}: {_short(str(exc), 120)}")
    _append_log(LIVE_AUTO_LOG, result)
    return result


def _live_auto_due() -> bool:
    gap = float(_live_limits()["auto_interval_s"]) * 1000
    return int(time.time() * 1000) - int(_LIVE_AUTO["ts_ms"]) >= gap


async def live_auto_loop() -> None:
    while True:
        await asyncio.sleep(20)
        try:
            if not _live_auto_due():
                continue
            await asyncio.to_thread(live_auto_tick)
        except Exception as exc:  # 自动开仓不能把整个事件循环带崩
            _append_log(LIVE_AUTO_LOG, {"ts_ms": int(time.time() * 1000), "error": f"{type(exc).__name__}: {exc}"})


def live_pending_tick() -> dict[str, Any]:
    """在途限价单巡检：成交则补挂 SL/TP，超时则撤单（部分成交先撤余量再补保护）。"""
    rows = _pending_load()
    result: dict[str, Any] = {
        "ts_ms": int(time.time() * 1000), "checked": 0, "filled": [], "cancelled": [], "errors": [],
    }
    if not rows:
        return result
    lim = _live_limits()
    ttl_ms = float(lim["entry_limit"]["ttl_s"]) * 1000
    try:
        client = new_client()
    except Exception as exc:
        result["errors"].append(f"无密钥：{type(exc).__name__}")
        _append_log(PENDING_LOG, result)
        return result

    def _protect(row: dict[str, Any], price: float) -> dict[str, Any]:
        try:
            return _auto_protective(client, str(row.get("symbol")), str(row.get("side")), price)
        except Exception as exc:
            result["errors"].append(
                f"{row.get('symbol')} 补保护单失败：{_short(exchange_error(exc), 100)}"
            )
            return {"sl": None, "tp": None, "failed": ["保护单未挂"]}

    keep: list[dict[str, Any]] = []
    for p in rows:
        symbol = str(p.get("symbol") or "")
        oid = p.get("order_id")
        if not symbol or oid is None:
            continue
        result["checked"] += 1
        try:
            rec = client.signed_get("/fapi/v1/order", {"symbol": symbol, "orderId": int(oid)})
        except Exception as exc:
            keep.append(p)
            result["errors"].append(f"{symbol} 查单失败：{_short(exchange_error(exc), 80)}")
            continue
        status = str(rec.get("status") or "")
        executed = float(rec.get("executedQty") or 0.0)
        avg = float(rec.get("avgPrice") or 0.0) or float(p.get("limit_price") or 0.0)
        timed_out = int(time.time() * 1000) - int(p.get("ts_ms") or 0) >= ttl_ms
        if status == "FILLED":
            protective = _protect(p, avg)
            result["filled"].append(
                {"symbol": symbol, "qty": executed, "price": avg, "protection": protective}
            )
            continue
        if status in ("CANCELED", "EXPIRED", "REJECTED"):
            result["cancelled"].append({"symbol": symbol, "status": status, "executed": executed})
            if executed > 0:
                protective = _protect(p, avg)
                result["filled"].append(
                    {"symbol": symbol, "qty": executed, "price": avg, "protection": protective}
                )
            continue
        if timed_out:
            try:
                client.signed_delete("/fapi/v1/order", {"symbol": symbol, "orderId": int(oid)})
            except Exception as exc:
                keep.append(p)
                result["errors"].append(f"{symbol} 撤单失败：{_short(exchange_error(exc), 80)}")
                continue
            result["cancelled"].append({"symbol": symbol, "status": "TTL", "executed": executed})
            if executed > 0:
                protective = _protect(p, avg)
                result["filled"].append(
                    {"symbol": symbol, "qty": executed, "price": avg, "protection": protective}
                )
            continue
        keep.append(p)

    _pending_save(keep)
    if result["filled"] or result["cancelled"]:
        filled_rows: list[str] = []
        for f in result["filled"]:
            prot = f.get("protection") or {}
            sl = (prot.get("sl") or {}).get("trigger")
            tp = (prot.get("tp") or {}).get("trigger")
            filled_rows.append(f"{f['symbol']} 成交 {f['qty']:g} @ {f['price']:g} · SL {sl} / TP {tp}")
        cancel_rows = [
            f"{c['symbol']} 撤单（{c['status']}，已成交 {c['executed']:g}）"
            for c in result["cancelled"]
        ]
        if NOTIFIER.available():
            sections: list[tuple[str, list[str]]] = []
            if filled_rows:
                sections.append(("已成交", filled_rows))
            if cancel_rows:
                sections.append(("已撤单", cancel_rows))
            NOTIFIER.send_card(
                build_notice_card(
                    title="限价挂单结果",
                    template="blue",
                    sections=sections,
                    ts_text=time.strftime("%m-%d %H:%M:%S"),
                ),
                _live_event_chat(),
            )
    _append_log(PENDING_LOG, result)
    return result


async def live_pending_loop() -> None:
    while True:
        await asyncio.sleep(10)
        try:
            if not _pending_load():
                continue
            await asyncio.to_thread(live_pending_tick)
        except Exception as exc:  # 挂单巡检不能把事件循环带崩
            _append_log(PENDING_LOG, {"ts_ms": int(time.time() * 1000), "error": f"{type(exc).__name__}: {exc}"})


async def live_watch_tick() -> None:
    result = await asyncio.to_thread(live_watch)
    _LIVE_WATCH["ts_ms"] = int(result.get("ts_ms") or time.time() * 1000)


# ---------------------------------------------------------------- 跟随机器人（follow.py）
# 本地模型已停用：实盘的开/平/减/移损全部由群里机器人「田所浩二」的卡片消息驱动。
# 本层只做执行与通知，解析、去重、状态在 src/web/follow.py。
FOLLOW_TICK_LOG = LIVE_DIR / "follow_tick.jsonl"
FOLLOW_RISK_PATH = LIVE_DIR / "follow_risk.json"
FOLLOW_PAPER_RISK_PATH = LIVE_DIR / "follow_risk_paper.json"
_FOLLOW: dict[str, Any] = {"ts_ms": 0, "error": "", "last_error_ts": 0.0, "announced": False, "last": None}
# 跟随执行与 5 分钟巡检可能同时改同一个标的的条件单；串行化「撤旧 → 挂新」，
# 否则巡检会把刚撤掉的旧止损按旧价位补回来，形成两张互相冲突的 closePosition 单。
_PROTECT_LOCK = threading.Lock()


def _follow_risk(equity: float, prof: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """复刻机器人【启动】里的两道熔断：日亏 −8% / 权益回撤 −20%。

    口径用账户权益（含未实现），日内基准取当天第一次见到的权益，峰值跨日累计。
    触发后只拦开仓/加仓，平仓与减仓照常放行——熔断的目的是不再加风险，不是阻止离场。
    path 允许模拟盘用独立的状态文件，不污染实盘基准。
    """
    path = path or FOLLOW_RISK_PATH
    day = time.strftime("%Y-%m-%d")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    day_start = float(state.get("day_start") or 0) if str(state.get("day") or "") == day else 0.0
    if day_start <= 0 and equity > 0:
        day_start = equity
    peak = max(float(state.get("peak") or 0), equity)
    daily_pct = (equity - day_start) / day_start if day_start > 0 else 0.0
    dd_pct = (peak - equity) / peak if peak > 0 else 0.0
    daily_limit = float(prof.get("daily_loss_pct") or 0)
    dd_limit = float(prof.get("drawdown_pct") or 0)
    blocked = bool(
        (daily_limit > 0 and daily_pct <= -daily_limit)
        or (dd_limit > 0 and dd_pct >= dd_limit)
    )
    reason = ""
    if blocked:
        if daily_limit > 0 and daily_pct <= -daily_limit:
            reason = f"机器人日亏熔断：今日 {daily_pct * 100:.1f}% ≤ −{daily_limit * 100:.0f}%"
        else:
            reason = f"机器人回撤熔断：较高点回撤 {dd_pct * 100:.1f}% ≥ {dd_limit * 100:.0f}%"
    if equity > 0:
        try:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({
                "day": day,
                "day_start": round(day_start, 6),
                "peak": round(peak, 6),
                "equity": round(equity, 6),
                "daily_pct": round(daily_pct, 6),
                "drawdown_pct": round(dd_pct, 6),
                "updated_ms": int(time.time() * 1000),
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass
    return {
        "blocked": blocked,
        "reason": reason,
        "daily_pct": daily_pct,
        "drawdown_pct": dd_pct,
        "day_start": day_start,
        "peak": peak,
    }


class _FollowSkip(RuntimeError):
    """跟随动作被额度/持仓等前置条件跳过：不是故障，照实推一条卡片。"""


def _follow_levels(
    side: str, price: float, sl: float | None, tp: float | None
) -> tuple[float | None, float | None, list[str]]:
    """按我们的实际成交价校验机器人价位：已经穿到反方向的止损/止盈直接丢弃。

    3 秒轮询下成交价通常贴着播报价，但断网恢复、加仓、开仓播报滞后时，
    机器人给的止盈可能已经在成交价下方（多单），照挂会立刻平仓或直接被交易所拒。
    """
    notes: list[str] = []
    if price <= 0:
        return sl, tp, notes
    if side == "BUY":
        if sl and sl >= price:
            notes.append(f"机器人止损 {sl:g} 不低于成交价，忽略")
            sl = None
        if tp and tp <= price:
            notes.append(f"机器人止盈 {tp:g} 不高于成交价，忽略")
            tp = None
    else:
        if sl and sl <= price:
            notes.append(f"机器人止损 {sl:g} 不高于成交价，忽略")
            sl = None
        if tp and tp >= price:
            notes.append(f"机器人止盈 {tp:g} 不低于成交价，忽略")
            tp = None
    return sl, tp, notes


def _follow_cfg() -> dict[str, Any]:
    cfg = load_config().get("follow") or {}
    return {**follow.DEFAULT, **cfg}


def _follow_enabled() -> bool:
    try:
        return bool(_follow_cfg().get("enabled"))
    except Exception:
        return False


ALTCOIN_LOG = ROOT / "data" / "paper" / "altcoin" / "loop.jsonl"


def _altcoin_cfg() -> dict[str, Any]:
    return altcoin.config(load_config().get("altcoin") or {})


def _altcoin_notice(
    title: str,
    *,
    template: str = "blue",
    fields: list[tuple[str, str]] | None = None,
    note: str = "",
) -> None:
    """山寨异动的开/平仓卡：默认发「Quanty 模拟盘」群，可用 altcoin.notify_chat_id 覆盖。"""
    chat = str(_altcoin_cfg().get("notify_chat_id") or _paper_chat() or "").strip()
    if not NOTIFIER.available() or not chat:
        return
    try:
        NOTIFIER.send_card(
            build_notice_card(
                title=title,
                template=template,
                fields=fields or [],
                note=_short(note, 300),
                ts_text=time.strftime("%m-%d %H:%M:%S"),
            ),
            chat,
        )
    except Exception:
        pass  # 通知失败不影响执行


def _altalert_notice(sig: dict[str, Any]) -> bool:
    """均线突破提醒卡：只提醒、不下单；发不出去返回 False，调用方不记冷却。"""
    cfg = _altcoin_cfg()
    alert = cfg.get("alert") or {}
    chat = str(alert.get("chat_id") or cfg.get("notify_chat_id") or _paper_chat() or "").strip()
    if not NOTIFIER.available() or not chat:
        return False
    px = lambda v: f"{float(v):.8g}"  # noqa: E731
    sym = str(sig.get("symbol") or "").replace("USDT", "")
    fields = [
        ("标的", sym),
        ("现价", px(sig["price"])),
        ("24h 涨幅", f"{float(sig['change_pct']):+.2f}%"),
        ("24h 成交额", f"{float(sig['quote_vol_usdt']) / 1e6:.1f}M USDT"),
        ("前 24h 最高", px(sig["prior_high"])),
        (f"{sig['tf']} MA{sig['ma_fast_n']}", px(sig["ma_fast"])),
        (f"{sig['trend_tf']} MA{sig['ma_fast_n']}", px(sig["trend_ma_fast"])),
        ("量比", f"{sig['vol_ratio']:.2f}×（前 20 根均量）"),
        ("距 MA20", f"{float(sig['dist_ma']) * 100:+.2f}%"),
        ("建议止损", px(sig["stop"])),
        ("参考目标", f"{px(sig['tp1'])}（+10%）/ {px(sig['tp2'])}（+20%）"),
        ("止损宽度", f"{float(sig['risk_pct']) * 100:.2f}%"),
    ]
    note = (
        "起爆提醒：15m 首次放量突破前 24h 最高 + 1h MA20 上行｜只提醒不下单｜"
        "建议 +10% 减半、剩余跟踪 15m MA20；单笔风险 ≤1% 权益。"
    )
    try:
        NOTIFIER.send_card(
            build_notice_card(
                title=f"起爆提醒 · 手动 · {sym}",
                template="blue",
                fields=fields,
                note=_short(note, 300),
                ts_text=time.strftime("%m-%d %H:%M:%S"),
            ),
            chat,
        )
        return True
    except Exception:
        return False


ALT_ALERT_AT: dict[str, float] = {"ts": 0.0}


async def altalert_loop() -> None:
    """均线突破提醒：启动后 15 秒扫第一次，之后按 alert.scan_s（默认 5 分钟）。"""
    next_s = 15.0
    while True:
        try:
            await asyncio.sleep(max(5.0, next_s))
            cfg = _altcoin_cfg()
            conf = cfg.get("alert") or {}
            next_s = max(60.0, float(conf.get("scan_s") or 300))
            if not conf.get("enabled"):
                continue
            res = await asyncio.to_thread(
                altaalert.scan_and_alert,
                _alt_client(),
                cfg,
                int(time.time() * 1000),
                _altalert_notice,
            )
            ALT_ALERT_AT["ts"] = time.time()
            if res.get("sent") or res.get("errors"):
                _append_log(ALTCOIN_LOG, {"ts_ms": res.get("ts_ms"), "altalert": res})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _append_log(ALTCOIN_LOG, {
                "ts_ms": int(time.time() * 1000),
                "altalert_error": f"{type(exc).__name__}: {exc}",
            })


ALT_SCAN_AT: dict[str, float] = {"ts": 0.0}
# 山寨异动的 1m K 线行情源：WS 可用时零 weight、约 0.25~1 秒延迟；不可用时回落 REST。
ALT_FEED = altfeed.AltFeed()
# 1 秒一拍没必要每秒新建一个 Session：复用同一个客户端，连接池才有效
_ALT_CLIENT: dict[str, Any] = {"obj": None}


def _alt_client() -> BinanceFuturesClient:
    client = _ALT_CLIENT.get("obj")
    if client is None:
        client = new_client()
        _ALT_CLIENT["obj"] = client
    return client


async def altcoin_loop() -> None:
    """山寨异动驱动：持仓巡检与选股扫描同一拍；WS 可用时 1 秒，回落 REST 时 3 秒。"""
    last_error = {"sig": "", "ts": 0.0}
    next_s = 1.0
    while True:
        try:
            cfg = _altcoin_cfg()
            await asyncio.sleep(max(0.5, next_s))
            if not cfg.get("enabled"):
                next_s = float(cfg.get("manage_s") or 1)
                continue
            now = time.time()
            # WS 没连上时不能按 1 秒扫 50 个标的：REST 会打满 weight，自动退回 3 秒
            scan_s = float(cfg.get("scan_s") or 1) if ALT_FEED.ready() else max(3.0, float(cfg.get("scan_s") or 1))
            scan = now - float(ALT_SCAN_AT["ts"]) >= scan_s
            client = _alt_client()
            result = await asyncio.to_thread(
                altcoin.tick, client, cfg, _altcoin_notice, None, scan, ALT_FEED,
            )
            if result.get("active"):
                next_s = float(cfg.get("manage_active_s") or 1)
            else:
                next_s = float(cfg.get("manage_s") or 1)
            if scan:
                ALT_SCAN_AT["ts"] = now
                ALT_FEED.set_symbols(altcoin.universe_symbols())
            if result.get("entries") or result.get("exits"):
                _append_log(ALTCOIN_LOG, result)
            else:
                # 取价失败会每拍都报一次：同一句错误 60 秒内只落一行，避免日志被刷爆
                errors = [str(x) for x in (result.get("errors") or [])[:5]]
                if errors:
                    sig = " | ".join(errors)
                    if sig != last_error["sig"] or now - float(last_error["ts"]) >= 60:
                        last_error.update({"sig": sig, "ts": now})
                        _append_log(ALTCOIN_LOG, {"ts_ms": result["ts_ms"], "errors": errors})
            # 大屏订阅时再推快照：没人看就不额外取标记价与持仓 K 线
            if "altcoin" in HUB.subscribed():
                data = await asyncio.to_thread(altcoin.payload, client, cfg, ALT_FEED)
                await HUB.push_topic("altcoin", {"type": "altcoin", "data": data})
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 单拍失败不打断循环
            _append_log(ALTCOIN_LOG, {
                "ts_ms": int(time.time() * 1000),
                "error": f"{type(exc).__name__}: {exc}",
            })


@app.get("/api/altcoin")
def altcoin_state() -> dict[str, Any]:
    """只读快照：候选池 + 独立模拟盘账本 + 最近一拍。"""
    try:
        client = new_client()
    except Exception:
        client = None
    return altcoin.payload(client, _altcoin_cfg(), ALT_FEED)


@app.get("/api/altcoin/chart")
def altcoin_chart(symbol: str, interval: str = "1m", limit: int = 80) -> dict[str, Any]:
    """持仓 K 线：大屏可选 1m/3m/5m/15m/1h，1m 走 WS，其余走 REST。"""
    data = altcoin.chart(_alt_client(), symbol.upper(), interval, None, limit, ALT_FEED)
    if not data:
        raise HTTPException(status_code=404, detail="无 K 线数据或周期不支持")
    return data


@app.get("/api/altcoin/fills")
def altcoin_fills(limit: int = 500) -> dict[str, Any]:
    """本次重置后的全部成交（新→旧）；大屏「历史明细」按需拉取，不进每秒推送。"""
    return altcoin.history(limit=min(max(int(limit), 1), 2000))


@app.get("/api/altcoin/alerts")
def altcoin_alerts(limit: int = 50) -> dict[str, Any]:
    """最近发出的均线突破提醒（只读，供排障）。"""
    return altaalert.last_alerts(limit=min(max(int(limit), 1), 200))


@app.post("/api/altcoin/reset")
def altcoin_reset(cash: float | None = None, reason: str = "") -> dict[str, Any]:
    """重置山寨异动独立模拟盘；reason 必填，写进 RESET 流水区分策略版本。"""
    if not reason.strip():
        raise HTTPException(status_code=400, detail="重置必须填写 reason")
    state = altcoin.reset(float(cash or 100.0), reason)
    ALT_SCAN_AT["ts"] = 0.0
    return {"ok": True, "state": state}


def _follow_notice(
    title: str,
    *,
    template: str = "blue",
    fields: list[tuple[str, str]] | None = None,
    note: str = "",
    chat: str | None = None,
) -> None:
    if not NOTIFIER.available():
        return
    try:
        NOTIFIER.send_card(
            build_notice_card(
                title=title,
                template=template,
                fields=fields or [],
                note=_short(note, 300),
                ts_text=time.strftime("%m-%d %H:%M:%S"),
            ),
            chat or _live_event_chat(),
        )
    except Exception:
        pass  # 通知失败不影响执行


def _follow_error_notice(text: str) -> None:
    """取消息失败 10 分钟只提醒一次，避免网络抖动把群刷屏。"""
    now = time.time()
    if now - float(_FOLLOW.get("last_error_ts") or 0) < 600:
        return
    _FOLLOW["last_error_ts"] = now
    _follow_notice(
        "跟随暂停 · 读取群消息失败",
        template="red",
        fields=[("原因", _short(text, 120))],
        note="网络 / lark-cli 恢复后自动继续；期间不会下任何单",
    )


def _follow_cancel_kind(
    client: BinanceFuturesClient, symbol: str, kind: str
) -> list[str]:
    """撤掉该标的当前在挂的 SL 或 TP 条件单；查询失败抛异常由调用方决定是否继续。"""
    orders = open_algo_orders(client, symbol)
    if orders is None:
        raise RuntimeError("条件单查询失败")
    cancelled: list[str] = []
    for order in orders:
        if str(order.get("symbol") or "") != symbol:
            continue
        kind_type = str(order.get("type") or "")
        is_sl = "STOP" in kind_type and "TAKE" not in kind_type
        is_tp = "TAKE_PROFIT" in kind_type
        if (kind == "SL" and is_sl) or (kind == "TP" and is_tp):
            cancel_algo_order(client, order["algo_id"])
            cancelled.append(str(order["algo_id"]))
    return cancelled


def _follow_replace_protection(
    client: BinanceFuturesClient,
    symbol: str,
    kind: str,
    side: str,
    trigger: float,
    entry: float,
) -> dict[str, Any]:
    """先撤旧同类条件单再挂新的；撤单失败也继续挂，宁可重复也不裸奔。"""
    out: dict[str, Any] = {"trigger": trigger, "cancelled": [], "notes": ""}
    with _PROTECT_LOCK:
        try:
            out["cancelled"] = _follow_cancel_kind(client, symbol, kind)
        except Exception as exc:
            out["notes"] = f"旧{kind}撤销失败：{_short(exchange_error(exc), 80)}"
        rec = place_algo_order(
            client, symbol, kind, side, float(trigger), log_dir=LIVE_DIR, entry_price=entry
        )
    out.update({"algo_id": rec.get("algo_id"), "trigger": rec.get("trigger")})
    follow.set_levels(
        symbol,
        side=side,
        entry=entry,
        sl=trigger if kind == "SL" else None,
        tp=trigger if kind == "TP" else None,
    )
    return out


def _follow_close(
    client: BinanceFuturesClient,
    broker: LiveBroker,
    rec: dict[str, Any],
    *,
    positions: dict[str, dict[str, Any]],
    reason: str,
) -> dict[str, Any]:
    """市价全平并撤掉该标的全部保护单。"""
    symbol = str(rec.get("symbol") or "")
    pos = positions.get(symbol)
    if pos is None:
        # 仓位可能已被交易所条件单扫掉，但另一张 closePosition 条件单还会留着；
        # 不清掉的话，下次开仓会被这张旧单按旧价位立刻平掉。
        for kind in ("SL", "TP"):
            try:
                _follow_cancel_kind(client, symbol, kind)
            except Exception:
                pass
        follow.clear_levels(symbol)
        return {"skipped": "无持仓（可能已被止损/止盈扫掉）"}
    qty = abs(float(pos.get("qty") or 0))
    if qty <= 0:
        return {"skipped": "持仓数量为 0"}
    close_side = "SELL" if pos.get("side") == "LONG" else "BUY"
    order = broker.place_market_order(
        symbol, close_side, qty, f"{symbol}:{close_side}", reduce_only=True, origin="follow",
    )
    cancelled: list[str] = []
    with _PROTECT_LOCK:
        for kind in ("SL", "TP"):
            try:
                cancelled.extend(_follow_cancel_kind(client, symbol, kind))
            except Exception:
                pass
    follow.clear_levels(symbol)
    fill = order.get("fill") or {}
    return {
        "qty": qty,
        "price": fill.get("price"),
        "cancelled": cancelled,
        "note": reason,
    }


def _follow_open(
    client: BinanceFuturesClient,
    broker: LiveBroker,
    rec: dict[str, Any],
    cfg: dict[str, Any],
    *,
    positions: dict[str, dict[str, Any]],
    wallet: float,
    committed: float,
    daily_cap: float,
    available: float,
    equity: float,
    risk_pct: float,
) -> dict[str, Any]:
    """按机器人「单笔风控 3.5%」定手：手数 = 权益×3.5% ÷ 到止损的距离。

    保证金上限只作天花板，不再决定手数；算出来不足最小手时取最小手（交易所硬约束），
    这是小账户唯一能贴近机器人风险口径的做法。
    """
    symbol = str(rec.get("symbol") or "")
    side = str(rec.get("side") or "")
    if side not in ("BUY", "SELL"):
        raise _FollowSkip(f"方向无法识别：{rec.get('title')}")
    lim = _live_limits()
    held = positions.get(symbol)
    if held is not None:
        held_side = "BUY" if held.get("side") == "LONG" else "SELL"
        if held_side != side:
            _follow_close(client, broker, rec, positions=positions, reason="机器人反向开仓")
            positions.pop(symbol, None)
            committed = max(0.0, committed - _position_margin(client, held))
        elif str(rec.get("action")) == "open":
            raise _FollowSkip("已持有同向仓位，忽略重复开仓播报")

    if held is None:
        # 新开仓前清掉上一笔仓位残留的条件单：TP 触发后另一张 closePosition
        # 条件单不会自动撤销，留着会在新仓位上按旧价位提前离场。
        with _PROTECT_LOCK:
            for kind in ("SL", "TP"):
                try:
                    _follow_cancel_kind(client, symbol, kind)
                except Exception:
                    pass
        follow.clear_levels(symbol)

    lev_cap = float(lim["max_leverage"])
    leverage = max(1.0, min(float(rec.get("leverage") or cfg.get("leverage") or 10), lev_cap))
    mark = float(client.mark_price(symbol) or 0)
    if mark <= 0:
        raise _FollowSkip("取不到标记价")
    budget = min(
        float(lim["max_order_margin"]),
        wallet * float(lim["margin_target_pct"]),
        max(0.0, daily_cap - committed),
        available * 0.95,
    )
    if budget < 0.5:
        raise _FollowSkip(
            f"保证金预算不足（钱包 {wallet:.2f} / 可用 {available:.2f} / 已占用 {committed:.2f} / 日上限 {daily_cap:.2f}）"
        )
    valid_sl, _, _ = _follow_levels(side, mark, rec.get("sl"), None)
    stop_dist = abs(mark - float(valid_sl)) if valid_sl else 0.0
    if stop_dist <= 0:
        raise _FollowSkip("机器人未给有效止损，无法按风险定手（拒绝按保证金放大仓位）")
    need = symbol_min_notional(client, symbol)
    # 风险定手：floor 保证不超过 3.5%；不足最小手再抬到最小合法手
    risk_qty = floor_qty(client, symbol, max(equity, 0.0) * risk_pct / stop_dist)
    min_qty = ceil_qty(client, symbol, need / mark)
    max_by_margin = floor_qty(client, symbol, budget * leverage / mark)
    qty = max(risk_qty, min_qty)
    if max_by_margin > 0:
        qty = min(qty, max_by_margin)
    if qty < min_qty:
        raise _FollowSkip(
            f"保证金 {budget:.2f} 不足以开最小一手（最小手 {min_qty:g} 需 "
            f"{min_qty * mark / leverage:.2f}）"
        )
    if qty * mark / leverage > wallet + 1e-9:
        raise _FollowSkip(f"本单保证金 {qty * mark / leverage:.2f} 超过钱包余额 {wallet:.2f}")
    if qty <= 0:
        raise _FollowSkip("按步长取整后手数为 0")

    if held is None:
        try:
            ex_lev = float(broker.leverage(symbol))
        except Exception:
            ex_lev = 0.0
        if ex_lev > leverage + 1e-9:
            # 交易所杠杆高于机器人杠杆时先压下来：否则强平距离比机器人止损更近
            set_leverage(client, symbol, int(leverage))

    order = broker.place_market_order(
        symbol, side, qty, f"{symbol}:{side}", origin="follow", leverage=leverage,
        open_margin=committed,
    )
    fill = order.get("fill") or {}
    price = float(fill.get("price") or order.get("mark_price") or mark)
    out: dict[str, Any] = {
        "qty": qty,
        "price": price,
        "margin_usdt": order.get("margin_usdt"),
        "leverage": leverage,
        "sl": None,
        "tp": None,
        "notes": [],
    }
    sl_price, tp_price, level_notes = _follow_levels(side, price, rec.get("sl"), rec.get("tp"))
    out["notes"].extend(level_notes)
    if sl_price:
        try:
            prot = _follow_replace_protection(
                client, symbol, "SL", side, float(sl_price), price
            )
            out["sl"] = prot.get("trigger")
            if prot.get("notes"):
                out["notes"].append(prot["notes"])
        except Exception as exc:
            out["notes"].append(f"止损挂单失败：{_short(exchange_error(exc), 100)}")
    if tp_price:
        try:
            prot = _follow_replace_protection(
                client, symbol, "TP", side, float(tp_price), price
            )
            out["tp"] = prot.get("trigger")
            if prot.get("notes"):
                out["notes"].append(prot["notes"])
        except Exception as exc:
            out["notes"].append(f"止盈挂单失败：{_short(exchange_error(exc), 100)}")
    if not sl_price:
        out["notes"].append("机器人未给有效止损，本仓位暂时裸奔")
    return out


def _follow_reduce(
    client: BinanceFuturesClient,
    broker: LiveBroker,
    rec: dict[str, Any],
    cfg: dict[str, Any],
    *,
    positions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """机器人减仓：按播报比例市价平掉一部分；剩余不足最小名义时直接清掉。"""
    symbol = str(rec.get("symbol") or "")
    pos = positions.get(symbol)
    if pos is None:
        return {"skipped": "无持仓"}
    held_qty = abs(float(pos.get("qty") or 0))
    if held_qty <= 0:
        return {"skipped": "持仓数量为 0"}
    fraction = float(rec.get("fraction") or cfg.get("reduce_fraction") or 0.5)
    fraction = min(max(fraction, 0.01), 1.0)
    qty = floor_qty(client, symbol, held_qty * fraction)
    mark = float(pos.get("mark_price") or 0)
    need = symbol_min_notional(client, symbol)
    if qty <= 0 or (mark > 0 and (held_qty - qty) * mark < need):
        qty = held_qty  # 剩余仓位不够最小名义，直接全平，避免留下无法管理的碎仓
    close_side = "SELL" if pos.get("side") == "LONG" else "BUY"
    order = broker.place_market_order(
        symbol, close_side, qty, f"{symbol}:{close_side}", reduce_only=True, origin="follow",
    )
    out: dict[str, Any] = {
        "qty": qty,
        "fraction": fraction,
        "price": (order.get("fill") or {}).get("price"),
    }
    if qty >= held_qty - 1e-12:
        for kind in ("SL", "TP"):
            try:
                _follow_cancel_kind(client, symbol, kind)
            except Exception:
                pass
        follow.clear_levels(symbol)
        out["note"] = "剩余不足最小名义，已全平"
    return out


def _follow_stop(
    client: BinanceFuturesClient,
    rec: dict[str, Any],
    *,
    positions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """机器人移动止损/止盈：只改播报里出现的价位，没提的那个保持原样。"""
    symbol = str(rec.get("symbol") or "")
    pos = positions.get(symbol)
    if pos is None:
        return {"skipped": "无持仓，忽略移动止损播报"}
    side = "BUY" if pos.get("side") == "LONG" else "SELL"
    entry = float(pos.get("entry_price") or 0)
    mark = float(client.mark_price(symbol) or 0)
    sl_price, tp_price, notes = _follow_levels(side, mark, rec.get("sl"), rec.get("tp"))
    out: dict[str, Any] = {"sl": None, "tp": None, "notes": notes}
    if sl_price:
        try:
            prot = _follow_replace_protection(client, symbol, "SL", side, float(sl_price), entry)
            out["sl"] = prot.get("trigger")
        except Exception as exc:
            out["notes"].append(f"止损改挂失败：{_short(exchange_error(exc), 100)}")
    if tp_price:
        try:
            prot = _follow_replace_protection(client, symbol, "TP", side, float(tp_price), entry)
            out["tp"] = prot.get("trigger")
        except Exception as exc:
            out["notes"].append(f"止盈改挂失败：{_short(exchange_error(exc), 100)}")
    if not sl_price and not tp_price:
        return {"skipped": "播报里没有可挂的新价位", "notes": notes}
    return out


def _follow_paper(
    client: BinanceFuturesClient,
    rec: dict[str, Any],
    cfg: dict[str, Any],
    risk: dict[str, Any],
    prof: dict[str, Any],
) -> dict[str, Any]:
    """把同一张播报打到本地模拟账本（100 USDT 演练，不碰真钱）。"""
    symbol = str(rec.get("symbol") or "")
    action = str(rec.get("action") or "")
    cap = float(cfg.get("paper_margin") or 30)
    snap = PAPER.snapshot(client)
    positions = {str(p.get("symbol")): p for p in (snap.get("positions") or [])}
    pos = positions.get(symbol)

    if action in ("open", "add"):
        if risk.get("blocked"):
            return {"skipped": str(risk.get("reason") or "机器人熔断已触发")}
        side = str(rec.get("side") or "")
        if side not in ("BUY", "SELL"):
            raise _FollowSkip(f"方向无法识别：{rec.get('title')}")
        if pos is not None:
            held_side = "BUY" if float(pos.get("qty") or 0) > 0 else "SELL"
            if held_side != side:
                close_side = "SELL" if held_side == "BUY" else "BUY"
                PAPER.place_order(
                    client, symbol, close_side, abs(float(pos["qty"])), reason="FOLLOW_FLIP"
                )
            elif action == "open":
                raise _FollowSkip("已持有同向仓位，忽略重复开仓播报")
        leverage = max(
            1.0,
            min(float(rec.get("leverage") or cfg.get("leverage") or 10), float(_live_limits()["max_leverage"])),
        )
        mark = float(client.mark_price(symbol) or 0)
        if mark <= 0:
            raise _FollowSkip("取不到标记价")
        cash = float(snap.get("cash_usdt") or 0)
        used = float(snap.get("margin_used_usdt") or 0)
        available = cash - used
        budget = min(cap, cash * float(_live_limits()["margin_target_pct"]), max(0.0, available))
        if budget < 0.5:
            raise _FollowSkip(f"模拟盘保证金不足（现金 {cash:.2f} / 已占用 {used:.2f}）")
        valid_sl, _, _ = _follow_levels(side, mark, rec.get("sl"), None)
        stop_dist = abs(mark - float(valid_sl)) if valid_sl else 0.0
        if stop_dist <= 0:
            raise _FollowSkip("机器人未给有效止损，无法按风险定手")
        need = symbol_min_notional(client, symbol)
        equity = float(snap.get("equity_usdt") or cash)
        risk_pct = float(prof.get("risk_pct") or cfg.get("profile", {}).get("risk_pct") or 0.035)
        risk_qty = floor_qty(client, symbol, max(equity, 0.0) * risk_pct / stop_dist)
        min_qty = ceil_qty(client, symbol, need / mark)
        max_by_margin = floor_qty(client, symbol, budget * leverage / mark)
        qty = max(risk_qty, min_qty)
        if max_by_margin > 0:
            qty = min(qty, max_by_margin)
        if qty < min_qty:
            raise _FollowSkip(
                f"模拟盘保证金 {budget:.2f} 不足以开最小一手（最小手 {min_qty:g} 需 "
                f"{min_qty * mark / leverage:.2f}）"
            )
        if qty <= 0:
            raise _FollowSkip("按步长取整后手数为 0")
        sl_price, tp_price, level_notes = _follow_levels(side, mark, rec.get("sl"), rec.get("tp"))
        receipt = PAPER.place_order(
            client, symbol, side, qty, leverage=leverage,
            tp_price=tp_price, sl_price=sl_price,
            reason="FOLLOW", base_qty=qty, base_sl=sl_price,
        )
        return {
            "qty": qty,
            "price": receipt.get("price"),
            "margin_usdt": round(float(receipt.get("notional_usdt") or 0) / leverage, 4),
            "leverage": leverage,
            "sl": sl_price,
            "tp": tp_price,
            "notes": level_notes,
            "cash_after_usdt": receipt.get("cash_after_usdt"),
        }

    if action == "close":
        if pos is None:
            return {"skipped": "无持仓（可能已被止损/止盈扫掉）"}
        held = float(pos.get("qty") or 0)
        close_side = "SELL" if held > 0 else "BUY"
        receipt = PAPER.place_order(client, symbol, close_side, abs(held), reason="FOLLOW_CLOSE")
        return {
            "qty": abs(held),
            "price": receipt.get("price"),
            "realized_pnl_usdt": receipt.get("realized_pnl_usdt"),
            "cash_after_usdt": receipt.get("cash_after_usdt"),
        }

    if action == "reduce":
        if pos is None:
            return {"skipped": "无持仓"}
        held = abs(float(pos.get("qty") or 0))
        if held <= 0:
            return {"skipped": "持仓数量为 0"}
        fraction = min(max(float(rec.get("fraction") or cfg.get("reduce_fraction") or 0.5), 0.01), 1.0)
        qty = floor_qty(client, symbol, held * fraction)
        mark = float(pos.get("mark_price") or client.mark_price(symbol) or 0)
        need = symbol_min_notional(client, symbol)
        if qty <= 0 or (mark > 0 and (held - qty) * mark < need):
            qty = held
        close_side = "SELL" if float(pos.get("qty") or 0) > 0 else "BUY"
        receipt = PAPER.place_order(client, symbol, close_side, qty, reason="FOLLOW_REDUCE")
        out: dict[str, Any] = {
            "qty": qty, "fraction": fraction, "price": receipt.get("price"),
        }
        if qty >= held - 1e-12:
            out["note"] = "剩余不足最小名义，已全平"
        return out

    if action == "stop":
        if pos is None:
            return {"skipped": "无持仓，忽略移动止损播报"}
        side = "BUY" if float(pos.get("qty") or 0) > 0 else "SELL"
        mark = float(client.mark_price(symbol) or 0)
        sl_price, tp_price, notes = _follow_levels(side, mark, rec.get("sl"), rec.get("tp"))
        if not sl_price and not tp_price:
            return {"skipped": "播报里没有可挂的新价位", "notes": notes}
        PAPER.set_protective(symbol, tp_price=tp_price, sl_price=sl_price)
        return {"sl": sl_price, "tp": tp_price, "notes": notes}

    raise _FollowSkip(f"未知动作 {action}")


def _follow_action_notice(rec: dict[str, Any], out: dict[str, Any], *, paper: bool = False) -> None:
    action = str(rec.get("action") or "")
    titles = {
        "open": "跟随建仓", "add": "跟随加仓", "reduce": "跟随减仓",
        "close": "跟随清仓", "stop": "跟随移动止损",
    }
    templates = {"open": "blue", "add": "blue", "reduce": "orange", "close": "green", "stop": "turquoise"}
    fields: list[tuple[str, str]] = [
        ("标的", str(rec.get("symbol") or "")),
        ("方向", "做多" if rec.get("side") == "BUY" else "做空"),
    ]
    if out.get("qty") is not None:
        fields.append(("数量", f"{float(out['qty']):g}"))
    if out.get("price"):
        fields.append(("成交价", f"{float(out['price']):.10g}"))
    if out.get("margin_usdt") is not None:
        fields.append(("保证金", f"{out['margin_usdt']} USDT"))
    if out.get("leverage"):
        fields.append(("杠杆", f"{float(out['leverage']):g}×"))
    if out.get("sl"):
        fields.append(("止损", f"{float(out['sl']):.10g}"))
    if out.get("tp"):
        fields.append(("止盈", f"{float(out['tp']):.10g}"))
    if out.get("fraction"):
        fields.append(("减仓比例", f"{float(out['fraction']) * 100:.0f}%"))
    if out.get("realized_pnl_usdt") is not None:
        fields.append(("已实现", f"{float(out['realized_pnl_usdt']):+.4f} USDT"))
    note = f"机器人播报：{rec.get('title') or ''}"
    notes = out.get("notes") or []
    if notes:
        note += "｜" + "；".join(str(x) for x in notes)
    if out.get("skipped"):
        note = f"跳过：{out['skipped']}｜" + note
    _follow_notice(
        f"{'模拟盘 · ' if paper else ''}{titles.get(action, '跟随动作')} · {rec.get('symbol') or ''}",
        template=templates.get(action, "blue"),
        fields=fields,
        note=note,
        chat=_paper_chat() if paper else None,
    )


def follow_tick() -> dict[str, Any]:
    """跟随一拍：取新播报 → 执行 → 落盘 → 推送。"""
    cfg = _follow_cfg()
    result: dict[str, Any] = {
        "ts_ms": int(time.time() * 1000), "actions": [], "errors": [], "skipped": "",
    }
    _FOLLOW["ts_ms"] = result["ts_ms"]
    if not cfg.get("enabled"):
        result["skipped"] = "follow 未启用"
        _FOLLOW["last"] = result
        return result

    try:
        items = follow.claim(cfg)
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        result["errors"].append(f"取群消息失败：{msg}")
        _FOLLOW["error"] = msg
        _FOLLOW["last"] = result
        _follow_error_notice(msg)
        return result
    if not items:
        result["skipped"] = "没有新的机器人动作"
        _FOLLOW["last"] = result
        return result

    try:
        client = new_client()
    except Exception as exc:
        msg = f"无密钥：{type(exc).__name__}"
        result["errors"].append(msg)
        for rec in items:
            follow.record(rec, "SKIP", msg)
        _FOLLOW["last"] = result
        _follow_error_notice(msg)
        return result

    prof = follow.profile(cfg.get("profile") or {})
    paper_on = bool(cfg.get("paper"))
    live_on = bool(cfg.get("live", True))

    # 模拟盘跟随：与实盘共用同一张播报，写本地 100 USDT 账本，通知走「Quanty 模拟盘」群。
    if paper_on:
        snap = PAPER.snapshot(client)
        paper_risk = _follow_risk(
            float(snap.get("equity_usdt") or 0), prof, FOLLOW_PAPER_RISK_PATH
        )
        for rec in items:
            try:
                out = _follow_paper(client, rec, cfg, paper_risk, prof)
            except _FollowSkip as exc:
                out = {"skipped": str(exc)}
            except TradeRejected as exc:
                out = {"error": str(exc)}
            except Exception as exc:
                out = {"error": f"{type(exc).__name__}: {_short(str(exc), 160)}"}
            status = "ERROR" if out.get("error") else ("SKIP" if out.get("skipped") else "OK")
            follow.record(
                rec, status, json.dumps(out, ensure_ascii=False, default=str),
                extra={**out, "mode": "PAPER"},
            )
            _follow_action_notice(rec, out, paper=True)
            result["actions"].append({
                "mode": "PAPER", "action": rec.get("action"), "symbol": rec.get("symbol"), **out,
            })

    if not live_on:
        result["skipped"] = "实盘跟随已暂停（follow.live=false）"
        _append_log(FOLLOW_TICK_LOG, result)
        _FOLLOW["last"] = result
        return result

    broker = _live_broker(client)
    if not broker.enabled():
        for rec in items:
            follow.record(rec, "SKIP", "LIVE_TRADING_ENABLED 未开闸")
        _follow_notice(
            "跟随暂停 · 实盘通道未开闸",
            template="orange",
            fields=[("待执行动作", str(len(items)))],
            note="在 .env 设置 LIVE_TRADING_ENABLED=1 并重启看板后自动恢复",
        )
        _FOLLOW["last"] = result
        return result

    acct = live_account(ttl_s=0)
    if acct.get("error"):
        msg = str(acct["error"])
        result["errors"].append(msg)
        for rec in items:
            follow.record(rec, "SKIP", f"账户读取失败：{msg}")
        _FOLLOW["last"] = result
        _follow_error_notice(f"账户读取失败：{msg}")
        return result

    positions = {
        str(p.get("symbol")): p
        for p in (acct.get("positions") or [])
        if str(p.get("symbol")) and abs(float(p.get("qty") or 0)) > 0
    }
    wallet = float(acct.get("wallet_usdt") or 0)
    available = float(acct.get("available_usdt") or 0)
    # 跟随额度只统计机器人标的的占用：山寨异动留下的 NVDAUSDT 不占跟随预算。
    # 但它仍然占用交易所的可用保证金，所以下面的预算还要受 available 约束。
    follow_syms = {str(s).upper() for s in (prof.get("symbols") or [])}
    committed = sum(
        _position_margin(client, p)
        for sym, p in positions.items()
        if not follow_syms or sym in follow_syms
    )
    daily_cap = float(_live_limits()["max_daily_margin"])
    # 机器人自己的两道熔断（单笔 3.5% / 日亏 −8% / 回撤 −20%）照搬到本地额度之前：
    # 参数来自群里【启动】播报，读不到时用 config follow.profile 兜底。
    risk = _follow_risk(float(acct.get("equity_usdt") or wallet), prof)

    for rec in items:
        action = str(rec.get("action") or "")
        try:
            if action in ("open", "add") and risk.get("blocked"):
                out = {"skipped": str(risk.get("reason") or "机器人熔断已触发")}
                follow.record(rec, "SKIP", str(out["skipped"]), extra=out)
                _follow_action_notice(rec, out)
                result["actions"].append(
                    {"action": action, "symbol": rec.get("symbol"), "skipped": out["skipped"]}
                )
                continue
            if action in ("open", "add"):
                out = _follow_open(
                    client, broker, rec, cfg,
                    positions=positions, wallet=wallet, committed=committed, daily_cap=daily_cap,
                    available=available,
                    equity=float(acct.get("equity_usdt") or wallet),
                    risk_pct=float(prof.get("risk_pct") or 0.035),
                )
            elif action == "close":
                out = _follow_close(client, broker, rec, positions=positions, reason="机器人平仓")
            elif action == "reduce":
                out = _follow_reduce(client, broker, rec, cfg, positions=positions)
            elif action == "stop":
                out = _follow_stop(client, rec, positions=positions)
            else:
                continue
        except _FollowSkip as exc:
            out = {"skipped": str(exc)}
            follow.record(rec, "SKIP", str(exc))
            _follow_action_notice(rec, out)
            result["actions"].append({"action": action, "symbol": rec.get("symbol"), "skipped": str(exc)})
            continue
        except TradeRejected as exc:
            msg = str(exc)
            follow.record(rec, "ERROR", msg)
            result["errors"].append(f"{rec.get('symbol')} {action} 拒单：{msg}")
            _follow_notice(
                f"跟随失败 · {rec.get('symbol')}",
                template="red",
                fields=[
                    ("动作", action),
                    ("方向", "做多" if rec.get("side") == "BUY" else "做空"),
                ],
                note=msg,
            )
            continue
        except Exception as exc:
            msg = f"{type(exc).__name__}: {_short(str(exc), 160)}"
            follow.record(rec, "ERROR", msg)
            result["errors"].append(f"{rec.get('symbol')} {action} 失败：{msg}")
            _follow_notice(
                f"跟随失败 · {rec.get('symbol')}",
                template="red",
                fields=[("动作", action)],
                note=msg,
            )
            continue

        if out.get("skipped"):
            follow.record(rec, "SKIP", str(out["skipped"]), extra=out)
        else:
            follow.record(rec, "OK", json.dumps(out, ensure_ascii=False, default=str), extra=out)
            # 同一批里可能同时有【平仓】+【开仓】：执行完立刻更新本地持仓快照，
            # 否则第二条会拿着已经平掉的旧仓位做判断。
            symbol = str(rec.get("symbol") or "")
            if action in ("open", "add"):
                positions[symbol] = {
                    "symbol": symbol,
                    "side": "LONG" if rec.get("side") == "BUY" else "SHORT",
                    "qty": float(out.get("qty") or 0),
                    "entry_price": out.get("price"),
                    "mark_price": out.get("price"),
                }
            elif action == "close":
                positions.pop(symbol, None)
            elif action == "reduce":
                pos = positions.get(symbol)
                if pos is not None:
                    left_qty = abs(float(pos.get("qty") or 0)) - float(out.get("qty") or 0)
                    if left_qty <= 1e-12:
                        positions.pop(symbol, None)
                    else:
                        pos["qty"] = left_qty
            committed = sum(_position_margin(client, p) for p in positions.values())
        _follow_action_notice(rec, out)
        result["actions"].append({"action": action, "symbol": rec.get("symbol"), **out})

    _append_log(FOLLOW_TICK_LOG, result)
    _FOLLOW["last"] = result
    return result


def _follow_announce(cfg: dict[str, Any]) -> None:
    """进程启动后推一条：确认「实盘现在只听机器人」，并暴露群与首跟时间。"""
    if _FOLLOW.get("announced"):
        return
    _FOLLOW["announced"] = True
    prof = follow.profile(cfg.get("profile") or {})
    paper_on = bool(cfg.get("paper"))
    live_on = bool(cfg.get("live", True))
    if paper_on and live_on:
        target = "模拟盘 100u + 实盘"
    elif paper_on:
        target = "仅模拟盘 100u（实盘暂停）"
    elif live_on:
        target = "仅实盘"
    else:
        target = "未启用执行"
    fields = [
        ("来源群", "币圈赛博蝈蝈"),
        ("发送者", str(cfg.get("sender") or "田所浩二")),
        ("轮询", f"{float(cfg.get('poll_s') or 3):g} 秒"),
        ("执行", target),
        ("本地模型", "已停用（不参与方向/仓位）"),
    ]
    if prof.get("symbols"):
        fields.append(("机器人标的", " / ".join(str(x) for x in prof["symbols"])))
    if prof.get("decision_bar"):
        fields.append(("决策节拍", str(prof["decision_bar"])))
    if prof.get("risk_pct"):
        fields.append(("单笔风控", f"{float(prof['risk_pct']) * 100:.1f}%"))
    if prof.get("daily_loss_pct") or prof.get("drawdown_pct"):
        daily = f"{float(prof.get('daily_loss_pct') or 0) * 100:.0f}%"
        dd = f"{float(prof.get('drawdown_pct') or 0) * 100:.0f}%"
        fields.append(("熔断", f"日亏 −{daily} / 回撤 −{dd}"))
    _follow_notice(
        "跟随模式已启用 · 模拟盘演练" if (paper_on and not live_on) else "跟随模式已启用 · 实盘只听机器人",
        template="red",
        fields=fields,
        note=(
            "只执行机器人的【开仓/加仓/减仓/平仓/移动止损】播报；"
            "止损止盈按播报价位挂出；本地额度与机器人熔断仍然生效"
        ),
        chat=_paper_chat() if (paper_on and not live_on) else None,
    )


async def follow_loop() -> None:
    while True:
        try:
            cfg = _follow_cfg()
            await asyncio.sleep(max(1.0, float(cfg.get("poll_s") or 3)))
            if not cfg.get("enabled"):
                continue
            _follow_announce(cfg)
            await asyncio.to_thread(follow_tick)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 跟随失败不能把事件循环带崩
            _append_log(FOLLOW_TICK_LOG, {
                "ts_ms": int(time.time() * 1000), "error": f"{type(exc).__name__}: {exc}",
            })


def _live_card_chat() -> str:
    cfg = _notify_cfg()
    return str(cfg.get("detail_chat_id") or cfg.get("chat_id") or "").strip()


def _live_card_message_id() -> str:
    """上次发出的实盘卡 message_id：从 card.jsonl 的最后一条有 id 的记录里取。"""
    if _LIVE_CARD["message_id"]:
        return str(_LIVE_CARD["message_id"])
    if not LIVE_CARD_LOG.exists():
        return ""
    mid = ""
    for line in LIVE_CARD_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            got = str(json.loads(line).get("message_id") or "")
        except json.JSONDecodeError:
            continue
        if got:
            mid = got
    _LIVE_CARD["message_id"] = mid
    return mid


def push_live_card(live: dict[str, Any] | None = None) -> dict[str, Any]:
    """发/原地重绘实盘仓位卡；卡片删了或过期就重发一张并换 id。"""
    chat = _live_card_chat()
    if not NOTIFIER.available() or not chat:
        return {"ok": False, "skipped": "未配置推送群"}
    live = live or live_payload()
    card = build_live_card(live=live, watch=live.get("watch") or {}, url=_public_url())
    message_id = _live_card_message_id()
    if message_id:
        out = NOTIFIER.patch_card(message_id, card)
        if out.get("ok"):
            _LIVE_CARD["patched"] = int(_LIVE_CARD.get("patched") or 0) + 1
            _append_log(LIVE_CARD_LOG, {"ts_ms": int(time.time() * 1000), "message_id": message_id, "action": "patch", "ok": True})
            return out
    out = NOTIFIER.send_card(card, chat)
    if out.get("ok") and out.get("message_id"):
        _LIVE_CARD["message_id"] = str(out["message_id"])
        _LIVE_CARD["sent"] = int(_LIVE_CARD.get("sent") or 0) + 1
        _append_log(LIVE_CARD_LOG, {"ts_ms": int(time.time() * 1000), "message_id": _LIVE_CARD["message_id"], "action": "send", "ok": True})
    else:
        _LIVE_CARD["errors"] = int(_LIVE_CARD.get("errors") or 0) + 1
    return out


def _live_card_signature(live: dict[str, Any]) -> tuple[str, ...]:
    return tuple(sorted(str(p.get("symbol")) for p in (live.get("positions") or [])))


async def live_card_loop() -> None:
    """实盘仓位卡：每 15 分钟原地重绘 + 持仓数变化时立即重绘；顺带盯浮盈变化。

    空仓不刷：起始就没有持仓时一条也不发，避免每 15 分钟推送一张「无持仓」。
    卡片走「仓位详情」，浮盈提醒走「仓位异动」，所以这里不能因为详情群没配就整段退出。
    """
    while True:
        await asyncio.sleep(15)
        try:
            if not NOTIFIER.available():
                continue
            live = await asyncio.to_thread(live_payload)
            if not live.get("has_keys"):
                continue
            await asyncio.to_thread(_live_pnl_watch, live)
            if not _live_card_chat():
                continue
            sig = _live_card_signature(live)
            prev = _LIVE_CARD["signature"]
            changed = prev is not None and sig != prev
            due = int(time.time() * 1000) - int(_LIVE_CARD["last_ms"]) >= LIVE_CARD_S * 1000
            if prev is None and not sig:
                _LIVE_CARD["signature"] = sig
                continue
            if not (changed or (due and sig)):
                continue
            await asyncio.to_thread(push_live_card, live)
            _LIVE_CARD["signature"] = sig
            _LIVE_CARD["last_ms"] = int(time.time() * 1000)
            if changed:
                publish({"type": "live", "data": live})
        except asyncio.CancelledError:
            raise
        except Exception:  # 卡片失败不影响巡检与下单
            continue



@app.get("/api/optimize")
def optimize_status() -> dict[str, Any]:
    return OPTIMIZER.status(load_config())


@app.post("/api/optimize/start")
def optimize_start(body: OptimizeBody) -> dict[str, Any]:
    try:
        return {"ok": True, "optimize": OPTIMIZER.start(body.symbol, body.freq, body.rounds, load_config())}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/optimize/stop")
def optimize_stop() -> dict[str, Any]:
    OPTIMIZER.stop()
    return {"ok": True, "optimize": OPTIMIZER.status(load_config())}


# ---------------------------------------------------------------- 远程投放
# 手机 / 公网浏览器把图片视频传进本机目录（默认 E:\Captures\rong\pic）。
# 与看板同一套闸门：只绑 127.0.0.1，远程走 frpc；入口必须带 WEB_ACCESS_TOKEN。
# 大文件不进内存：请求体原样流式写盘，先写 .part 再原子改名，中断不留半截文件。

UPLOAD_FALLBACK_DIR = r"E:\Captures\rong\pic"
UPLOAD_IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".heic", ".heif", ".tif", ".tiff",
}
UPLOAD_VIDEO_EXT = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp", ".wmv", ".flv", ".mts", ".m2ts", ".ts",
}
UPLOAD_EXT = UPLOAD_IMAGE_EXT | UPLOAD_VIDEO_EXT


def upload_cfg() -> dict[str, Any]:
    return load_config().get("upload") or {}


def upload_dir() -> Path:
    raw = str(upload_cfg().get("dir") or UPLOAD_FALLBACK_DIR).strip()
    return Path(os.path.expandvars(raw))


def upload_max_bytes() -> int:
    try:
        mb = float(upload_cfg().get("max_mb") or 4096)
    except (TypeError, ValueError):
        mb = 4096.0
    return int(max(mb, 1.0) * 1024 * 1024)


def upload_recent(limit: int | None = None) -> list[dict[str, Any]]:
    folder = upload_dir()
    if not folder.is_dir():
        return []
    if limit is None:
        try:
            limit = int(upload_cfg().get("recent") or 24)
        except (TypeError, ValueError):
            limit = 24
    items: list[dict[str, Any]] = []
    with os.scandir(folder) as it:
        for entry in it:
            if not entry.is_file():
                continue
            path = Path(entry.path)
            ext = path.suffix.lower()
            if ext not in UPLOAD_EXT:
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            items.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "mtime_ms": int(stat.st_mtime * 1000),
                    "kind": "video" if ext in UPLOAD_VIDEO_EXT else "image",
                }
            )
    items.sort(key=lambda item: item["mtime_ms"], reverse=True)
    return items[:limit]


def upload_target_name(raw: str) -> str:
    """时间戳前缀 + 原名（去非法字符），同名由调用方加序号，绝不覆盖旧文件。"""
    path = Path(raw.replace("\\", "/"))
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", path.stem).strip(" .")[:60] or "file"
    return f"{time.strftime('%Y%m%d_%H%M%S')}_{stem}{path.suffix.lower()}"


def upload_unique_path(folder: Path, name: str) -> Path:
    target = folder / name
    if not target.exists():
        return target
    stem, ext = target.stem, target.suffix
    for i in range(1, 1000):
        candidate = folder / f"{stem}_{i}{ext}"
        if not candidate.exists():
            return candidate
    return folder / f"{stem}_{secrets.token_hex(3)}{ext}"


@app.get("/api/upload/state")
def upload_state() -> dict[str, Any]:
    folder = upload_dir()
    free_gb: float | None = None
    if folder.is_dir():
        try:
            free_gb = round(shutil.disk_usage(str(folder)).free / 1024**3, 1)
        except OSError:
            free_gb = None
    return {
        "dir": str(folder),
        "dir_exists": folder.is_dir(),
        "max_mb": upload_max_bytes() // 1024**2,
        "free_gb": free_gb,
        "recent": upload_recent(),
    }


@app.put("/api/upload")
async def upload_put(request: Request, name: str = "") -> dict[str, Any]:
    ext = Path(name or "").suffix.lower()
    if ext not in UPLOAD_EXT:
        raise HTTPException(status_code=415, detail=f"不支持的文件类型：{ext or '无后缀'}")

    folder = upload_dir()
    if not folder.is_dir():
        raise HTTPException(status_code=400, detail=f"目标目录不存在：{folder}")

    limit = upload_max_bytes()
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail=f"超过单文件上限 {limit // 1024**2} MB")

    target = upload_unique_path(folder, upload_target_name(name))
    part = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
    written = 0
    saved = False
    try:
        with part.open("wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if written > limit:
                    raise HTTPException(status_code=413, detail=f"超过单文件上限 {limit // 1024**2} MB")
                fh.write(chunk)
        if written == 0:
            raise HTTPException(status_code=400, detail="空文件")
        os.replace(part, target)
        saved = True
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写盘失败：{exc}") from exc
    finally:
        if not saved:  # 断线、超限、写盘失败都不留半截文件
            part.unlink(missing_ok=True)

    return {
        "name": target.name,
        "size": written,
        "path": str(target),
        "url": f"/api/upload/media/{target.name}",
    }


@app.get("/api/upload/media/{name}")
def upload_media(name: str) -> FileResponse:
    if not name or name != Path(name).name or name.startswith("."):
        raise HTTPException(status_code=400, detail="非法文件名")
    path = upload_dir() / name
    if not path.is_file() or path.suffix.lower() not in UPLOAD_EXT:
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(path)


@app.get("/show")
def show_page() -> FileResponse:
    """文字动画页：粒子聚字，公网免口令可看（首页/账本仍然要口令）。"""
    return FileResponse(STATIC_DIR / "show.html")


@app.get("/")
def index() -> HTMLResponse:
    """首页：给静态资源追加 mtime 版本参数并禁用缓存。

    否则改完 app.js/styles.css 后浏览器仍跑旧文件，界面看起来「没有实时变动」，
    实际是新代码根本没加载。
    """
    try:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(status_code=500, detail="index.html 缺失")
    for name in ("styles.css", "app.js"):
        try:
            stamp = int((STATIC_DIR / name).stat().st_mtime)
        except OSError:
            stamp = 0
        html = html.replace(f"/static/{name}", f"/static/{name}?v={stamp}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
