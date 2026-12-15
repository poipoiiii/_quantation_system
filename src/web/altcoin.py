"""altcoin.py — 山寨异动套：24h 涨幅榜前 50 里抓 1m 放量突破。

与「低波动截面 + 24 根动量」那套完全独立：
- 选池只认全市场 24h 涨幅榜（ticker/24hr 一次全量，weight=40），不做 92 标的归档截面；
- 触发只看最近已收盘的 1m K 线：涨幅 ≥ 阈值、量比 ≥ 阈值、且收在近 N 根最高价之上；
- 只做多：在抛物线拉升里做空，滑点与逼空风险都不对称；
- 独立模拟盘账本（data/paper/altcoin/），不与主模拟盘、实盘互相写入。

红线：
- agents.md §5.2：只用已收盘 K 线，最后一根未闭合的一律丢弃；
- agents.md §5.4：候选池 50 个 × 20 秒一拍 ≈ 150 weight/分，远低于 2400 预算；
- agents.md §5.12：本模块只动模拟盘账本，不向交易所发任何单。
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from src.api_client import BinanceFuturesClient
from src.web.trading import MIN_ORDER_NOTIONAL, PaperLedger, TradeRejected

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / "data" / "paper" / "altcoin"
LEDGER = PaperLedger(dir=DIR)
SIGNAL_LOG = DIR / "signals.jsonl"
FILLS_PATH = DIR / "fills.jsonl"
STATE_PATH = DIR / "altstate.json"
MINUTE_MS = 60_000
FIVE_MIN_MS = 300_000
FAST_MS = 5_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
# 大屏持仓图可选的周期；1m 走 WS 本地聚合，其余走 REST
INTERVAL_MS = {
    "1m": MINUTE_MS,
    "3m": 180_000,
    "5m": FIVE_MIN_MS,
    "15m": 900_000,
    "1h": HOUR_MS,
    "4h": 14_400_000,
}

# 稳定币 / 法币计价对 / 杠杆代币不参与涨幅榜：它们要么不动，要么是衍生品噪声
STABLE_BASES = {
    "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EURI", "AEUR", "USD1",
    "EUR", "GBP", "TRY", "BRL", "ARS", "JPY", "AUD",
}
LEVERAGED_SUFFIX = ("UPUSDT", "DOWNUSDT", "BULLUSDT", "BEARUSDT")

DEFAULT: dict[str, Any] = {
    "enabled": False,
    "scan_s": 1,                   # 选股扫描节拍：WS 行情下 1 秒；WS 断开回落 3 秒 REST
    "manage_s": 1,                 # 持仓巡检节拍：止损/失效线/回撤止盈每 1 秒判一次
    "manage_active_s": 1,          # 高活跃收紧档；当前与 manage_s 相同
    "active_move_pct": 0.003,      # 活跃判定：任一持仓标记价相对上次巡检变动 ≥0.3%
    "rank_s": 20,                  # 涨幅榜刷新间隔（ticker/24hr 一次 weight=40）
    "cooldown_s": 0,               # 0 = 平仓后不冷却，出现新触发就再进
    "notify_chat_id": "",          # 留空 = 用 notify.paper_chat_id（「Quanty 模拟盘」）
    "universe": {
        "top_n": 50,               # 只看涨幅榜前 50
        "min_quote_volume": 5_000_000,   # 24h 成交额门槛：低于 5M 的盘口太薄
        "exclude": ["BTCUSDT", "ETHUSDT"],
    },
    "trigger": {
        "window": 1,               # 最近 1 根已收盘 1m K 线
        "min_ret_pct": 0.015,      # 该窗口涨幅 ≥ 1.5%
        "volume_ratio": 2.0,       # 成交量 ≥ 前 N 根均量的 2 倍
        "vol_lookback": 20,        # 均量基准根数
        "breakout_lookback": 5,    # 收盘价高于前 5 根最高价（原 20 根太严，启动段常错过）
        "structure_bars": 3,       # 最近 3 根已收盘 1m 的低点与收盘都要抬高
        "require_structure": True,  # 关掉就回到只看涨幅/量比/前高
        "use_forming_bar": True,   # 实盘触发允许读当前未收盘 1m 的实时累计值
        # 10m 结构闸门：用 1m K 线聚合，币安没有 10m 周期
        "context_10m": {
            "enabled": False,      # False = 只记录不拦截：下跌后的回抽拉升同样可以做
            "window": 10,          # 最近 10 分钟
            "min_ret_pct": 0.01,   # 10 分钟涨幅 ≥ 1%
            "vol_ratio": 1.5,      # 10 分钟量 ≥ 前 20 根均量的 1.5 倍
            "vol_lookback": 20,
        },
    },
    # 5s 快速通道：1m 收盘太慢，用逐笔聚合的 5s bar 抢 30~50 秒，
    # 但必须同时看到「主动买占优 + 单笔不集中 + 突破后站稳一根」才进场，防诱多。
    "fast": {
        "enabled": True,
        "bar_s": 5,                # 5 秒 bar（逐笔聚合，REST 兜底时禁用）
        "min_ret_pct": 0.0035,     # 单根 5s 涨幅 ≥ 0.35%
        "cum_bars": 3,             # 或最近 3 根累计
        "cum_ret_pct": 0.006,      # 累计 ≥ 0.6%
        "cum_last_ret_pct": 0.00175,  # 走累计路径时最后一根自己也要 ≥0.175%，防「前面拉完、最后一根横住」
        "vol_lookback": 24,        # 前 24 根 5s（2 分钟）作量能基准
        "vol_ratio": 3.0,          # 量 ≥ 基准中位数的 3 倍
        "level_bars": 12,          # 突破前 60 秒的 5s 最高价
        "buy_share_min": 0.60,     # 最近两根 5s 主动买占比 ≥ 60%
        "max_trade_share": 0.25,   # 单笔最大成交量 ≤ 窗口的 25%（防一根鲸鱼拉升）
        "hold_check_s": 15,        # 入场 15 秒内跌回突破位 → 认定诱多，立即撤
        "one_m_filter": True,      # 1m 只做方向过滤：收盘不低于 5 根均线 0.5%
        "one_m_structure_bars": 3, # 急拉还必须过 1m 结构：最近 3 根 1m 低点/收盘抬高
        "one_m_breakout_bars": 5,  # 最近的 1m 收盘站上前 5 根最高
        "one_m_ret_pct": 0.01,     # 当前 1m 涨幅 ≥1% 才允许急拉进（不再是纯 5s 噪声）
    },
    "entry": {
        "max_slip_pct": 0.005,     # 现价低于信号收盘价超过 0.5% 就放弃这一笔
        "min_impulse_ratio": 1.0,  # 突破单：1m 涨幅 ÷ 止损宽度 ≥ 1，撑不起止损的脉冲不做
        "hold_check_s": 20,        # 突破单入场 20 秒内跌回突破位下方 → 突破失守，立即撤
    },
    # 横盘区间波段：突破之外的第二条入场路径。区间下沿做多，目标区间上部，
    # 只做多、只吃箱体内的往返，不在下跌破位时接刀。
    "range": {
        "enabled": True,
        "lookback_min": 60,        # 用最近 60 分钟划定箱体
        "min_width_pct": 0.022,    # 箱体太窄不值得做（<2.2% 一根 1m 噪音就能扫掉）
        "max_width_pct": 0.12,     # 太宽说明不是横盘
        "touch_pct": 0.003,        # 距上下沿 0.3% 内算触碰
        "min_touches": 2,          # 上下沿各至少触碰 2 次
        "entry_zone": 0.15,        # 现价落在区间底部 15% 才进
        "require_flat_floor": True,  # 下沿必须被前后两段都踩过且没有下移：下跌通道不接刀
        "require_flat_ceiling": True,  # 上沿同样：后半段高点不能低于前半段，下降三角不做多
        "confirm_1m": True,        # 最近一根已收盘 1m 必须收阳并站上 5 根均线（止跌确认）
        "stop_buffer_pct": 0.006,  # 止损放在箱体下沿再低 0.6%（0.4% 被 1m 下影扫过）
        "tp_frac": 0.85,           # 目标 = 下沿 + 85% 区间高度
        "time_stop_min": 20,       # 区间单 20 分钟没到目标就撤
    },
    # 埋伏：用 10% 权益做中周期（1h）回踩，不追突破；没机会就一直空着。
    # 当前默认关闭：短线两笔常吃满 90% 保证金，埋伏实际没钱开，先空着不占口径。
    "ambush": {
        "enabled": False,
        "margin_pct": 0.10,        # 单笔保证金 = 权益 × 10%
        "max_positions": 1,        # 最多 1 笔，独立于短线 2 笔
        "scan_s": 300,             # 5 分钟扫一次
        "h1_limit": 120,           # 取多少根 1h
        "ma_period": 20,           # 1h MA20 定趋势
        "slope_bars": 6,           # MA20 相比 6 小时前在上行
        "pullback_below_pct": 0.03,  # 现价 ≥ MA20×(1−3%)
        "pullback_above_pct": 0.01,  # 现价 ≤ MA20×(1+1%)
        "swing_lookback_h": 24,    # 止损 = 最近 24 根 1h 最低
        "stop_buffer_pct": 0.005,  # 结构低点再低 0.5%
        "max_sl_pct": 0.08,        # 结构止损超过 8% 说明这不是回踩，是崩了
        "leverage": 3,             # 中周期回踩只用 3x，10% 保证金 ≈ 30% 权益名义
        "stall_min": 60,           # 埋伏不按短线 5 分钟算：给 60 分钟等结构走
        "time_stop_min": 240,      # 4 小时没走起来就撤
    },
    "risk": {
        "max_positions": 2,        # 同时最多 2 笔
        "risk_per_trade_pct": 0.10,  # 单笔 1R ≤ 权益的 10%（试验阶段口径，见 config）
        "margin_cap_pct": 0.45,    # 单笔保证金 ≤ 权益的 45%
        "leverage": 8,             # 杠杆上限；实际由止损宽度反推，保证强平距离 ≥ 2R
        "sl_atr_mult": 1.5,        # 止损 = 1.5 × 5m ATR
        "atr_period": 14,
        "min_sl_pct": 0.005,       # 止损不小于 0.5%，避免 1m 噪声扫单
        "max_sl_pct": 0.05,        # 止损超过 5% 说明波动失控，放弃这笔
        "tp_r": 0.0,               # 0 = 不设固定止盈：让利润奔跑，靠峰值回撤离场
        "be_r": 1.0,               # +1R 止损移到保本
        "trail_r": 0.7,            # 保本后从峰值回撤 0.7R 离场（唯一的止盈方式）
        "time_stop_min": 60,       # 60 分钟没走到 +1R 就离场
        "stall_min": 5,            # 进场后 5 分钟还没走出 0.3R：时间就是金钱，直接撤
        "stall_r": 0.3,            # 「没波动」的定义：最大有利波动 < 0.3R
        "fail_r": 0.3,             # 失效线：跌破开仓价 0.3R 且 1m 收阴 → 立刻走
        "fail_enabled": True,      # 长线扛单模式可关掉 0.3R 失效
        "stall_enabled": True,     # 长线扛单模式可关掉 5 分钟无波动离场
        "max_loss_pct": 0.03,      # 单笔最大亏损 ≤ 权益 3%：0.3R 比这更远时按 3% 截断
    },
}


def _cfg(overrides: dict[str, Any] | None) -> dict[str, Any]:
    base = {**DEFAULT, **(overrides or {})}
    over = overrides or {}
    base["universe"] = {**DEFAULT["universe"], **(over.get("universe") or {})}
    base["trigger"] = {**DEFAULT["trigger"], **(over.get("trigger") or {})}
    base["trigger"]["context_10m"] = {
        **DEFAULT["trigger"]["context_10m"], **((over.get("trigger") or {}).get("context_10m") or {}),
    }
    base["range"] = {**DEFAULT["range"], **(over.get("range") or {})}
    base["fast"] = {**DEFAULT["fast"], **(over.get("fast") or {})}
    base["ambush"] = {**DEFAULT["ambush"], **(over.get("ambush") or {})}
    base["risk"] = {**DEFAULT["risk"], **(over.get("risk") or {})}
    return base


def config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """合并默认值后的配置（看板层读取用）。"""
    return _cfg(overrides)


# ---------------------------------------------------------------- 状态落盘


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "cooldown": dict(data.get("cooldown") or {}),
        "peak": dict(data.get("peak") or {}),
        "kinds": dict(data.get("kinds") or {}),
        "notes": dict(data.get("notes") or {}),
        "fast_levels": dict(data.get("fast_levels") or {}),
        "break_levels": dict(data.get("break_levels") or {}),
        "signals": list(data.get("signals") or [])[-20:],
        "last_ts_ms": int(data.get("last_ts_ms") or 0),
        "last": data.get("last") or {},
    }


def _save_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        for attempt in range(5):
            try:
                tmp.replace(STATE_PATH)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except OSError:
        pass  # 状态丢了最坏只是重启后冷却与峰值重置，不影响已落盘的账本


def _append_log(path: Path, record: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def reset(cash: float = 100.0, reason: str = "") -> dict[str, Any]:
    """重置独立模拟盘：清空持仓与现金、冷却、峰值与触发台账。

    reason 必填并写进 fills.jsonl 的 RESET 流水，否则多轮重置之后
    没人能说清每轮的起点与动机（与主模拟盘同一口径）。
    """
    state = LEDGER.reset(float(cash), reason=reason.strip())
    # 覆盖成空状态而不是 unlink：Windows 下 tick 正在写盘时 unlink 会静默失败，
    # 旧的触发台账/冷却会残留到大屏，看起来像「重置没生效」
    _save_state({
        "cooldown": {}, "peak": {}, "kinds": {}, "notes": {},
        "fast_levels": {}, "break_levels": {},
        "signals": [], "last_ts_ms": 0, "last": {},
    })
    _SEEN_BAR.clear()
    _SEEN_FAST.clear()
    _append_log(SIGNAL_LOG, {
        "ts_ms": int(time.time() * 1000),
        "event": "RESET",
        "cash_usdt": float(cash),
        "reason": reason.strip(),
    })
    return state


def history(limit: int = 500) -> dict[str, Any]:
    """本次重置之后的全部成交（新→旧），供大屏「历史明细」按需拉取。

    每秒推送只带最近 40 笔；这里直接读 fills.jsonl，按最后一条 RESET 切片，
    避免把整段历史塞进 WebSocket 快照。
    """
    records: list[dict[str, Any]] = []
    try:
        lines = FILLS_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # 损坏行跳过，不猜测补值
        if isinstance(rec, dict):
            records.append(rec)
    last_reset = -1
    for i, rec in enumerate(records):
        if rec.get("event") == "RESET":
            last_reset = i
    reset = records[last_reset] if last_reset >= 0 else None
    fills = [r for r in records[last_reset + 1:] if r.get("event") == "FILL"]
    fills.reverse()
    cap = max(int(limit), 1)
    # 胜率只统计平仓腿（SELL）；BUY 的 realized 恒为 0
    closed = [r for r in fills if str(r.get("side") or "").upper() == "SELL"]
    wins = [r for r in closed if float(r.get("realized_pnl_usdt") or 0) > 0]
    losses = [r for r in closed if float(r.get("realized_pnl_usdt") or 0) < 0]
    gross_win = sum(float(r.get("realized_pnl_usdt") or 0) for r in wins)
    gross_loss = abs(sum(float(r.get("realized_pnl_usdt") or 0) for r in losses))
    by_exit: dict[str, int] = {}
    for r in closed:
        key = str(r.get("type") or "?")
        by_exit[key] = by_exit.get(key, 0) + 1
    return {
        "reset": reset,
        "count": len(fills),
        "truncated": len(fills) > cap,
        "realized_usdt": round(sum(float(r.get("realized_pnl_usdt") or 0) for r in fills), 6),
        "fees_usdt": round(sum(float(r.get("fee_usdt") or 0) for r in fills), 6),
        "closed": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(closed), 4) if closed else None,
        "avg_win_usdt": round(gross_win / len(wins), 4) if wins else 0.0,
        "avg_loss_usdt": round(gross_loss / len(losses), 4) if losses else 0.0,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "by_exit": by_exit,
        "fills": fills[:cap],
    }


# ---------------------------------------------------------------- 选池


def gainers(client: BinanceFuturesClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """全市场 24h 涨幅榜前 N（只保留 USDT 永续、成交额达标的标的）。"""
    universe = cfg.get("universe") or {}
    top_n = int(universe.get("top_n") or 50)
    min_vol = float(universe.get("min_quote_volume") or 0)
    exclude = {str(s).upper() for s in (universe.get("exclude") or [])}

    allowed: set[str] = set()
    for row in client.exchange_info().get("symbols", []):
        if row.get("contractType") != "PERPETUAL":
            continue
        if row.get("quoteAsset") != "USDT" or row.get("status") != "TRADING":
            continue
        base = str(row.get("baseAsset") or "")
        symbol = str(row.get("symbol") or "").upper()
        if not symbol or symbol in exclude:
            continue
        if base in STABLE_BASES or base.endswith(LEVERAGED_SUFFIX):
            continue
        allowed.add(symbol)

    rows: list[dict[str, Any]] = []
    for tick in client.ticker_24h_all():
        symbol = str(tick.get("symbol") or "").upper()
        if symbol not in allowed:
            continue
        try:
            change = float(tick["priceChangePercent"])
            quote_vol = float(tick["quoteVolume"])
            last = float(tick["lastPrice"])
        except (KeyError, TypeError, ValueError):
            continue
        if quote_vol < min_vol or change <= 0 or last <= 0:
            continue
        rows.append({
            "symbol": symbol,
            "change_pct": round(change, 2),
            "quote_vol_usdt": round(quote_vol, 0),
            "last_price": last,
        })
    rows.sort(key=lambda r: r["change_pct"], reverse=True)
    return rows[:top_n]


_RANK: dict[str, Any] = {"ts": 0.0, "rows": []}
# 同一根 1m 已收盘 K 线只判一次：20 秒一拍会在同一分钟里重复看到同一根触发，
# 不去重就会把「满仓跳过」当成几十条信号刷进台账。
_SEEN_BAR: dict[str, int] = {}
# 5s 快速通道的去重：同一根已收盘 5s 只判一次
_SEEN_FAST: dict[str, int] = {}
# 上一次巡检的标记价：用来判定「高活跃」，把巡检节拍从 5 秒收到 3 秒
_LAST_MARKS: dict[str, float] = {}


def universe(client: BinanceFuturesClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """涨幅榜按 rank_s 缓存；刷新失败沿用上一份，不把候选池清空。"""
    ttl = max(float(cfg.get("rank_s") or 60), 10.0)
    if _RANK["rows"] and time.time() - float(_RANK["ts"]) < ttl:
        return _RANK["rows"]
    rows = gainers(client, cfg)
    _RANK.update({"ts": time.time(), "rows": rows})
    return rows


# ---------------------------------------------------------------- 触发判定


def closed_bars(frame: pd.DataFrame, step_ms: int, now_ms: int) -> pd.DataFrame:
    """只保留已收盘 K 线：open_time + 周期 ≤ now（agents.md §5.2）。"""
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["open_time", "open", "high", "low", "close", "volume"])
    bars = frame.copy()
    bars["open_time"] = bars["open_time"].astype("int64")
    return bars[bars["open_time"] + step_ms <= now_ms].reset_index(drop=True)


def evaluate_burst(
    frame: pd.DataFrame,
    cfg: dict[str, Any],
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """1m 放量突破判定；返回触发明细，不满足返回 None。

    纯函数：只吃 K 线，不发请求、不写盘，便于用合成数据做前视偏差测试。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    trig = cfg.get("trigger") or {}
    window = max(int(trig.get("window") or 1), 1)
    lookback = max(int(trig.get("vol_lookback") or 20), 1)
    breakout = max(int(trig.get("breakout_lookback") or 5), 1)
    structure = max(int(trig.get("structure_bars") or 3), 2)
    min_ret = float(trig.get("min_ret_pct") or 0.015)
    min_ratio = float(trig.get("volume_ratio") or 2.0)

    bars = closed_bars(frame, MINUTE_MS, now_ms)
    need = max(window, lookback, breakout, structure) + 2
    if len(bars) < need:
        return None

    close = bars["close"].astype("float64").to_numpy()
    high = bars["high"].astype("float64").to_numpy()
    low = bars["low"].astype("float64").to_numpy()
    volume = bars["volume"].astype("float64").to_numpy()

    ret = float(close[-1] / close[-1 - window] - 1.0)
    base_vol = float(volume[-(lookback + 1):-1].mean())
    ratio = float(volume[-1] / base_vol) if base_vol > 0 else 0.0
    prior_high = float(high[-(breakout + 1):-1].max())

    if ret < min_ret or ratio < min_ratio or close[-1] <= prior_high:
        return None
    # 结构确认：最近 N 根 1m 的低点与收盘都要抬高，滤掉「一根脉冲 + 前面在跌」
    if bool(trig.get("require_structure", True)):
        for i in range(1, structure):
            if not (low[-structure + i] > low[-structure + i - 1]
                    and close[-structure + i] > close[-structure + i - 1]):
                return None
    return {
        "ret": round(ret, 6),
        "vol_ratio": round(ratio, 3),
        "close": float(close[-1]),
        "prior_high": prior_high,
        "bar_open_ms": int(bars["open_time"].iloc[-1]),
    }


