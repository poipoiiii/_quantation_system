"""主升浪起爆提醒：只推飞书，不下单。

为什么单独做一条：
- 自动策略在 121 笔后没有证明出正期望（毛利 −27.76、手续费 35.28），
  现在改为人工执行；本模块只做「筛选 + 飞书卡片」，不碰账本、不发任何委托。

默认规则（起爆口径，抓一拉二三十个点的第一段）：
- 池：24h 涨幅榜前 50（沿用 altcoin.universe 的成交额与排除规则）
- 触发：15m 已收盘 K 线**首次**收盘突破前 24 小时最高（前 96 根 15m），且收阳
- 量能：15m 成交量 ≥ 前 20 根均量 × 3
- 强势但不追高：24h 涨幅 5%~50%；15m 收盘距 MA20 ≤ 5%
- 趋势：1h 已收盘 收盘 > MA20，且 MA20 比 6 小时前高
- 冷却：同一标的 4 小时内只提醒一次；每小时最多 3 条；只认刚收盘的那根 15m
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path
from typing import Any

import pandas as pd

from src.web import altcoin

ALERT_DIR = Path(__file__).resolve().parents[2] / "data" / "paper" / "altcoin"
ALERT_STATE = ALERT_DIR / "alerts.json"
ALERT_LOG = ALERT_DIR / "alerts.jsonl"

DEFAULT: dict[str, Any] = {
    "enabled": True,
    "scan_s": 300,
    "timeframe": "15m",
    "trend_timeframe": "1h",
    "ma_fast": 20,
    "breakout_lookback_bars": 96,
    "min_change_pct": 0.05,
    "max_change_pct": 0.50,
    "volume_lookback": 20,
    "volume_ratio": 3.0,
    "max_distance_pct": 0.05,
    "stop_buffer_pct": 0.004,
    "max_stop_pct": 0.08,
    "cooldown_s": 14400,
    "max_per_hour": 3,
    "max_cross_age_min": 20,
    "chat_id": "",
    "limit": 160,
}

_INTERVAL_MS = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}

_LOCK = threading.Lock()


def config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**DEFAULT, **{k: v for k, v in (overrides or {}).items() if v is not None}}


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(ALERT_STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "last": {str(k): int(v) for k, v in (data.get("last") or {}).items()},
        "recent": [int(x) for x in (data.get("recent") or []) if str(x).lstrip("-").isdigit()],
    }


def _save_state(state: dict[str, Any]) -> None:
    try:
        ALERT_STATE.parent.mkdir(parents=True, exist_ok=True)
        ALERT_STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _append_log(record: dict[str, Any]) -> None:
    try:
        ALERT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ALERT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _closed(df: pd.DataFrame, interval_ms: int, now_ms: int) -> pd.DataFrame:
    """只留已收盘 K 线：最后一根未闭合的蜡烛不参与判断。"""
    if df is None or len(df) == 0:
        return pd.DataFrame()
    d = df.copy()
    t = d["open_time"].astype("int64")
    return d[t + interval_ms <= int(now_ms)].sort_values("open_time")


def evaluate(
    symbol: str,
    bars: pd.DataFrame,
    trend_bars: pd.DataFrame,
    meta: dict[str, Any],
    cfg: dict[str, Any] | None,
    now_ms: int,
) -> dict[str, Any] | None:
    """判断一根刚收盘的 15m 是否构成「首次放量突破前 24h 最高」的起爆点。"""
    conf = config(cfg)
    tf = str(conf["timeframe"])
    trend_tf = str(conf["trend_timeframe"])
    tf_ms = _INTERVAL_MS.get(tf, 900_000)
    tr_ms = _INTERVAL_MS.get(trend_tf, 3_600_000)
    ma_fast = max(int(conf["ma_fast"]), 2)
    lb = max(int(conf["volume_lookback"]), 5)
    look = max(int(conf["breakout_lookback_bars"]), 12)

    change = float(meta.get("change_pct") or 0)
    if not (float(conf["min_change_pct"]) <= change <= float(conf["max_change_pct"])):
        return None  # 刚有起色到已经涨疯之间：太弱没启动、太强不接最后一棒

    b = _closed(bars, tf_ms, int(now_ms))
    t = _closed(trend_bars, tr_ms, int(now_ms))
    if len(b) < max(look + 2, ma_fast + 2, lb + 2, 30) or len(t) < ma_fast + 8:
        return None
    last_open = int(b["open_time"].iloc[-1])
    if int(now_ms) - (last_open + tf_ms) > int(conf["max_cross_age_min"]) * 60_000:
        return None  # 只认刚收盘的那根，运行中断后不补发旧信号

    bc = b["close"].astype("float64").to_numpy()
    bo = b["open"].astype("float64").to_numpy()
    bl = b["low"].astype("float64").to_numpy()
    bh = b["high"].astype("float64").to_numpy()
    bv = b["volume"].astype("float64").to_numpy()
    if not (bc[-1] > bo[-1]):
        return None  # 突破这根必须收阳
    prior_high = float(bh[-(look + 1):-1].max())
    if not (bc[-1] > prior_high):
        return None  # 必须首次收在前 24 小时最高之上
    bf = pd.Series(bc).rolling(ma_fast).mean().to_numpy()
    if not (bc[-1] > bf[-1]):
        return None
    vol_base = float(bv[-lb - 1:-1].mean())
    if vol_base <= 0:
        return None
    vol_ratio = float(bv[-1] / vol_base)
    if vol_ratio < float(conf["volume_ratio"]):
        return None
    dist = float(bc[-1] / bf[-1] - 1.0)
    if dist > float(conf["max_distance_pct"]):
        return None  # 距离 MA20 太远，等回踩而不是追

    tc = t["close"].astype("float64").to_numpy()
    tf_ = pd.Series(tc).rolling(ma_fast).mean().to_numpy()
    if not (tc[-1] > tf_[-1] and tf_[-1] > tf_[-7]):
        return None  # 1h 收盘在 MA20 上方且 MA20 上行

    price = float(bc[-1])
    stop = min(float(bl[-1]), float(bf[-1])) * (1.0 - float(conf["stop_buffer_pct"]))
    risk = price - stop
    if risk <= 0:
        return None
    risk_pct = risk / price
    if risk_pct > float(conf["max_stop_pct"]):
        return None  # 止损太宽，说明这根 K 线波动不适合按均线做
    return {
        "symbol": symbol,
        "price": price,
        "change_pct": change,
        "quote_vol_usdt": float(meta.get("quote_vol_usdt") or 0),
        "tf": tf,
        "trend_tf": trend_tf,
        "ma_fast": float(bf[-1]),
        "trend_ma_fast": float(tf_[-1]),
        "ma_fast_n": ma_fast,
        "prior_high": prior_high,
        "vol_ratio": vol_ratio,
        "dist_ma": dist,
        "bar_open": float(bo[-1]),
        "bar_low": float(bl[-1]),
        "stop": float(stop),
        "risk_pct": float(risk_pct),
        "tp1": price * 1.10,
        "tp2": price * 1.20,
        "bar_open_time": last_open,
    }


def scan(client: Any, cfg: dict[str, Any], now_ms: int) -> tuple[list[dict[str, Any]], list[str]]:
    """扫一遍涨幅榜前 50；每个标的取 15m + 1h 已收盘 K 线，返回命中的信号。"""
    conf = config(cfg.get("alert") or {})
    rows = altcoin.gainers(client, cfg)
    if not rows:
        return [], []
    limit = max(int(conf["limit"]), 80)
    out: list[dict[str, Any]] = []
    errors: list[str] = []

    def fetch(row: dict[str, Any]) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
        sym = str(row["symbol"])
        return (
            row,
            client.fetch_latest_klines(sym, str(conf["timeframe"]), limit=limit),
            client.fetch_latest_klines(sym, str(conf["trend_timeframe"]), limit=limit),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(fetch, row) for row in rows]
        for fut in concurrent.futures.as_completed(futs):
            try:
                row, bars, trend = fut.result()
            except Exception as exc:  # 单标的失败不拖垮整轮
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            sig = evaluate(str(row["symbol"]), bars, trend, row, conf, now_ms)
            if sig is not None:
                out.append(sig)
    out.sort(key=lambda s: s["vol_ratio"], reverse=True)
    return out, errors


def scan_and_alert(
    client: Any,
    cfg: dict[str, Any],
    now_ms: int,
    notice: Any,
) -> dict[str, Any]:
    """扫一轮，按冷却与每小时上限发飞书提醒；notice 返回 False 表示没发出去。"""
    conf = config(cfg.get("alert") or {})
    if not bool(conf.get("enabled", True)):
        return {"signals": [], "sent": [], "errors": []}
    signals, errors = scan(client, cfg, now_ms)
    with _LOCK:
        state = _load_state()
        last = state["last"]
        recent = [x for x in state["recent"] if x > int(now_ms) - 3_600_000]
        cooldown_ms = int(float(conf["cooldown_s"]) * 1000)
        max_hour = max(int(conf["max_per_hour"]), 0)
        sent: list[str] = []
        for sig in signals:
            sym = str(sig["symbol"])
            if int(now_ms) - int(last.get(sym, 0)) < cooldown_ms:
                continue
            if len(recent) >= max_hour:
                break
            try:
                ok = notice(sig)
            except Exception as exc:
                errors.append(f"notify {sym}: {type(exc).__name__}: {exc}")
                continue
            if ok is False:
                errors.append(f"notify {sym}: 飞书通道不可用")
                continue
            last[sym] = int(now_ms)
            recent.append(int(now_ms))
            sent.append(sym)
            _append_log({"ts_ms": int(now_ms), **sig})
        _save_state({"last": last, "recent": recent})
    return {
        "signals": [s["symbol"] for s in signals],
        "sent": sent,
        "errors": errors,
        "ts_ms": int(now_ms),
    }


def last_alerts(limit: int = 50) -> dict[str, Any]:
    """最近发过的提醒（只读，供排障/看板用）。"""
    rows: list[dict[str, Any]] = []
    try:
        for line in ALERT_LOG.read_text(encoding="utf-8").splitlines()[-limit:]:
            if line.strip():
                rows.append(json.loads(line))
    except (OSError, json.JSONDecodeError):
        pass
    return {"state": _load_state(), "alerts": rows, "server_time_ms": int(time.time() * 1000)}