def evaluate_burst_live(
    frame: pd.DataFrame,
    cfg: dict[str, Any],
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """实盘触发：用当前未收盘 1m 的实时累计值判定，抢在整分钟收盘前进场。

    红线 §5.2 的「只用已收盘 K 线」约束的是回测/特征；实盘读当前 bar 的实时值
    不是未来函数。回测与统计仍走 `evaluate_burst`（只吃已收盘）。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    trig = cfg.get("trigger") or {}
    if not bool(trig.get("use_forming_bar", True)):
        return evaluate_burst(frame, cfg, now_ms)
    if frame is None or frame.empty:
        return None

    bars = frame.copy()
    bars["open_time"] = bars["open_time"].astype("int64")
    closed = bars[bars["open_time"] + MINUTE_MS <= now_ms].reset_index(drop=True)
    live = bars[bars["open_time"] + MINUTE_MS > now_ms]
    if live.empty:
        return None

    window = max(int(trig.get("window") or 1), 1)
    lookback = max(int(trig.get("vol_lookback") or 20), 1)
    breakout = max(int(trig.get("breakout_lookback") or 5), 1)
    structure = max(int(trig.get("structure_bars") or 3), 2)
    min_ret = float(trig.get("min_ret_pct") or 0.015)
    min_ratio = float(trig.get("volume_ratio") or 2.0)
    if len(closed) < max(window, lookback, breakout, structure) + 1:
        return None

    close = closed["close"].astype("float64").to_numpy()
    high = closed["high"].astype("float64").to_numpy()
    low = closed["low"].astype("float64").to_numpy()
    volume = closed["volume"].astype("float64").to_numpy()
    cur = live.iloc[-1]
    cur_close = float(cur["close"])
    cur_vol = float(cur["volume"])
    if cur_close <= 0:
        return None

    ret = float(cur_close / close[-1 - window] - 1.0)
    base_vol = float(volume[-lookback:].mean())
    ratio = float(cur_vol / base_vol) if base_vol > 0 else 0.0
    prior_high = float(high[-breakout:].max())
    if ret < min_ret or ratio < min_ratio or cur_close <= prior_high:
        return None
    # 结构确认：未收盘这根之前的 N 根 1m 低点与收盘都要抬高
    if bool(trig.get("require_structure", True)):
        for i in range(1, structure):
            if not (low[-structure + i] > low[-structure + i - 1]
                    and close[-structure + i] > close[-structure + i - 1]):
                return None
    return {
        "ret": round(ret, 6),
        "vol_ratio": round(ratio, 3),
        "close": cur_close,
        "prior_high": prior_high,
        "bar_open_ms": int(cur["open_time"]),
        "forming": True,
    }


def evaluate_fast(
    frame: pd.DataFrame,
    frame_1m: pd.DataFrame | None,
    cfg: dict[str, Any],
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """5s 快速通道：放量突破 + 主动买占优 + 单笔不集中 + 站稳一根 5s 才触发。

    数据来自 WS 逐笔聚合（src/web/altfeed.py 的 fast_frame），REST 兜底时调用方不走这里。
    纯函数：只吃 K 线，不请求、不写盘。
    """
    conf = cfg.get("fast") or {}
    if not bool(conf.get("enabled", True)):
        return None
    if frame is None or frame.empty:
        return None
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    bar_ms = max(int(conf.get("bar_s") or 5), 1) * 1000
    vol_lookback = max(int(conf.get("vol_lookback") or 24), 5)
    level_bars = max(int(conf.get("level_bars") or 12), 3)
    cum_bars = max(int(conf.get("cum_bars") or 3), 2)
    min_ret = float(conf.get("min_ret_pct") or 0.0035)
    cum_ret = float(conf.get("cum_ret_pct") or 0.006)
    vol_ratio = float(conf.get("vol_ratio") or 3.0)
    buy_min = float(conf.get("buy_share_min") or 0.60)
    trade_cap = float(conf.get("max_trade_share") or 0.25)

    bars = frame.copy()
    bars["open_time"] = bars["open_time"].astype("int64")
    bars = bars.sort_values("open_time")
    closed = bars[bars["open_time"] + bar_ms <= now_ms]
    live = bars[bars["open_time"] + bar_ms > now_ms]
    need = max(vol_lookback, level_bars, cum_bars) + 2
    if len(closed) < need or live.empty:
        return None

    op = closed["open"].astype("float64").to_numpy()
    cl = closed["close"].astype("float64").to_numpy()
    hi = closed["high"].astype("float64").to_numpy()
    vol = closed["volume"].astype("float64").to_numpy()
    buy = (closed["buy_vol"].astype("float64").to_numpy()
           if "buy_vol" in closed.columns else np.zeros_like(vol))
    sell = (closed["sell_vol"].astype("float64").to_numpy()
            if "sell_vol" in closed.columns else np.zeros_like(vol))
    max_trade = (closed["max_trade"].astype("float64").to_numpy()
                 if "max_trade" in closed.columns else np.zeros_like(vol))

    # 突破位 = 最近 60 秒 5s 最高价；最后一根已收盘 5s 收在它上方，且当前 5s 仍没跌回去
    level = float(hi[-(level_bars + 1):-1].max())
    if float(cl[-1]) <= level or float(cl[-1]) <= float(op[-1]):
        return None
    price = float(live.iloc[-1]["close"])
    if price < level:
        return None

    ret = float(cl[-1] / cl[-2] - 1.0)
    cum = float(cl[-1] / cl[-1 - cum_bars] - 1.0)
    if ret < min_ret:
        if cum < cum_ret:
            return None
        # 累计达标但最后一根已经横住：这是前面拉完的过期突破（SAPIEN 那笔最后一根只涨 0.06%）
        if ret < float(conf.get("cum_last_ret_pct") or min_ret * 0.5):
            return None

    base_vol = float(np.median(vol[-(vol_lookback + 1):-1]))
    ratio = float(vol[-1] / base_vol) if base_vol > 0 else 0.0
    if ratio < vol_ratio:
        return None

    # 成交结构只看最近两根已收盘 5s：主动买占比、单笔最大成交占比
    w_buy = float(buy[-2:].sum())
    w_sell = float(sell[-2:].sum())
    total = w_buy + w_sell
    if total <= 0:
        return None
    share = w_buy / total
    if share < buy_min:
        return None
    trade_share = float(max_trade[-2:].max()) / total
    if trade_share > trade_cap:
        return None

    # 1m 结构门槛：急拉不再单独由 5s 噪声决定，必须同时是「已经确认的 1m 突破」
    if bool(conf.get("one_m_filter", True)) and frame_1m is not None and not frame_1m.empty:
        minutes = closed_bars(frame_1m, MINUTE_MS, now_ms)
        sb = max(int(conf.get("one_m_structure_bars") or 3), 2)
        bb = max(int(conf.get("one_m_breakout_bars") or 5), 1)
        if len(minutes) < max(8, sb + 2, bb + 2):
            return None
        mc = minutes["close"].astype("float64").to_numpy()
        ml = minutes["low"].astype("float64").to_numpy()
        mh = minutes["high"].astype("float64").to_numpy()
        if float(mc[-1]) < float(mc[-5:].mean()) * 0.995:
            return None
        for i in range(1, sb):
            if not (ml[-sb + i] > ml[-sb + i - 1] and mc[-sb + i] > mc[-sb + i - 1]):
                return None
        prev_high = float(mh[-(bb + 1):-1].max())
        if float(mc[-1]) <= prev_high:
            return None
        cur = frame_1m[frame_1m["open_time"].astype("int64") + MINUTE_MS > now_ms]
        if cur.empty:
            return None
        cur_close = float(cur.sort_values("open_time").iloc[-1]["close"])
        if cur_close / float(mc[-1]) - 1.0 < float(conf.get("one_m_ret_pct") or 0.01):
            return None

    return {
        "ret_5s": round(ret, 6),
        "cum_ret_5s": round(cum, 6),
        "vol_ratio": round(ratio, 3),
        "buy_share": round(share, 4),
        "max_trade_share": round(trade_share, 4),
        "level": round(level, 8),
        "close": price,
        "bar_open_ms": int(closed["open_time"].iloc[-1]),
        "fast": True,
    }


def evaluate_range(
    frame: pd.DataFrame,
    cfg: dict[str, Any],
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """横盘区间波段：箱体下沿做多，目标箱体上部。

    只做「已经来回走过几趟」的箱体：宽度在阈值内、上下沿各至少触碰 N 次、
    现价落在区间底部、且没有跌破下沿（破位不接刀）。
    """
    conf = cfg.get("range") or {}
    if not bool(conf.get("enabled", False)):
        return None
    if frame is None or frame.empty:
        return None
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)

    lookback = max(int(conf.get("lookback_min") or 60), 5)
    min_w = float(conf.get("min_width_pct") or 0.022)
    max_w = float(conf.get("max_width_pct") or 0.12)
    touch = float(conf.get("touch_pct") or 0.003)
    min_touch = int(conf.get("min_touches") or 2)
    zone = float(conf.get("entry_zone") or 0.15)
    stop_buf = float(conf.get("stop_buffer_pct") or 0.006)
    tp_frac = float(conf.get("tp_frac") or 0.85)

    bars = frame.copy()
    bars["open_time"] = bars["open_time"].astype("int64")
    closed = bars[bars["open_time"] + MINUTE_MS <= now_ms]
    live = bars[bars["open_time"] + MINUTE_MS > now_ms]
    if len(closed) < lookback:
        return None

    part = closed.tail(lookback)
    hi = float(part["high"].astype("float64").max())
    lo = float(part["low"].astype("float64").min())
    if lo <= 0 or hi <= lo:
        return None
    width = hi / lo - 1.0
    if width < min_w or width > max_w:
        return None

    price = float(live.iloc[-1]["close"]) if not live.empty else float(closed.iloc[-1]["close"])
    if price < lo:  # 已经跌破箱体：这是破位，不是波段
        return None
    pos = (price - lo) / (hi - lo)
    if pos > zone:
        return None

    lows = part["low"].astype("float64").to_numpy()
    highs = part["high"].astype("float64").to_numpy()
    touch_lo = int((lows <= lo * (1 + touch)).sum())
    touch_hi = int((highs >= hi * (1 - touch)).sum())
    if touch_lo < min_touch or touch_hi < min_touch:
        return None

    # 下沿必须是「来回踩过的地板」，不是下跌途中不断刷新的新低：
    # 60 分钟窗口切成前后两段，两段都要踩到下沿，且后段最低点不能明显低于前段。
    half = len(lows) // 2
    if half < 2:
        return None
    if bool(conf.get("require_flat_floor", True)):
        first_low = float(lows[:half].min())
        second_low = float(lows[half:].min())
        if int((lows[:half] <= lo * (1 + touch)).sum()) < 1:
            return None
        if int((lows[half:] <= lo * (1 + touch)).sum()) < 1:
            return None
        if second_low < first_low * (1 - touch):
            return None
    # 上沿同理：后半段高点不能低于前半段——下沿平、上沿一路下移是下降三角，不做多
    if bool(conf.get("require_flat_ceiling", True)):
        first_high = float(highs[:half].max())
        second_high = float(highs[half:].max())
        if int((highs[:half] >= hi * (1 - touch)).sum()) < 1:
            return None
        if int((highs[half:] >= hi * (1 - touch)).sum()) < 1:
            return None
        if second_high < first_high * (1 - touch):
            return None

    # 止跌确认：最近一根已收盘 1m 必须收阳并站上 5 根均线，不在下跌途中接刀
    if bool(conf.get("confirm_1m", True)):
        last = closed.iloc[-1]
        if float(last["close"]) <= float(last["open"]):
            return None
        ma5 = float(closed["close"].astype("float64").to_numpy()[-5:].mean())
        if float(last["close"]) < ma5:
            return None

    bar_open = int(live.iloc[-1]["open_time"]) if not live.empty else int(closed.iloc[-1]["open_time"])
    return {
        "close": price,
        "low": lo,
        "high": hi,
        "width": round(width, 6),
        "pos": round(pos, 4),
        "touch_lo": touch_lo,
        "touch_hi": touch_hi,
        "sl": round(lo * (1 - stop_buf), 8),
        "tp": round(lo + tp_frac * (hi - lo), 8),
        "bar_open_ms": bar_open,
        "forming": not live.empty,
        "range": True,
    }


def evaluate_ambush(
    bars_d1: pd.DataFrame,
    bars_h1: pd.DataFrame,
    frame_1m: pd.DataFrame,
    cfg: dict[str, Any],
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """埋伏：日线定方向、1h 定结构、1m 收阳作扳机，等回踩不追突破。

    三层全部满足才返回信号，任何一层不齐都返回 None——埋伏本来就允许一直空仓：
    - 日线：最近一根已收盘日 K 收在日线 MA20 上方（大方向向上）；
    - 1h：MA20 相比 slope_bars 小时前在上行，现价回踩到 MA20 上下窄带内，
      且没有跌破最近 swing_lookback_h 根 1h 的最低点（结构还在）；
    - 1m：最近一根已收盘 1m 收阳，并站回最近 5 根 1m 收盘均线上方。

    纯函数：只吃 K 线，不请求、不写盘，便于用合成数据做前视偏差测试。
    """
    conf = cfg.get("ambush") or {}
    if not bool(conf.get("enabled", True)):
        return None
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    ma_period = max(int(conf.get("ma_period") or 20), 5)
    slope = max(int(conf.get("slope_bars") or 6), 1)
    below = float(conf.get("pullback_below_pct") or 0.03)
    above = float(conf.get("pullback_above_pct") or 0.01)
    lookback_h = max(int(conf.get("swing_lookback_h") or 24), 6)
    stop_buf = float(conf.get("stop_buffer_pct") or 0.005)
    max_sl = float(conf.get("max_sl_pct") or 0.08)

    days = closed_bars(bars_d1, DAY_MS, now_ms)
    if len(days) < ma_period + 1:
        return None
    day_close = days["close"].astype("float64").to_numpy()
    day_ma = float(day_close[-ma_period:].mean())
    if day_close[-1] <= day_ma:
        return None

    hours = closed_bars(bars_h1, HOUR_MS, now_ms)
    if len(hours) < ma_period + slope + 1:
        return None
    hour_close = hours["close"].astype("float64").to_numpy()
    hour_ma = float(hour_close[-ma_period:].mean())
    hour_ma_prev = float(hour_close[-(ma_period + slope):-slope].mean())
    if hour_ma <= hour_ma_prev:
        return None

    if frame_1m is None or frame_1m.empty:
        return None
    bars = frame_1m.copy()
    bars["open_time"] = bars["open_time"].astype("int64")
    bars = bars.sort_values("open_time")
    price = float(bars["close"].iloc[-1])
    if price <= 0:
        return None
    if price < hour_ma * (1 - below) or price > hour_ma * (1 + above):
        return None

    swing_low = float(hours["low"].astype("float64").to_numpy()[-lookback_h:].min())
    if swing_low <= 0 or price <= swing_low:
        return None
    sl = swing_low * (1 - stop_buf)
    sl_pct = (price - sl) / price
    if sl_pct <= 0 or sl_pct > max_sl:
        return None

    closed = bars[bars["open_time"] + MINUTE_MS <= now_ms]
    if len(closed) < 6:
        return None
    last = closed.iloc[-1]
    if float(last["close"]) <= float(last["open"]):
        return None
    ma5 = float(closed["close"].astype("float64").to_numpy()[-5:].mean())
    if float(last["close"]) < ma5:
        return None
    return {
        "close": price,
        "day_ma": round(day_ma, 8),
        "hour_ma": round(hour_ma, 8),
        "swing_low": round(swing_low, 8),
        "sl": round(sl, 8),
        "sl_pct": round(sl_pct, 6),
        "bar_open_ms": int(last["open_time"]),
        "forming": False,
        "ambush": True,
    }


def slip_rejected(sig_close: float, price: float, cfg: dict[str, Any]) -> float | None:
    """入场滑点闸：现价相对信号收盘价跌超阈值就放弃；返回滑点比例（小数）。

    返回 None 表示放行；返回负数表示被拒。
    """
    if sig_close <= 0 or price <= 0:
        return None
    slip = price / sig_close - 1.0
    limit = float((cfg.get("entry") or {}).get("max_slip_pct") or 0.005)
    if slip < -abs(limit):
        return slip
    return None


def impulse_rejected(ret: float, sl_pct: float, cfg: dict[str, Any]) -> float | None:
    """冲击/止损比闸：1m 涨幅 ÷ 止损宽度 太小就不做。

    TAIKO 那种 1m +1.6% 配 3.7% 止损（比值 0.43）撑不起风险；
    ICNT 那种 +3.9% 配 1.3% 止损（比值 2.96）才值得开。
    返回比值；低于阈值时返回负数（被拒），阈值为 0 时放行。
    """
    if sl_pct <= 0:
        return None
    ratio = ret / sl_pct
    limit = float((cfg.get("entry") or {}).get("min_impulse_ratio") or 0)
    if limit > 0 and ratio < limit:
        return -ratio
    return ratio


def atr(frame: pd.DataFrame, period: int, step_ms: int, now_ms: int) -> float | None:
    """已收盘 K 线的 ATR（真实波幅均值），不足 period+1 根返回 None。"""
    bars = closed_bars(frame, step_ms, now_ms)
    if len(bars) < period + 1:
        return None
    high = bars["high"].astype("float64").to_numpy()
    low = bars["low"].astype("float64").to_numpy()
    close = bars["close"].astype("float64").to_numpy()
    prev = close[:-1]
    tr = np.maximum(high[1:] - low[1:], np.maximum(np.abs(high[1:] - prev), np.abs(low[1:] - prev)))
    if len(tr) < period:
        return None
    value = float(tr[-period:].mean())
    return value if value > 0 else None


def context_10m(frame: pd.DataFrame, cfg: dict[str, Any], now_ms: int | None = None) -> dict[str, Any] | None:
    """10 分钟结构闸门：涨幅、量能、是否站在 10m VWAP 上方。

    币安没有 10m 周期，这里用 1m 已收盘 K 线聚合：最近 10 根为窗口，
    再往前 vol_lookback 根作为量能基准。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    conf = (cfg.get("trigger") or {}).get("context_10m") or {}
    window = max(int(conf.get("window") or 10), 2)
    lookback = max(int(conf.get("vol_lookback") or 20), 2)
    min_ret = float(conf.get("min_ret_pct") or 0.01)
    min_ratio = float(conf.get("vol_ratio") or 1.5)

    bars = closed_bars(frame, MINUTE_MS, now_ms)
    if len(bars) < window + lookback + 1:
        return None
    close = bars["close"].astype("float64").to_numpy()
    volume = bars["volume"].astype("float64").to_numpy()

    ret = float(close[-1] / close[-1 - window] - 1.0)
    vol_now = float(volume[-window:].sum())
    base_vol = float(volume[-(window + lookback):-window].mean()) * window
    ratio = vol_now / base_vol if base_vol > 0 else 0.0
    vwap = float((close[-window:] * volume[-window:]).sum() / vol_now) if vol_now > 0 else float(close[-1])
    above = float(close[-1]) >= vwap
    return {
        "ret_10m": round(ret, 6),
        "vol_ratio_10m": round(ratio, 3),
        "vwap_10m": vwap,
        "ok": bool(ret >= min_ret and ratio >= min_ratio and above),
    }


def fail_exit(
    entry: float,
    mark: float,
    unit_r: float,
    frame: pd.DataFrame,
    cfg: dict[str, Any],
    now_ms: int | None = None,
    fail_dist: float | None = None,
) -> bool:
    """0.3R 失效判定：标记价跌破失效线，且最近一根已收盘 1m 收阴。

    fail_dist 可由调用方传入更近的「3% 权益亏损」距离；不传则按 fail_r×1R。
    只认已收盘 K 线，插针不触发（agents.md §5.2）；纯函数便于用合成数据验证。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    fail_r = float((cfg.get("risk") or {}).get("fail_r") or 0.3)
    line = entry - (float(fail_dist) if fail_dist and fail_dist > 0 else fail_r * unit_r)
    if unit_r <= 0 or mark > line:
        return False
    bars = closed_bars(frame, MINUTE_MS, now_ms)
    if bars.empty:
        return False
    last = bars.iloc[-1]
    return float(last["close"]) < float(last["open"])


# ---------------------------------------------------------------- 开仓 / 平仓


def _why_text(kind: str, sig: dict[str, Any], cfg: dict[str, Any]) -> str:
    """把「为什么开这一笔」写成人话，跟信号一起落盘，大屏明细直接展示。"""
    if kind == "range":
        return (
            f"箱体 {sig['low']:.8g}–{sig['high']:.8g}（宽 {float(sig['width']) * 100:.2f}%），"
            f"现价落在箱体底部 {float(sig['pos']) * 100:.0f}% 分位，"
            f"下沿触碰 {int(sig['touch_lo'])} 次 / 上沿 {int(sig['touch_hi'])} 次，"
            f"上下沿前后两段都被踩过且没有下移，最近一根 1m 收阳站上 5 根均线；"
            f"止损 = 箱体下沿再低 {float((cfg.get('range') or {}).get('stop_buffer_pct') or 0.006) * 100:.1f}%，"
            f"目标 = 下沿 + {float((cfg.get('range') or {}).get('tp_frac') or 0.85) * 100:.0f}% 高度。"
        )
    if kind == "ambush":
        return (
            f"日线收在 MA20 上方（现价 {sig['close']:.8g} > {sig['day_ma']:.8g}），"
            f"1h MA20 上行且现价回踩到 {sig['hour_ma']:.8g} 附近"
            f"（{(sig['close'] / sig['hour_ma'] - 1) * 100:+.2f}%），"
            f"未破 24 根 1h 低点 {sig['swing_low']:.8g}；1m 收阳并站上 5 根均线作扳机。"
        )
    if kind == "fast":
        conf = cfg.get("fast") or {}
        return (
            f"5s 涨 {float(sig['ret_5s']) * 100:+.2f}%"
            f"（3 根累计 {float(sig['cum_ret_5s']) * 100:+.2f}%）、"
            f"量比 {float(sig['vol_ratio']):.1f}×，"
            f"收盘 {sig['close']:.8g} 站上前 {int(conf.get('level_bars') or 12)} 根 5s 最高 "
            f"{sig['level']:.8g}；主动买占比 {float(sig['buy_share']) * 100:.0f}%、"
            f"单笔最大仅占 {float(sig['max_trade_share']) * 100:.0f}%；突破后 5s 没跌回才进。"
        )
    trig = cfg.get("trigger") or {}
    return (
        f"最近 1m 涨 {float(sig['ret']) * 100:+.2f}%、量比 {float(sig['vol_ratio']):.1f}×，"
        f"收盘 {sig['close']:.8g} 高于前 {int(trig.get('breakout_lookback') or 5)} 根最高 "
        f"{sig['prior_high']:.8g}；最近 {int(trig.get('structure_bars') or 3)} 根 1m 低点与收盘都在抬高；"
        f"止损 = 1.5×5m ATR，不设固定止盈。"
    )


def _notional_and_levels(
    snap: dict[str, Any],
    price: float,
    atr_value: float,
    cfg: dict[str, Any],
    sl_price: float | None = None,
    tp_price: float | None = None,
    fixed_margin_pct: float | None = None,
    leverage: int | None = None,
) -> dict[str, Any]:
    """由「风险预算 ÷ 止损宽度」反推名义，再按杠杆算保证金。

    区间波段会传入箱体下沿作止损、箱体上部作目标，此时不再用 ATR 定止损。
    埋伏走固定保证金口径：margin = 权益 × fixed_margin_pct，杠杆单独给。
    """
    risk = cfg.get("risk") or {}
    if sl_price is not None and 0 < sl_price < price:
        sl_pct = (price - sl_price) / price
    else:
        sl_pct = float(risk.get("sl_atr_mult") or 1.5) * atr_value / price
    sl_pct = min(max(sl_pct, float(risk.get("min_sl_pct") or 0.005)),
                 float(risk.get("max_sl_pct") or 0.05))
    equity = float(snap.get("equity_usdt") or 0)
    available = float(snap.get("available_margin_usdt") or 0)
    lev_cap = max(int(risk.get("leverage") or 8), 1)
    if fixed_margin_pct:
        lev = max(int(leverage or lev_cap), 1)
        margin = min(equity * float(fixed_margin_pct), available)
        notional = margin * lev
    else:
        # 杠杆上限取「强平距离 ≥ 2R」与配置封顶的较小值：止损越宽，允许的杠杆越低
        lev = max(1, min(lev_cap, int(1.0 / (2.0 * sl_pct)))) if sl_pct > 0 else 1
        risk_budget = equity * float(risk.get("risk_per_trade_pct") or 0.02)
        notional = risk_budget / sl_pct if sl_pct > 0 else 0.0
        margin_cap = equity * float(risk.get("margin_cap_pct") or 0.45)
        notional = min(notional, margin_cap * lev, available * lev)
    tp_r = float(risk.get("tp_r") if risk.get("tp_r") is not None else 0.0)
    if tp_price is not None and tp_price > price:
        take = round(float(tp_price), 8)
    elif tp_r > 0:
        take = round(price * (1 + tp_r * sl_pct), 8)
    else:
        take = None
    return {
        "sl_pct": round(sl_pct, 6),
        "notional": round(notional, 4),
        "margin": round(notional / lev, 4),
        "leverage": lev,
        "sl_price": round(price * (1 - sl_pct), 8),
        "tp_price": take,
    }


def _open(
    client: BinanceFuturesClient,
    cfg: dict[str, Any],
    symbol: str,
    sig: dict[str, Any],
    now_ms: int,
    notice: Callable[..., None] | None,
    kind: str = "breakout",
    max_positions: int | None = None,
    fixed_margin_pct: float | None = None,
    leverage: int | None = None,
) -> dict[str, Any]:
    """按当前盘口开一笔多单。

    kind=range 用箱体下沿止损、箱体上部当目标；kind=ambush 用 24 根 1h 低点止损，
    并按 fixed_margin_pct 固定保证金（10% 权益），不按风险预算反推。
    """
    snap = LEDGER.snapshot(client)
    risk = cfg.get("risk") or {}
    cap = int(max_positions if max_positions is not None else (risk.get("max_positions") or 2))
    if len(snap.get("positions") or []) >= cap:
        return {"decision": "SKIP", "reason": "已满仓"}

    price = float(client.mark_price(symbol))
    if price <= 0:
        return {"decision": "SKIP", "reason": "标记价无效"}
    # 信号确认到下单之间价格已经回抽太多：这一笔不追，等下一次触发
    slip = slip_rejected(float(sig.get("close") or 0), price, cfg)
    if slip is not None:
        return {"decision": "SKIP", "reason": f"回抽滑点 {slip * 100:.2f}%"}

    structured = kind in ("range", "ambush")
    sl_override = float(sig["sl"]) if structured and sig.get("sl") else None
    tp_override = float(sig["tp"]) if kind == "range" and sig.get("tp") else None
    atr_value = 0.0
    if sl_override is None:
        bars = client.fetch_latest_klines(
            symbol, "5m", limit=int(risk.get("atr_period") or 14) + 40,
        )
        atr_value = atr(bars, int(risk.get("atr_period") or 14), FIVE_MIN_MS, now_ms)
        if atr_value is None:
            return {"decision": "SKIP", "reason": "5m ATR 不足，无法定止损"}

    plan = _notional_and_levels(
        snap, price, atr_value, cfg, sl_price=sl_override, tp_price=tp_override,
        fixed_margin_pct=fixed_margin_pct, leverage=leverage,
    )
    if kind == "breakout":
        imp = impulse_rejected(float(sig.get("ret") or 0), float(plan["sl_pct"]), cfg)
        if imp is not None and imp < 0:
            limit = float((cfg.get("entry") or {}).get("min_impulse_ratio") or 0)
            return {"decision": "SKIP", "reason": f"冲击/止损 {abs(imp):.2f} < {limit:g}"}
    if plan["notional"] < MIN_ORDER_NOTIONAL:
        return {"decision": "SKIP", "reason": f"名义 {plan['notional']:.2f} < 最小 {MIN_ORDER_NOTIONAL:.0f}"}
    qty = plan["notional"] / price
    if qty <= 0:
        return {"decision": "SKIP", "reason": "手数为 0"}

    reason = {"range": "ALT_RANGE", "ambush": "ALT_AMBUSH", "fast": "ALT_FAST"}.get(kind, "ALT_BREAKOUT")
    try:
        fill = LEDGER.place_order(
            client,
            symbol,
            "BUY",
            round(qty, 8),
            tp_price=plan["tp_price"],
            sl_price=plan["sl_price"],
            leverage=float(plan["leverage"]),
            reason=reason,
            base_qty=round(qty, 8),
            base_sl=plan["sl_price"],
        )
    except TradeRejected as exc:
        return {"decision": "SKIP", "reason": f"账本拒单：{exc}"}

    if notice is not None:
        common = [
            ("标的", symbol.replace("USDT", "")),
            ("方向", "做多"),
            ("24h 涨幅", f"{sig.get('change_pct', 0):+.2f}%"),
            ("成交价", f"{fill['price']:.8g}"),
            ("保证金", f"{plan['margin']:.2f} USDT × {plan['leverage']}x"),
            ("止损", f"{plan['sl_price']:.8g}"),
            (
                "止盈",
                "不设 · 峰值回撤离场" if not plan["tp_price"] else f"{plan['tp_price']:.8g}",
            ),
        ]
        if kind == "range":
            head = [
                ("区间", f"{sig['low']:.8g} – {sig['high']:.8g}"),
                ("区间宽度", f"{sig['width'] * 100:.2f}%"),
                ("入场分位", f"{sig['pos'] * 100:.0f}%"),
                ("触碰", f"下沿 {sig['touch_lo']} / 上沿 {sig['touch_hi']}"),
            ]
            rng = cfg.get("range") or {}
            note = (
                f"箱体下沿做多｜目标 = 下沿 + {float(rng.get('tp_frac') or 0.85) * 100:.0f}% 区间高度｜"
                f"最长 {int(rng.get('time_stop_min') or 1440) // 60} 小时｜"
                f"跌破下沿 {float(rng.get('stop_buffer_pct') or 0.006) * 100:.1f}% 止损"
            )
        elif kind == "ambush":
            head = [
                ("日线 MA20", f"{sig['day_ma']:.8g}"),
                ("1h MA20", f"{sig['hour_ma']:.8g}"),
                ("1h 结构低点", f"{sig['swing_low']:.8g}"),
                ("回踩幅度", f"{(price / sig['hour_ma'] - 1) * 100:+.2f}%"),
            ]
            note = (
                f"埋伏：日线向上 + 1h MA20 上行 + 回踩 1m 收阳｜"
                f"止损 {plan['sl_pct'] * 100:.2f}%（24 根 1h 低点再低 0.5%）｜"
                f"跌破开仓价 {float(risk.get('fail_r') or 0.3):g}R 且 1m 收阴立即离场｜"
                f"峰值回撤 {float(risk.get('trail_r') or 0.7):g}R 离场｜"
                f"{int((cfg.get('ambush') or {}).get('time_stop_min') or 240)} 分钟未走起来撤"
            )
        elif kind == "fast":
            head = [
                ("5s 涨幅", f"{sig['ret_5s'] * 100:+.2f}% / 3 根 {sig['cum_ret_5s'] * 100:+.2f}%"),
                ("主动买", f"{sig['buy_share'] * 100:.0f}%"),
                ("单笔最大", f"{sig['max_trade_share'] * 100:.0f}%"),
                ("突破位", f"{sig['level']:.8g}"),
            ]
            note = (
                f"5s 快速通道：放量 + 主动买占优 + 单笔不集中 + 站稳一根 5s｜"
                f"{int((cfg.get('fast') or {}).get('hold_check_s') or 15)} 秒内跌回突破位立即撤｜"
                f"跌破开仓价 {float(risk.get('fail_r') or 0.3):g}R 且 1m 收阴离场｜"
                f"峰值回撤 {float(risk.get('trail_r') or 0.7):g}R 离场"
            )
        else:
            head = [
                ("触发涨幅", f"{sig['ret'] * 100:+.2f}% / 1m"),
                ("量比", f"{sig['vol_ratio']:.1f}×"),
            ]
            note = (
                f"止损 {plan['sl_pct'] * 100:.2f}%（1.5×5m ATR）｜"
                f"跌破开仓价 {float(risk.get('fail_r') or 0.3):g}R 且 1m 收阴立即离场｜"
                f"+{float(risk.get('be_r') or 1):g}R 移保本，"
                f"峰值回撤 {float(risk.get('trail_r') or 0.7):g}R 离场"
            )
        title = {"range": "山寨区间", "ambush": "山寨埋伏", "fast": "山寨急拉"}.get(kind, "山寨异动")
        try:
            notice(f"{title} · 开仓 · {symbol}", template="green", fields=head + common, note=note)
        except Exception:
            pass  # 通知失败不能把已成交的仓位当成 SKIP
    return {"decision": "OPEN", "reason": "", "kind": kind, **plan, "fill": fill}


def _close(
    client: BinanceFuturesClient,
    symbol: str,
    qty: float,
    reason: str,
    notice: Callable[..., None] | None,
) -> dict[str, Any]:
    position = LEDGER.load()["positions"].get(symbol) or {}
    entry = float(position.get("entry_price") or 0)
    out = LEDGER.place_order(
        client, symbol, "SELL" if qty > 0 else "BUY", abs(qty), reason=reason,
    )
    if notice is not None:
        pnl = float(out.get("realized_pnl_usdt") or 0)
        reason_cn = {
            "SL": "止损",
            "TP": "止盈",
            "TIME": "时间止损",
            "FAIL03R": "0.3R 失效",
            "STALL": "无波动离场",
            "FAKE": "诱多回撤",
            "UNHOLD": "突破失守",
        }.get(reason, reason)
        notice(
            f"山寨异动 · 平仓 · {symbol}",
            template="green" if pnl >= 0 else "red",
            fields=[
                ("标的", symbol.replace("USDT", "")),
                ("原因", reason_cn),
                ("开仓价", f"{entry:.8g}"),
                ("平仓价", f"{float(out.get('price') or 0):.8g}"),
                ("已实现", f"{pnl:+.4f} USDT"),
                ("手续费", f"{float(out.get('fee_usdt') or 0):.4f} USDT"),
            ],
            note="无冷却：同一根 1m 内不重复进，下一根出现新触发可再进",
        )
    return out


def _manage(
    client: BinanceFuturesClient,
    cfg: dict[str, Any],
    now_ms: int,
    result: dict[str, Any],
    notice: Callable[..., None] | None,
) -> bool:
    """持仓收尾：失效线 / 止损 / 回撤止盈 / 保本移损 / 时间止损；返回本拍是否高活跃。"""
    risk = cfg.get("risk") or {}
    snap = LEDGER.snapshot(client)
    marks = snap.get("marks") or {}
    positions = LEDGER.load().get("positions") or {}
    state = _load_state()

    move_thr = float(cfg.get("active_move_pct") or 0.003)
    active = False
    for symbol, price in marks.items():
        prev = _LAST_MARKS.get(symbol)
        if prev and float(prev) > 0 and abs(float(price) / float(prev) - 1) >= move_thr:
            active = True
        _LAST_MARKS[symbol] = float(price)
    for symbol in list(_LAST_MARKS):
        if symbol not in positions:
            _LAST_MARKS.pop(symbol, None)

    tp_r = float(risk.get("tp_r") if risk.get("tp_r") is not None else 0.0)
    equity = float(snap.get("equity_usdt") or 0)
    max_loss_pct = float(risk.get("max_loss_pct") or 0.03)
    for symbol, pos in positions.items():
        qty = float(pos.get("qty") or 0)
        if qty == 0:
            continue
        entry = float(pos.get("entry_price") or 0)
        mark = float(marks.get(symbol) or entry)
        if entry <= 0 or mark <= 0:
            continue
        base_sl = float(pos.get("base_sl") or pos.get("sl_price") or 0)
        if base_sl <= 0:
            continue
        unit_r = abs(entry - base_sl)
        if unit_r <= 0:
            continue
        if qty < 0:  # 本套只做多；出现空头说明账本被别处写过，不动它
            continue

        peak = max(float(state["peak"].get(symbol) or entry), mark)
        state["peak"][symbol] = peak
        stop = float(pos.get("sl_price") or base_sl)
        # 单笔最大亏损封顶：0.3R 太远时（宽箱体 / 8x 名义）按权益 3% 折算成价格距离
        qty_abs = abs(qty)
        cap_dist = (equity * max_loss_pct / qty_abs) if equity > 0 and qty_abs > 0 else 0.0
        if cap_dist > 0:
            stop = max(stop, entry - cap_dist)
        # 区间单在账本里带目标价；异动单不设固定止盈，靠峰值回撤
        if tp_r > 0:
            tp = entry + tp_r * unit_r
        else:
            tp = float(pos["tp_price"]) if pos.get("tp_price") else None
        be = entry + float(risk.get("be_r") or 1.0) * unit_r
        held_min = (now_ms - int(pos.get("opened_ms") or now_ms)) / MINUTE_MS
        fail_dist = float(risk.get("fail_r") or 0.3) * unit_r
        if cap_dist > 0:
            fail_dist = min(fail_dist, cap_dist)
        fail_line = entry - fail_dist
        kind = str(state["kinds"].get(symbol) or "breakout")
        amb = cfg.get("ambush") or {}
        if kind == "range":
            stop_min = float((cfg.get("range") or {}).get("time_stop_min") or 20)
        elif kind == "ambush":
            stop_min = float(amb.get("time_stop_min") or 240)
        else:
            stop_min = float(risk.get("time_stop_min") or 60)
        stall_min = float(amb.get("stall_min") or 60) if kind == "ambush" else float(risk.get("stall_min") or 5)
        held_sec = (now_ms - int(pos.get("opened_ms") or now_ms)) / 1000.0

        reason = ""
        # 急拉单的诱多闸：入场后 hold_check_s 内跌回突破位下方，说明那根 5s 是假突破，立刻撤
        if kind == "fast" and held_sec <= float((cfg.get("fast") or {}).get("hold_check_s") or 15):
            fast_level = float((state.get("fast_levels") or {}).get(symbol) or 0)
            if fast_level > 0 and mark < fast_level:
                reason = "FAKE"
        # 突破单的站稳闸：入场后 20 秒内跌回突破位（前 N 根高点）下方 → 突破失守，立即撤
        if (
            not reason
            and kind == "breakout"
            and held_sec <= float((cfg.get("entry") or {}).get("hold_check_s") or 20)
        ):
            break_level = float((state.get("break_levels") or {}).get(symbol) or 0)
            if break_level > 0 and mark < break_level:
                reason = "UNHOLD"
        # 失效线优先：跌破开仓价 −0.3R 且最近一根已收盘 1m 收阴，说明拉升结构没了。
        # 只在真的跌到线下方才取 1m K 线，避免每拍都多打一次请求。
        if bool(risk.get("fail_enabled", True)) and not reason and mark <= fail_line:
            bars1 = None
            try:
                bars1 = client.fetch_latest_klines(symbol, "1m", limit=5)
            except Exception as exc:
                result["errors"].append(f"{symbol} 取 1m 确认失败：{type(exc).__name__}: {exc}")
            if bars1 is not None and fail_exit(entry, mark, unit_r, bars1, cfg, now_ms, fail_dist=fail_dist):
                reason = "FAIL03R"
        if not reason:
            if mark <= stop:
                reason = "SL"
            elif tp is not None and mark >= tp:
                reason = "TP"
            elif (
                bool(risk.get("stall_enabled", True))
                and held_min >= stall_min
                and peak < entry + float(risk.get("stall_r") or 0.3) * unit_r
            ):
                # 进场后一直磨：时间成本比这点浮亏更贵，换下一个机会
                reason = "STALL"
            elif held_min >= stop_min:
                # 长线模式：时间止损就是 24 小时硬上限，到点无论盈亏都走
                reason = "TIME"

        if reason:
            try:
                out = _close(client, symbol, qty, reason, notice)
                # 冷却与峰值写在 _manage 的同一份 state 里，避免 _close 的落盘被末尾覆盖
                state["cooldown"][symbol] = now_ms
                state["peak"].pop(symbol, None)
                state["kinds"].pop(symbol, None)
                state["notes"].pop(symbol, None)
                state["fast_levels"].pop(symbol, None)
                state["break_levels"].pop(symbol, None)
                # 平仓后清掉同一根 bar 的去重：同一个 1m 里如果再次满足突破条件，允许重新进
                _SEEN_BAR.pop(symbol, None)
                result["exits"].append({"symbol": symbol, "reason": reason, "fill": out})
            except Exception as exc:  # 单标的失败不拖垮其余
                result["errors"].append(f"{symbol} 平仓失败：{type(exc).__name__}: {exc}")
            continue

        # 保本后跟踪：只在峰值已经走过 +1R 时启动，且只往上抬
        if peak >= be:
            trail = peak - float(risk.get("trail_r") or 0.7) * unit_r
            new_stop = max(stop, trail)
            if new_stop > stop * (1 + 1e-6):
                try:
                    LEDGER.set_protective(symbol, sl_price=round(new_stop, 8))
                except Exception as exc:
                    result["errors"].append(f"{symbol} 移损失败：{type(exc).__name__}: {exc}")

    _save_state(state)
    return active


# ---------------------------------------------------------------- 埋伏


_AMB_TS: dict[str, float] = {"ts": 0.0}


def _ambush_scan(
    client: BinanceFuturesClient,
    cfg: dict[str, Any],
    now_ms: int,
    result: dict[str, Any],
    notice: Callable[..., None] | None,
    feed: Any = None,
) -> None:
    """埋伏扫描：默认 5 分钟一拍，独立于 1 秒的突破/区间扫描。

    候选池仍是 24h 涨幅榜前 50；日线/1h 条件不齐就直接空仓，
    不为了开仓去放宽结构。埋伏最多 1 笔，占总仓位上限之外的第 3 个槽。
    """
    conf = cfg.get("ambush") or {}
    if not bool(conf.get("enabled", True)):
        return
    every_ms = max(float(conf.get("scan_s") or 300), 30.0) * 1000
    if now_ms - float(_AMB_TS["ts"]) < every_ms:
        return
    _AMB_TS["ts"] = now_ms

    risk = cfg.get("risk") or {}
    max_amb = int(conf.get("max_positions") or 1)
    state = _load_state()
    kinds = dict(state.get("kinds") or {})
    snap = LEDGER.snapshot(client)
    held = {str(p.get("symbol")) for p in (snap.get("positions") or [])}
    total_cap = int(risk.get("max_positions") or 2) + max_amb
    info: dict[str, Any] = {"scanned": 0, "triggers": 0, "entries": 0}
    result["ambush"] = info
    if len([s for s in held if kinds.get(s) == "ambush"]) >= max_amb:
        info["skipped"] = "埋伏已持仓"
        return
    if len(held) >= total_cap:
        info["skipped"] = "已满仓"
        return

    try:
        rows = universe(client, cfg)
    except Exception as exc:
        result["errors"].append(f"埋伏取榜单失败：{type(exc).__name__}: {exc}")
        return
    symbols = [str(r["symbol"]) for r in rows if str(r["symbol"]) not in held]
    if not symbols:
        return

    ma_period = int(conf.get("ma_period") or 20)
    d1_limit = max(ma_period + 10, 30)
    h1_limit = max(int(conf.get("h1_limit") or 120), ma_period + 10)
    d1: dict[str, pd.DataFrame] = {}
    h1: dict[str, pd.DataFrame] = {}
    m1: dict[str, pd.DataFrame] = {}
    rest_1m = feed is None or not feed.ready()
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs: dict[tuple[str, str], Any] = {}
        for sym in symbols:
            jobs[(sym, "1d")] = pool.submit(client.fetch_latest_klines, sym, "1d", d1_limit)
            jobs[(sym, "1h")] = pool.submit(client.fetch_latest_klines, sym, "1h", h1_limit)
            if rest_1m:
                jobs[(sym, "1m")] = pool.submit(client.fetch_latest_klines, sym, "1m", 10)
        target = {"1d": d1, "1h": h1, "1m": m1}
        for (sym, interval), fut in jobs.items():
            try:
                target[interval][sym] = fut.result()
            except Exception as exc:
                result["errors"].append(f"{sym} 取 {interval} 失败：{type(exc).__name__}: {exc}")
    if not rest_1m:
        for sym in symbols:
            frame = feed.frame(sym)
            if frame is not None:
                m1[sym] = frame
    info["scanned"] = len(m1)

    cands: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in rows:
        sym = str(row["symbol"])
        if sym in held:
            continue
        sig = evaluate_ambush(d1.get(sym), h1.get(sym), m1.get(sym), cfg, now_ms)
        if sig is not None:
            cands.append((row, sig))
    info["triggers"] = len(cands)
    if not cands:
        return
    # 回踩越深越优先：现价相对 1h MA20 越低越先看，但也只取前 3 个试单
    cands.sort(key=lambda item: float(item[1]["close"]) / float(item[1]["hour_ma"]) - 1.0)

    records: list[dict[str, Any]] = []
    for row, sig in cands[:3]:
        sym = str(row["symbol"])
        try:
            out = _open(
                client, cfg, sym, {**sig, "change_pct": row.get("change_pct")},
                now_ms, notice, "ambush",
                max_positions=total_cap,
                fixed_margin_pct=float(conf.get("margin_pct") or 0.10),
                leverage=int(conf.get("leverage") or 3),
            )
        except Exception as exc:
            out = {"decision": "SKIP", "reason": f"{type(exc).__name__}: {exc}"}
        record = {
            "ts_ms": now_ms, "symbol": sym, "price": sig.get("close"),
            "kind": "ambush",
            "hour_ma": sig.get("hour_ma"), "day_ma": sig.get("day_ma"),
            "swing_low": sig.get("swing_low"), "sl_pct": sig.get("sl_pct"),
            "why": _why_text("ambush", sig, cfg),
            "change_pct_24h": row.get("change_pct"),
            "quote_vol_usdt": row.get("quote_vol_usdt"),
            **out,
        }
        records.append(record)
        result["triggers"].append(record)
        _append_log(SIGNAL_LOG, record)
        if out.get("decision") == "OPEN":
            out["symbol"] = sym
            out["trigger"] = sig
            result["entries"].append(out)
            kinds[sym] = "ambush"
            state["kinds"] = kinds
            state["notes"][sym] = record["why"]
            info["entries"] += 1
            info["opened"] = sym
            break

    signals = list(state.get("signals") or [])
    for record in records:
        signals.append({
            key: record.get(key)
            for key in (
                "ts_ms", "symbol", "price", "kind", "hour_ma", "day_ma",
                "swing_low", "sl_pct", "why", "change_pct_24h", "quote_vol_usdt",
                "decision", "reason",
            )
        })
    state["signals"] = signals[-20:]
    _save_state(state)
    if info["entries"]:
        result["active"] = True


# ---------------------------------------------------------------- 一拍


def tick(
    client: BinanceFuturesClient,
    overrides: dict[str, Any] | None = None,
    notice: Callable[..., None] | None = None,
    now_ms: int | None = None,
    scan: bool = True,
    feed: Any = None,
) -> dict[str, Any]:
    """一拍：先收尾持仓，scan=True 时再扫涨幅榜找 1m 放量突破。

    feed 是 WebSocket 行情源（src/web/altfeed.py）：可用时零 weight 拿 1m K 线，
    不可用时回落到 REST 并发拉取。
    """
    cfg = _cfg(overrides)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    result: dict[str, Any] = {
        "ts_ms": now_ms, "scanned": 0, "universe": 0,
        "triggers": [], "entries": [], "exits": [], "errors": [],
    }
    if not cfg.get("enabled"):
        result["skipped"] = "altcoin 未启用"
        return result

    result["active"] = _manage(client, cfg, now_ms, result, notice)
    if not scan:
        result["skipped"] = "仅持仓巡检"
        _ambush_scan(client, cfg, now_ms, result, notice, feed)
        return result

    try:
        rows = universe(client, cfg)
    except Exception as exc:
        result["errors"].append(f"涨幅榜刷新失败：{type(exc).__name__}: {exc}")
        return result
    result["universe"] = len(rows)
    if not rows:
        return result

    snap = LEDGER.snapshot(client)
    held = {str(p.get("symbol")) for p in (snap.get("positions") or [])}
    state = _load_state()
    cooldown_ms = float(
        cfg.get("cooldown_s") if cfg.get("cooldown_s") is not None else 1800
    ) * 1000
    trig = cfg.get("trigger") or {}
    ctx_cfg = trig.get("context_10m") or {}
    limit = (
        max(int(trig.get("vol_lookback") or 20), int(trig.get("breakout_lookback") or 20))
        + int(ctx_cfg.get("window") or 10)
        + int(ctx_cfg.get("vol_lookback") or 20)
        + 6
    )

    # 满仓时不拉候选 K 线：3 秒一拍 × 50 标的的 weight 没必要花在进不了场的标的上
    full = len(held) >= int((cfg.get("risk") or {}).get("max_positions") or 2)
    if full:
        result["skipped"] = "已满仓，跳过选股"
    # 50 个标的串行取要 2~3 秒，3 秒节拍会被请求耗时吃掉：并发取，单拍约 0.5 秒。
    symbols = [] if full else [r["symbol"] for r in rows if r["symbol"] not in held]
    frames: dict[str, pd.DataFrame] = {}
    if symbols and feed is not None and feed.ready():
        # WS 有数据就不发 REST：单拍零 weight，延迟由推送决定（约 0.25~1 秒）
        for sym in symbols:
            f = feed.frame(sym)
            if f is not None:
                frames[sym] = f
    else:
        with ThreadPoolExecutor(max_workers=8) as pool:
            pending = {pool.submit(client.fetch_latest_klines, s, "1m", limit): s for s in symbols}
            for fut, sym in pending.items():
                try:
                    frames[sym] = fut.result()
                except Exception as exc:
                    result["errors"].append(f"{sym} 取 1m K 线失败：{type(exc).__name__}: {exc}")

    # 5s 快速通道只在 WS 可用时开：REST 拿不到 5s 聚合，也没有主动买/单笔集中度
    fast_cfg = cfg.get("fast") or {}
    fast_on = (
        bool(fast_cfg.get("enabled", True))
        and feed is not None
        and hasattr(feed, "fast_frame")
        and feed.ready()
    )
    fast_frames: dict[str, pd.DataFrame] = {}
    if fast_on and symbols:
        for sym in symbols:
            f5 = feed.fast_frame(sym)
            if f5 is not None and not f5.empty:
                fast_frames[sym] = f5

    for row in rows:
        if not symbols:
            break
        symbol = row["symbol"]
        if symbol in held:
            continue
        bars = frames.get(symbol)
        if bars is None or bars.empty:
            continue
        result["scanned"] += 1
        kind = "fast"
        sig = evaluate_fast(fast_frames.get(symbol), bars, cfg, now_ms) if fast_on else None
        if sig is not None:
            if _SEEN_FAST.get(symbol) == sig["bar_open_ms"]:
                continue
            _SEEN_FAST[symbol] = sig["bar_open_ms"]
        else:
            kind = "breakout"
            sig = evaluate_burst_live(bars, cfg, now_ms)
            if sig is None:
                sig = evaluate_range(bars, cfg, now_ms)
                if sig is not None:
                    kind = "range"
            if sig is None:
                continue
            if _SEEN_BAR.get(symbol) == sig["bar_open_ms"]:
                continue
            _SEEN_BAR[symbol] = sig["bar_open_ms"]

        ctx10 = context_10m(bars, cfg, now_ms)
        why = _why_text(kind, sig, cfg)
        record = {
            "ts_ms": now_ms, "symbol": symbol, "price": sig["close"],
            "kind": kind,
            "ret_1m": sig.get("ret"), "vol_ratio": sig.get("vol_ratio"),
            "range_width": sig.get("width"), "range_pos": sig.get("pos"),
            "range_low": sig.get("low"), "range_high": sig.get("high"),
            "touch_lo": sig.get("touch_lo"), "touch_hi": sig.get("touch_hi"),
            "prior_high": sig.get("prior_high"),
            "ret_5s": sig.get("ret_5s"), "cum_ret_5s": sig.get("cum_ret_5s"),
            "buy_share": sig.get("buy_share"),
            "max_trade_share": sig.get("max_trade_share"),
            "fast_level": sig.get("level"),
            "why": why,
            "ret_10m": (ctx10 or {}).get("ret_10m"),
            "vol_ratio_10m": (ctx10 or {}).get("vol_ratio_10m"),
            "change_pct_24h": row.get("change_pct"),
            "quote_vol_usdt": row.get("quote_vol_usdt"),
        }
        if bool(ctx_cfg.get("enabled", False)) and (ctx10 is None or not ctx10["ok"]):
            record.update({"decision": "SKIP", "reason": "10m 结构未过"})
            result["triggers"].append(record)
            _append_log(SIGNAL_LOG, record)
            continue
        last_close = int(state["cooldown"].get(symbol) or 0)
        if now_ms - last_close < cooldown_ms:
            record.update({"decision": "SKIP", "reason": "冷却中"})
        else:
            try:
                out = _open(
                    client, cfg, symbol, {**sig, "change_pct": row.get("change_pct")},
                    now_ms, notice, kind,
                )
            except Exception as exc:
                out = {"decision": "SKIP", "reason": f"{type(exc).__name__}: {exc}"}
            record.update(out)
            if out.get("decision") == "OPEN":
                out["symbol"] = symbol
                out["trigger"] = sig
                result["entries"].append(out)
                held.add(symbol)
                state["kinds"][symbol] = kind
                state["notes"][symbol] = why
                if kind == "fast":
                    state["fast_levels"][symbol] = float(sig.get("level") or 0)
                elif kind == "breakout":
                    state["break_levels"][symbol] = float(sig.get("prior_high") or 0)
        result["triggers"].append(record)
        _append_log(SIGNAL_LOG, record)
        if len(held) >= int((cfg.get("risk") or {}).get("max_positions") or 2):
            break

    if result["entries"]:
        result["active"] = True
    signals = list(state.get("signals") or [])
    for record in result["triggers"]:
        signals.append({
            key: record.get(key)
            for key in (
                "ts_ms", "symbol", "price", "kind", "ret_1m", "vol_ratio",
                "range_width", "range_pos", "range_low", "range_high",
                "touch_lo", "touch_hi", "prior_high",
                "ret_5s", "cum_ret_5s", "buy_share", "max_trade_share", "fast_level",
                "why",
                "ret_10m", "vol_ratio_10m",
                "change_pct_24h", "quote_vol_usdt", "decision", "reason",
            )
        })
    state["signals"] = signals[-20:]
    state["last_ts_ms"] = now_ms
    state["last"] = {
        "ts_ms": now_ms, "universe": result["universe"], "scanned": result["scanned"],
        "triggers": [str(r.get("symbol")) for r in result["triggers"]],
        "entries": [str(r.get("symbol")) for r in result["entries"]],
        "exits": [str(r.get("symbol")) for r in result["exits"]],
        "errors": result["errors"][-5:],
    }
    _save_state(state)
    _ambush_scan(client, cfg, now_ms, result, notice, feed)
    if result["entries"] or result["exits"]:
        result["paper"] = LEDGER.snapshot(client)
    return result


def _position_chart(
    client: BinanceFuturesClient | None,
    symbol: str,
    now_ms: int,
    limit: int = 80,
    feed: Any = None,
    interval: str = "1m",
) -> dict[str, Any] | None:
    """持仓标的的 K 线（含当前未收盘的一根），供大屏画图；失败返回 None 不阻断快照。

    1m 优先用 WS 本地聚合（零 weight、秒级），其余周期走 REST；周期由大屏下拉选择。
    """
    step_ms = INTERVAL_MS.get(interval, MINUTE_MS)
    frame = None
    if interval == "1m" and feed is not None:
        frame = feed.frame(symbol)
    if frame is None or frame.empty:
        if client is None:
            return None
        try:
            frame = client.fetch_latest_klines(symbol, interval, limit=min(limit + 5, 500))
        except Exception:
            return None
    bars = frame.copy()
    bars["open_time"] = bars["open_time"].astype("int64")
    bars = bars.sort_values("open_time").tail(limit)
    if bars.empty:
        return None
    forming = int(bars["open_time"].iloc[-1]) + step_ms > now_ms
    return {
        "interval": interval,
        "forming": bool(forming),
        "candles": [
            [int(r.open_time), float(r.open), float(r.high), float(r.low), float(r.close)]
            for r in bars.itertuples(index=False)
        ],
    }


def chart(
    client: BinanceFuturesClient | None,
    symbol: str,
    interval: str = "1m",
    now_ms: int | None = None,
    limit: int = 80,
    feed: Any = None,
) -> dict[str, Any] | None:
    """大屏「选周期」接口：校验周期与条数后取一份 K 线。"""
    iv = str(interval or "1m")
    if iv not in INTERVAL_MS:
        return None
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    return _position_chart(
        client, symbol, now_ms, limit=min(max(int(limit), 20), 300), feed=feed, interval=iv,
    )


def universe_symbols() -> list[str]:
    """当前榜单标的（给 WebSocket 行情源订阅用）。"""
    return [str(r["symbol"]) for r in _RANK["rows"]]


def payload(
    client: BinanceFuturesClient | None = None,
    cfg: dict[str, Any] | None = None,
    feed: Any = None,
) -> dict[str, Any]:
    """给看板/自检用的只读快照：账本 + 当前候选池 + 最近一拍。"""
    merged = _cfg(cfg)
    snap = LEDGER.snapshot(client)
    now_ms = int(time.time() * 1000)
    fail_r = float((merged.get("risk") or {}).get("fail_r") or 0.3)
    state = _load_state()
    kinds = state.get("kinds") or {}
    notes = state.get("notes") or {}
    equity = float(snap.get("equity_usdt") or 0)
    max_loss_pct = float((merged.get("risk") or {}).get("max_loss_pct") or 0.03)
    fail_on = bool((merged.get("risk") or {}).get("fail_enabled", True))
    # 快照里的持仓没有建仓止损，补上 base_sl 才能在大屏上算 R 与失效线
    raw = LEDGER.load().get("positions") or {}
    for row in snap.get("positions") or []:
        base = float((raw.get(row.get("symbol")) or {}).get("base_sl") or 0)
        row["base_sl"] = round(base, 8) if base > 0 else None
        entry = float(row.get("entry_price") or 0)
        unit = abs(entry - base) if base > 0 else 0
        qty = abs(float(row.get("qty") or 0))
        cap_dist = (equity * max_loss_pct / qty) if equity > 0 and qty > 0 else 0.0
        fail_dist = fail_r * unit
        if cap_dist > 0:
            fail_dist = min(fail_dist, cap_dist)
        row["fail_price"] = round(entry - fail_dist, 8) if (fail_on and unit > 0) else None
        # 实际止损取「账本止损」和「3% 权益亏损线」里更靠近现价的一条
        stop = float(row.get("sl_price") or 0)
        if cap_dist > 0:
            stop = max(stop, entry - cap_dist)
        row["sl_price"] = round(stop, 8) if stop > 0 else None
        row["kind"] = kinds.get(row.get("symbol")) or "breakout"
        row["why"] = str(notes.get(row.get("symbol")) or "")
        row["chart"] = _position_chart(client, str(row.get("symbol")), now_ms, feed=feed)
    risk = merged.get("risk") or {}
    trig = merged.get("trigger") or {}
    return {
        "enabled": bool(merged.get("enabled")),
        "feed": {"ready": bool(feed is not None and feed.ready())},
        "universe": list(_RANK["rows"]),
        "universe_ts_ms": int(float(_RANK["ts"]) * 1000) if _RANK["rows"] else 0,
        "paper": snap,
        "last": state.get("last") or {},
        "signals": state.get("signals") or [],
        "cooldown": state.get("cooldown") or {},
        "config": {
            "scan_s": int(merged.get("scan_s") or 20),
            "manage_s": int(merged.get("manage_s") or 5),
            "manage_active_s": int(merged.get("manage_active_s") or 3),
            "active_move_pct": float(merged.get("active_move_pct") or 0.003),
            "rank_s": int(merged.get("rank_s") or 60),
            "cooldown_s": int(
                merged.get("cooldown_s") if merged.get("cooldown_s") is not None else 1800
            ),
            "max_slip_pct": float((merged.get("entry") or {}).get("max_slip_pct") or 0.005),
            "min_impulse_ratio": float((merged.get("entry") or {}).get("min_impulse_ratio") or 0),
            "break_hold_check": int((merged.get("entry") or {}).get("hold_check_s") or 20),
            "use_forming_bar": bool((merged.get("trigger") or {}).get("use_forming_bar", True)),
            "top_n": int((merged.get("universe") or {}).get("top_n") or 50),
            "min_quote_volume": float((merged.get("universe") or {}).get("min_quote_volume") or 0),
            "window": int(trig.get("window") or 1),
            "min_ret_pct": float(trig.get("min_ret_pct") or 0),
            "volume_ratio": float(trig.get("volume_ratio") or 0),
            "breakout_lookback": int(trig.get("breakout_lookback") or 5),
            "structure_bars": int(trig.get("structure_bars") or 3),
            "require_structure": bool(trig.get("require_structure", True)),
            "fast_on": bool((merged.get("fast") or {}).get("enabled", True)),
            "fast_ret_5s": float((merged.get("fast") or {}).get("min_ret_pct") or 0),
            "fast_cum_last": float((merged.get("fast") or {}).get("cum_last_ret_pct") or 0),
            "fast_buy_share": float((merged.get("fast") or {}).get("buy_share_min") or 0),
            "fast_vol_ratio": float((merged.get("fast") or {}).get("vol_ratio") or 0),
            "fast_level_bars": int((merged.get("fast") or {}).get("level_bars") or 12),
            "fast_hold_check": int((merged.get("fast") or {}).get("hold_check_s") or 15),
            "fast_one_m_ret": float((merged.get("fast") or {}).get("one_m_ret_pct") or 0.01),
            "context_ret_10m": float((trig.get("context_10m") or {}).get("min_ret_pct") or 0),
            "context_vol_10m": float((trig.get("context_10m") or {}).get("vol_ratio") or 0),
            "context_10m_on": bool((trig.get("context_10m") or {}).get("enabled", False)),
            "max_positions": int(risk.get("max_positions") or 2),
            "risk_per_trade_pct": float(risk.get("risk_per_trade_pct") or 0),
            "leverage": int(risk.get("leverage") or 8),
            "sl_atr_mult": float(risk.get("sl_atr_mult") or 1.5),
            "tp_r": float(risk.get("tp_r") if risk.get("tp_r") is not None else 0.0),
            "be_r": float(risk.get("be_r") or 1),
            "trail_r": float(risk.get("trail_r") or 0.7),
            "time_stop_min": int(risk.get("time_stop_min") or 60),
            "fail_r": float(risk.get("fail_r") or 0.3),
            "fail_enabled": bool(risk.get("fail_enabled", True)),
            "stall_enabled": bool(risk.get("stall_enabled", True)),
            "max_loss_pct": float(risk.get("max_loss_pct") or 0.03),
            "range_on": bool((merged.get("range") or {}).get("enabled", False)),
            "range_lookback": int((merged.get("range") or {}).get("lookback_min") or 60),
            "range_min_width": float((merged.get("range") or {}).get("min_width_pct") or 0),
            "range_max_width": float((merged.get("range") or {}).get("max_width_pct") or 0),
            "range_entry_zone": float((merged.get("range") or {}).get("entry_zone") or 0),
            "range_tp_frac": float((merged.get("range") or {}).get("tp_frac") or 0),
            "range_time_stop": int((merged.get("range") or {}).get("time_stop_min") or 0),
            "ambush_on": bool((merged.get("ambush") or {}).get("enabled", True)),
            "ambush_margin_pct": float((merged.get("ambush") or {}).get("margin_pct") or 0),
            "ambush_max_positions": int((merged.get("ambush") or {}).get("max_positions") or 1),
            "ambush_scan_s": int((merged.get("ambush") or {}).get("scan_s") or 300),
            "ambush_time_stop": int((merged.get("ambush") or {}).get("time_stop_min") or 240),
            "ambush_max_sl": float((merged.get("ambush") or {}).get("max_sl_pct") or 0.08),
        },
    }
