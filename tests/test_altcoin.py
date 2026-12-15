"""test_altcoin.py — 山寨异动套的选池与触发判定（纯函数，不触网、不下单）。

执行由 poi大王 本人负责（agents.md 铁律 0）；本文件只提供测试代码。
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

from src.web import altcoin

STEP = 60_000
START = 1_700_000_000_000


def make_bars(
    n: int = 30,
    *,
    close: float = 100.0,
    last_close: float | None = None,
    last_volume: float = 10.0,
    high: float = 100.5,
) -> pd.DataFrame:
    """合成 1m K 线：前 n-3 根横盘，最后 3 根重心抬高（满足结构确认），最后一根拉升/放量。"""
    rows = []
    for i in range(n):
        is_last = i == n - 1
        c = last_close if (is_last and last_close is not None) else close
        rows.append({
            "open_time": START + i * STEP,
            "open": close,
            "high": max(high, c),
            "low": min(close, c),
            "close": c,
            "volume": last_volume if is_last else 10.0,
        })
    if last_close is not None and n >= 3:
        # 新触发要求最近 3 根 1m 低点与收盘都抬高：倒数第二根仍收在 close（保住 ret 口径），
        # 再往前一根收在 close 下方，最后一根按 last_close 拉升。
        rows[-3].update({"open": close - 0.3, "close": close - 0.3, "low": close - 0.4})
        rows[-2].update({"open": close - 0.15, "close": close - 0.15, "low": close - 0.2})
        rows[-1].update({
            "open": (close + last_close) / 2,
            "low": min((close + last_close) / 2, last_close) - 0.01,
            "high": max(high, last_close, (close + last_close) / 2),
            "close": last_close,
            "volume": last_volume,
        })
    return pd.DataFrame(rows)


def all_closed(frame: pd.DataFrame) -> int:
    return int(frame["open_time"].iloc[-1]) + STEP


def test_closed_bars_drops_unfinished() -> None:
    """红线 5.2：未闭合的最后一根必须丢弃。"""
    frame = make_bars(5)
    now_ms = all_closed(frame) - 1          # 最后一根还差 1ms 才收盘
    got = altcoin.closed_bars(frame, STEP, now_ms)
    assert len(got) == 4
    assert int(got["open_time"].iloc[-1]) == START + 3 * STEP


def test_burst_triggers_on_price_and_volume() -> None:
    frame = make_bars(30, last_close=103.0, last_volume=40.0)
    sig = altcoin.evaluate_burst(frame, altcoin.config(), all_closed(frame))
    assert sig is not None
    # 结构确认要求倒数第二根收在 99.85，所以 1m 涨幅是 103/99.85−1
    assert sig["ret"] == pytest.approx(103.0 / 99.85 - 1, abs=1e-6)
    assert sig["vol_ratio"] == pytest.approx(4.0, abs=1e-6)
    assert sig["close"] == pytest.approx(103.0)


def test_burst_requires_rising_structure() -> None:
    """只有最后一根脉冲、前面低点在下移 → 不是上升结构，不进。"""
    frame = make_bars(30, last_close=103.0, last_volume=40.0)
    frame.loc[frame.index[-2], "low"] = 102.0
    assert altcoin.evaluate_burst(frame, altcoin.config(), all_closed(frame)) is None


FAST_STEP = 5_000


def fast_frame(
    now_ms: int,
    n: int = 40,
    *,
    last_ret: float = 0.006,
    buy_share: float = 0.8,
    max_trade: float = 3.0,
    volume: float = 40.0,
    hold: bool = True,
    stale_last: bool = False,
) -> pd.DataFrame:
    """合成 5s 逐笔聚合：前面横盘，最后一根已收盘放量突破，外加一根进行中的 5s。"""
    rows = []
    for i in range(n):
        rows.append({
            "open_time": now_ms - (n - i) * FAST_STEP,
            "open": 100.0,
            "high": 100.05,
            "low": 99.95,
            "close": 100.0,
            "volume": 10.0,
            "buy_vol": 5.0,
            "sell_vol": 5.0,
            "max_trade": 1.0,
            "trades": 10,
        })
    last = rows[-1]
    if stale_last:
        # 倒数第二根完成突破，最后一根只涨 0.06%：累计达标但已经横住
        rows[-2].update({
            "close": 100.6, "high": 100.65, "volume": 40.0,
            "buy_vol": 32.0, "sell_vol": 8.0, "max_trade": 3.0,
        })
        last.update({
            "open": 100.6, "close": 100.66, "high": 100.66, "low": 100.58,
            "volume": 40.0, "buy_vol": 32.0, "sell_vol": 8.0, "max_trade": 3.0,
        })
        rows.append({
            "open_time": now_ms, "open": 100.66, "high": 100.68, "low": 100.6,
            "close": 100.68, "volume": 5.0, "buy_vol": 3.0, "sell_vol": 2.0,
            "max_trade": 1.0, "trades": 3,
        })
        return pd.DataFrame(rows)
    last["close"] = 100.0 * (1 + last_ret)
    last["high"] = max(last["close"], 100.05)
    last["low"] = 99.98
    last["volume"] = volume
    last["buy_vol"] = volume * buy_share
    last["sell_vol"] = volume * (1 - buy_share)
    last["max_trade"] = max_trade
    live_close = last["close"] + 0.02 if hold else 99.9
    rows.append({
        "open_time": now_ms,
        "open": last["close"],
        "high": max(live_close, last["close"]),
        "low": min(live_close, last["close"]),
        "close": live_close,
        "volume": 5.0,
        "buy_vol": 3.0,
        "sell_vol": 2.0,
        "max_trade": 1.0,
        "trades": 3,
    })
    return pd.DataFrame(rows)


def m1_frame(now_ms: int, n: int = 30, last_close: float = 100.0) -> pd.DataFrame:
    """合成 1m：最近 3 根低点/收盘抬高，最后一根收在前 5 根高之上，当前 1m 已涨 ≥1%。"""
    minute = (now_ms // STEP) * STEP
    rows = []
    for i in range(n):
        t = minute - (n - i) * STEP
        if i < n - 3:
            c = 97.5
        elif i == n - 3:
            c = 98.0
        elif i == n - 2:
            c = 98.7
        else:
            c = 99.4
        if last_close != 100.0 and i == n - 1:
            c = last_close
        rows.append({
            "open_time": t,
            "open": c - 0.05,
            "high": c + 0.1,
            "low": c - 0.1,
            "close": c,
            "volume": 10.0,
        })
    forming = last_close if last_close != 100.0 else 100.6
    rows.append({
        "open_time": minute,
        "open": rows[-1]["close"],
        "high": max(forming, rows[-1]["close"]),
        "low": min(forming, rows[-1]["close"]),
        "close": forming,
        "volume": 5.0,
    })
    return pd.DataFrame(rows)


def test_fast_accepts_broad_buying_breakout() -> None:
    now = START + 100 * FAST_STEP
    frame = fast_frame(now)
    sig = altcoin.evaluate_fast(frame, m1_frame(now), altcoin.config(), now)
    assert sig is not None
    assert sig["ret_5s"] == pytest.approx(0.006, abs=1e-6)
    assert sig["buy_share"] == pytest.approx(37 / 50, abs=1e-3)
    assert sig["max_trade_share"] == pytest.approx(3 / 50, abs=1e-3)
    assert sig["level"] == pytest.approx(100.05, abs=1e-6)


def test_fast_rejects_one_sided_or_whale_move() -> None:
    now = START + 100 * FAST_STEP
    cfg = altcoin.config()
    # 主动买只有 34%：更像砸盘后的反抽
    assert altcoin.evaluate_fast(fast_frame(now, buy_share=0.3), None, cfg, now) is None
    # 单笔占窗口 40%：一根鲸鱼拉出来的
    assert altcoin.evaluate_fast(fast_frame(now, max_trade=20.0), None, cfg, now) is None
    # 突破没站稳：当前 5s 已跌回突破位
    assert altcoin.evaluate_fast(fast_frame(now, hold=False), None, cfg, now) is None
    # 量不够：只有基准的 1 倍
    assert altcoin.evaluate_fast(fast_frame(now, volume=10.0), None, cfg, now) is None


def test_fast_rejects_stale_three_bar_move() -> None:
    """前面两根拉完、最后一根只涨 0.06%：累计 0.66% 也不认（SAPIEN 那笔）。"""
    now = START + 100 * FAST_STEP
    assert altcoin.evaluate_fast(fast_frame(now, stale_last=True), None, altcoin.config(), now) is None


def test_fast_requires_1m_structure() -> None:
    """5s 再漂亮，1m 还是横盘/没有站上前高，急拉也不进。"""
    now = START + 100 * FAST_STEP
    minute = (now // STEP) * STEP
    rows = [
        {"open_time": minute - (30 - i) * STEP, "open": 100.0, "high": 100.1,
         "low": 99.9, "close": 100.0, "volume": 10.0}
        for i in range(30)
    ]
    rows.append({"open_time": minute, "open": 100.0, "high": 102.0, "low": 100.0,
                 "close": 102.0, "volume": 5.0})
    flat = pd.DataFrame(rows)
    assert altcoin.evaluate_fast(fast_frame(now), flat, altcoin.config(), now) is None


def test_fast_respects_1m_direction_filter() -> None:
    now = START + 100 * FAST_STEP
    cfg = altcoin.config()
    assert altcoin.evaluate_fast(fast_frame(now), m1_frame(now), cfg, now) is not None
    # 1m 收盘比 5 根均线低 10%：明显的下跌票，不追 5s 反弹
    assert altcoin.evaluate_fast(fast_frame(now), m1_frame(now, last_close=90.0), cfg, now) is None


def test_fast_can_be_disabled() -> None:
    now = START + 100 * FAST_STEP
    cfg = altcoin.config({"fast": {"enabled": False}})
    assert altcoin.evaluate_fast(fast_frame(now), None, cfg, now) is None


def test_burst_ignores_unfinished_bar() -> None:
    """拉升只发生在未收盘的那根上时不能触发，否则等于提前抢跑。"""
    frame = make_bars(30, last_close=103.0, last_volume=40.0)
    now_ms = int(frame["open_time"].iloc[-1]) + 1   # 最后一根刚开盘
    assert altcoin.evaluate_burst(frame, altcoin.config(), now_ms) is None


def test_burst_rejects_thin_volume() -> None:
    frame = make_bars(30, last_close=103.0, last_volume=10.0)
    assert altcoin.evaluate_burst(frame, altcoin.config(), all_closed(frame)) is None


def test_burst_rejects_when_below_prior_high() -> None:
    """涨幅够但没突破前 20 根最高价 → 只是反弹，不进场。"""
    frame = make_bars(30, last_close=103.0, last_volume=40.0, high=104.0)
    assert altcoin.evaluate_burst(frame, altcoin.config(), all_closed(frame)) is None


def test_burst_requires_enough_history() -> None:
    frame = make_bars(10, last_close=103.0, last_volume=40.0)
    assert altcoin.evaluate_burst(frame, altcoin.config(), all_closed(frame)) is None


def test_atr_uses_closed_bars_only() -> None:
    frame = make_bars(20, high=101.0)
    value = altcoin.atr(frame, 14, STEP, all_closed(frame))
    assert value is not None and value > 0
    # 未收盘时少一根，仍可用；把 now 推到只剩 14 根已收盘则不足 period+1
    early = START + 14 * STEP
    assert altcoin.atr(frame, 14, STEP, early) is None


def test_sizing_uses_risk_budget_not_max_margin() -> None:
    snap = {"equity_usdt": 100.0, "available_margin_usdt": 100.0}
    cfg = altcoin.config({"risk": {"risk_per_trade_pct": 0.02, "tp_r": 3.0}})
    plan = altcoin._notional_and_levels(snap, 2.0, 0.02, cfg)
    # ATR/价格 = 1% → 止损 1.5% → 名义 = 2 / 0.015 = 133.33
    assert plan["sl_pct"] == pytest.approx(0.015, abs=1e-6)
    assert plan["notional"] == pytest.approx(133.33, abs=0.01)
    assert plan["margin"] == pytest.approx(133.33 / 8, abs=0.01)
    assert plan["tp_price"] == pytest.approx(2.0 * (1 + 3 * 0.015), abs=1e-8)
    assert plan["sl_price"] == pytest.approx(2.0 * (1 - 0.015), abs=1e-8)


def test_sizing_without_fixed_take_profit() -> None:
    """tp_r=0 时不写止盈价，离场完全交给失效线与峰值回撤。"""
    snap = {"equity_usdt": 100.0, "available_margin_usdt": 100.0}
    plan = altcoin._notional_and_levels(snap, 2.0, 0.02, altcoin.config())
    assert plan["tp_price"] is None


def test_sizing_hits_margin_cap_at_ten_percent_risk() -> None:
    """10% 风险预算下，窄止损会先把 45% 保证金上限打满，而不是无限放大名义。"""
    snap = {"equity_usdt": 100.0, "available_margin_usdt": 100.0}
    plan = altcoin._notional_and_levels(snap, 2.0, 0.02, altcoin.config())
    assert plan["sl_pct"] == pytest.approx(0.015, abs=1e-6)
    assert plan["notional"] == pytest.approx(100 * 0.45 * 8, abs=0.01)  # 360，由保证金上限截断
    assert plan["margin"] == pytest.approx(45.0, abs=0.01)


def test_sizing_floors_stop_width() -> None:
    """1m 级别的极小 ATR 不能把止损压到 0.1%，否则一档噪声就扫掉。"""
    snap = {"equity_usdt": 100.0, "available_margin_usdt": 100.0}
    plan = altcoin._notional_and_levels(snap, 100.0, 0.01, altcoin.config())
    assert plan["sl_pct"] == pytest.approx(0.005, abs=1e-9)


class FakeClient:
    def __init__(self, meta: list[dict], tickers: list[dict]) -> None:
        self._meta = meta
        self._tickers = tickers

    def exchange_info(self) -> dict:
        return {"symbols": self._meta}

    def ticker_24h_all(self) -> list[dict]:
        return self._tickers


def _meta(symbol: str, *, base: str | None = None, status: str = "TRADING",
          contract: str = "PERPETUAL", quote: str = "USDT") -> dict:
    return {
        "symbol": symbol,
        "baseAsset": base or symbol.replace("USDT", ""),
        "quoteAsset": quote,
        "status": status,
        "contractType": contract,
    }


def test_gainers_filters_and_sorts() -> None:
    meta = [
        _meta("AAAUSDT"),
        _meta("BBBUSDT"),
        _meta("USDCUSDT", base="USDC"),          # 稳定币，剔
        _meta("OLDUSDT", status="SETTLING"),      # 已停牌，剔
        _meta("ETHUSDT"),                         # 显式排除
        _meta("SPOTUSDT", contract="CURRENT_QUARTER"),  # 非永续，剔
    ]
    tickers = [
        {"symbol": "AAAUSDT", "priceChangePercent": "12.5", "quoteVolume": "8000000", "lastPrice": "1.2"},
        {"symbol": "BBBUSDT", "priceChangePercent": "20.0", "quoteVolume": "1000000", "lastPrice": "0.5"},
        {"symbol": "USDCUSDT", "priceChangePercent": "30.0", "quoteVolume": "90000000", "lastPrice": "1"},
        {"symbol": "OLDUSDT", "priceChangePercent": "40.0", "quoteVolume": "90000000", "lastPrice": "1"},
        {"symbol": "ETHUSDT", "priceChangePercent": "9.0", "quoteVolume": "90000000", "lastPrice": "3000"},
        {"symbol": "SPOTUSDT", "priceChangePercent": "50.0", "quoteVolume": "90000000", "lastPrice": "1"},
    ]
    rows = altcoin.gainers(FakeClient(meta, tickers), altcoin.config())
    assert [r["symbol"] for r in rows] == ["AAAUSDT"]   # BBB 成交额不足 5M


def test_gainers_caps_top_n() -> None:
    meta = [_meta(f"C{i}USDT") for i in range(10)]
    tickers = [
        {"symbol": f"C{i}USDT", "priceChangePercent": str(10 - i), "quoteVolume": "20000000", "lastPrice": "1"}
        for i in range(10)
    ]
    cfg = altcoin.config({"universe": {"top_n": 3}})
    rows = altcoin.gainers(FakeClient(meta, tickers), cfg)
    assert [r["symbol"] for r in rows] == ["C0USDT", "C1USDT", "C2USDT"]

def context_frame(n: int = 40, ret: float = 0.02, vol_ratio: float = 2.0) -> pd.DataFrame:
    """合成 40 根 1m：前 30 根横盘，最后 10 根按 ret 拉升并放量。"""
    rows = []
    base = 100.0
    for i in range(n):
        tail = i >= n - 10
        if tail:
            frac = (i - (n - 10) + 1) / 10
            c = base * (1 + ret * frac)
            o = base * (1 + ret * (frac - 0.1)) if frac > 0.1 else base
            v = 10.0 * vol_ratio
        else:
            c = base
            o = base
            v = 10.0
        rows.append({
            "open_time": START + i * STEP,
            "open": o,
            "high": max(o, c),
            "low": min(o, c),
            "close": c,
            "volume": v,
        })
    return pd.DataFrame(rows)


def test_context_10m_accepts_rising_structure() -> None:
    frame = context_frame(ret=0.02, vol_ratio=2.0)
    ctx = altcoin.context_10m(frame, altcoin.config(), all_closed(frame))
    assert ctx is not None and ctx["ok"] is True
    assert ctx["ret_10m"] == pytest.approx(0.02, abs=1e-6)
    assert ctx["vol_ratio_10m"] == pytest.approx(2.0, abs=1e-6)
    assert ctx["vwap_10m"] <= float(frame["close"].iloc[-1])


def test_context_10m_rejects_weak_move() -> None:
    frame = context_frame(ret=0.004, vol_ratio=2.0)
    ctx = altcoin.context_10m(frame, altcoin.config(), all_closed(frame))
    assert ctx is not None and ctx["ok"] is False


def test_context_10m_rejects_thin_volume() -> None:
    frame = context_frame(ret=0.02, vol_ratio=1.0)
    ctx = altcoin.context_10m(frame, altcoin.config(), all_closed(frame))
    assert ctx is not None and ctx["ok"] is False


def red_tail_frame(last_open: float = 2.0, last_close: float = 1.99, n: int = 5) -> pd.DataFrame:
    rows = []
    for i in range(n):
        is_last = i == n - 1
        o = last_open if is_last else 2.0
        c = last_close if is_last else 2.0
        rows.append({
            "open_time": START + i * STEP,
            "open": o,
            "high": max(o, c),
            "low": min(o, c),
            "close": c,
            "volume": 10.0,
        })
    return pd.DataFrame(rows)


def test_fail_exit_needs_price_below_line_and_red_bar() -> None:
    cfg = altcoin.config()
    frame = red_tail_frame(last_close=1.99)
    # 1R = 0.02 → 失效线 = 2.0 − 0.006 = 1.994
    assert altcoin.fail_exit(2.0, 1.993, 0.02, frame, cfg, all_closed(frame)) is True
    assert altcoin.fail_exit(2.0, 1.996, 0.02, frame, cfg, all_closed(frame)) is False


def test_fail_exit_ignores_green_and_unfinished_bar() -> None:
    cfg = altcoin.config()
    green = red_tail_frame(last_close=2.01)
    assert altcoin.fail_exit(2.0, 1.993, 0.02, green, cfg, all_closed(green)) is False

    red = red_tail_frame(last_close=1.99)
    # 最后一根还没收盘：只应看到前一根（阳线）
    early = int(red["open_time"].iloc[-1]) + 1
    assert altcoin.fail_exit(2.0, 1.993, 0.02, red, cfg, early) is False


def test_fail_exit_respects_tighter_loss_cap() -> None:
    """3% 权益亏损线比 0.3R 更近时，失效线按更近的那条算。"""
    cfg = altcoin.config()
    frame = red_tail_frame(last_close=1.99)
    now = all_closed(frame)
    # 0.3R = 0.006 → 1.994；cap = 0.01 → 1.990
    assert altcoin.fail_exit(2.0, 1.9935, 0.02, frame, cfg, now, fail_dist=0.01) is True
    assert altcoin.fail_exit(2.0, 1.9905, 0.02, frame, cfg, now, fail_dist=0.01) is False

def test_live_burst_reads_forming_bar() -> None:
    """实盘触发读当前未收盘 bar 的实时累计值；关掉开关后回到只认已收盘。"""
    frame = make_bars(30, last_close=103.0, last_volume=40.0)
    now_ms = int(frame["open_time"].iloc[-1]) + 1
    sig = altcoin.evaluate_burst_live(frame, altcoin.config(), now_ms)
    assert sig is not None and sig["forming"] is True
    assert sig["bar_open_ms"] == int(frame["open_time"].iloc[-1])

    cfg = altcoin.config({"trigger": {"use_forming_bar": False}})
    assert altcoin.evaluate_burst_live(frame, cfg, now_ms) is None


def test_impulse_gate_keeps_icnt_rejects_taiko() -> None:
    """冲击/止损比：ICNT 3.91%/1.32%=2.96 放行；TAIKO 1.60%/3.72%=0.43 拒绝。"""
    cfg = altcoin.config()
    assert altcoin.impulse_rejected(0.0391, 0.0132, cfg) > 0
    assert altcoin.impulse_rejected(0.016, 0.0372, cfg) < 0
    loose = altcoin.config({"entry": {"min_impulse_ratio": 0}})
    assert altcoin.impulse_rejected(0.016, 0.0372, loose) > 0


def test_slip_gate_rejects_deep_pullback() -> None:
    """BIRB 那种信号后回抽 1.7% 的进场必须被拒；ICNT 的 0.18% 放行。"""
    cfg = altcoin.config()
    assert altcoin.slip_rejected(0.07022, 0.069006, cfg) is not None
    assert altcoin.slip_rejected(0.3443, 0.34368, cfg) is None

def range_frame(n: int = 60, low: float = 100.0, high: float = 103.0, live: float = 100.2) -> pd.DataFrame:
    """合成横盘箱体：n 根已收盘在 [low, high] 来回，最后加一根进行中的 bar。"""
    rows = []
    for i in range(n):
        # 奇偶交替，保证上下沿都被触碰
        o = low if i % 2 == 0 else high
        c = high if i % 2 == 0 else low
        rows.append({
            "open_time": START + i * STEP,
            "open": o,
            "high": high,
            "low": low,
            "close": c,
            "volume": 10.0,
        })
    rows.append({
        "open_time": START + n * STEP,
        "open": live,
        "high": live,
        "low": live,
        "close": live,
        "volume": 5.0,
    })
    # 最后一根已收盘 1m 收阳并站上 5 根均线：区间入场现在要求止跌确认
    rows[-2].update({"open": low, "close": low + 0.62 * (high - low)})
    return pd.DataFrame(rows)


def test_range_entry_at_lower_band() -> None:
    frame = range_frame()
    now_ms = int(frame["open_time"].iloc[-1]) + 1
    sig = altcoin.evaluate_range(frame, altcoin.config(), now_ms)
    assert sig is not None
    assert sig["width"] == pytest.approx(0.03, abs=1e-6)
    assert sig["pos"] <= 0.15
    assert sig["sl"] == pytest.approx(100.0 * (1 - 0.006), abs=1e-6)
    assert sig["tp"] == pytest.approx(100.0 + 0.85 * 3.0, abs=1e-6)


def descending_range_frame(n: int = 60, live: float = 97.1) -> pd.DataFrame:
    """前 30 根在 100–103，后 30 根整体下移到 97–100：下沿一路下移，是下跌不是横盘。"""
    rows = []
    for i in range(n):
        if i < 30:
            o = 103.0 if i % 2 == 0 else 100.0
            c = 100.0 if i % 2 == 0 else 103.0
            low, high = 100.0, 103.0
        else:
            o = 100.0 if i % 2 == 0 else 97.0
            c = 97.0 if i % 2 == 0 else 100.0
            low, high = 97.0, 100.0
        rows.append({
            "open_time": START + i * STEP,
            "open": o,
            "high": high,
            "low": low,
            "close": c,
            "volume": 10.0,
        })
    rows.append({
        "open_time": START + n * STEP,
        "open": live,
        "high": live,
        "low": live,
        "close": live,
        "volume": 5.0,
    })
    return pd.DataFrame(rows)


def test_range_rejects_descending_floor() -> None:
    """下沿只在后半段被踩到、且比前半段更低：这是下跌通道，不能当箱体接刀。"""
    frame = descending_range_frame()
    now_ms = int(frame["open_time"].iloc[-1]) + 1
    assert altcoin.evaluate_range(frame, altcoin.config(), now_ms) is None
    # 关掉三道确认，旧逻辑会把它当成 6.2% 宽的箱体并给出信号
    loose = altcoin.config({"range": {
        "require_flat_floor": False, "require_flat_ceiling": False, "confirm_1m": False,
    }})
    assert altcoin.evaluate_range(frame, loose, now_ms) is not None


def test_range_rejects_wide_narrow_and_broken() -> None:
    cfg = altcoin.config()
    # 箱体太窄（1%）
    narrow = range_frame(low=100.0, high=101.0, live=100.1)
    now = int(narrow["open_time"].iloc[-1]) + 1
    assert altcoin.evaluate_range(narrow, cfg, now) is None

    # 2.1% 窄箱也拒（SYN 1.75% 被一根 1m 下影扫掉的教训）
    narrow2 = range_frame(low=100.0, high=102.1, live=100.2)
    now2 = int(narrow2["open_time"].iloc[-1]) + 1
    assert altcoin.evaluate_range(narrow2, cfg, now2) is None

    # 现价在箱体上部
    top = range_frame(live=102.5)
    now = int(top["open_time"].iloc[-1]) + 1
    assert altcoin.evaluate_range(top, cfg, now) is None

    # 已经跌破下沿：不接刀
    broken = range_frame(live=99.5)
    now = int(broken["open_time"].iloc[-1]) + 1
    assert altcoin.evaluate_range(broken, cfg, now) is None


def ambush_frames(
    now_ms: int,
    *,
    price: float = 111.45,
    red_last: bool = False,
    deep_low: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """合成埋伏三层：日线缓涨、1h 缓涨并回踩 MA20、1m 最后一根收阳。"""
    n_d = 40
    days = [
        {
            "open_time": now_ms - (n_d - i) * altcoin.DAY_MS,
            "open": 90.0 + 0.5 * i - 0.2,
            "high": 90.0 + 0.5 * i + 0.5,
            "low": 90.0 + 0.5 * i - 0.5,
            "close": 90.0 + 0.5 * i,
            "volume": 100.0,
        }
        for i in range(n_d)
    ]
    n_h = 120
    hours = []
    for i in range(n_h):
        c = 100.0 + 0.1 * i
        hours.append({
            "open_time": now_ms - (n_h - i) * altcoin.HOUR_MS,
            "open": c - 0.05,
            "high": c + 0.3,
            "low": 90.0 if (deep_low and i == n_h - 2) else c - 0.5,
            "close": c,
            "volume": 10.0,
        })
    n_m = 10
    minutes = []
    for i in range(n_m):
        c = 111.0 + 0.05 * i
        minutes.append({
            "open_time": now_ms - (n_m - i) * STEP,
            "open": c - 0.02,
            "high": c + 0.01,
            "low": c - 0.03,
            "close": c,
            "volume": 10.0,
        })
    minutes[-1]["close"] = price
    if red_last:
        minutes[-1]["open"] = price + 0.1
    return pd.DataFrame(days), pd.DataFrame(hours), pd.DataFrame(minutes)


def test_ambush_accepts_daily_up_h1_rising_pullback() -> None:
    now_ms = START + 50 * altcoin.DAY_MS
    d1, h1, m1 = ambush_frames(now_ms)
    sig = altcoin.evaluate_ambush(d1, h1, m1, altcoin.config(), now_ms)
    assert sig is not None
    assert sig["close"] == pytest.approx(111.45)
    assert sig["hour_ma"] > 0 and sig["day_ma"] > 0
    assert sig["sl"] == pytest.approx(sig["swing_low"] * 0.995, rel=1e-6)
    assert sig["sl_pct"] < 0.08


def test_ambush_rejects_red_trigger_bar() -> None:
    now_ms = START + 50 * altcoin.DAY_MS
    d1, h1, m1 = ambush_frames(now_ms, red_last=True)
    assert altcoin.evaluate_ambush(d1, h1, m1, altcoin.config(), now_ms) is None


def test_ambush_rejects_price_above_pullback_band() -> None:
    """现价远离 1h MA20（追高）不进：埋伏只等回踩。"""
    now_ms = START + 50 * altcoin.DAY_MS
    d1, h1, m1 = ambush_frames(now_ms, price=130.0)
    assert altcoin.evaluate_ambush(d1, h1, m1, altcoin.config(), now_ms) is None


def test_ambush_rejects_too_wide_structure_stop() -> None:
    """24 根 1h 里有一根砸出深坑，结构止损 >8% 视为崩盘，不进。"""
    now_ms = START + 50 * altcoin.DAY_MS
    d1, h1, m1 = ambush_frames(now_ms, deep_low=True)
    assert altcoin.evaluate_ambush(d1, h1, m1, altcoin.config(), now_ms) is None


def test_ambush_can_be_disabled() -> None:
    now_ms = START + 50 * altcoin.DAY_MS
    d1, h1, m1 = ambush_frames(now_ms)
    cfg = altcoin.config({"ambush": {"enabled": False}})
    assert altcoin.evaluate_ambush(d1, h1, m1, cfg, now_ms) is None


def test_ambush_margin_is_fixed_ten_percent() -> None:
    """埋伏不看风险预算：保证金固定 10% 权益，杠杆单独给（3x）。"""
    snap = {"equity_usdt": 100.0, "available_margin_usdt": 100.0}
    plan = altcoin._notional_and_levels(
        snap, 100.0, 0.0, altcoin.config(), sl_price=98.0,
        fixed_margin_pct=0.10, leverage=3,
    )
    assert plan["margin"] == pytest.approx(10.0)
    assert plan["notional"] == pytest.approx(30.0)
    assert plan["leverage"] == 3
    assert plan["sl_price"] == pytest.approx(98.0)
    assert plan["tp_price"] is None


def test_history_only_returns_fills_after_last_reset(tmp_path, monkeypatch) -> None:
    """历史明细只认最后一条 RESET 之后的成交，并按新→旧返回。"""
    path = tmp_path / "fills.jsonl"
    rows = [
        {"event": "FILL", "ts_ms": 1, "symbol": "OLDUSDT", "realized_pnl_usdt": 9.0},
        {"event": "RESET", "ts_ms": 2, "cash_usdt": 100.0, "reason": "第一轮"},
        {"event": "FILL", "ts_ms": 3, "symbol": "AAAUSDT", "realized_pnl_usdt": 0.0, "fee_usdt": 0.1},
        {"event": "FILL", "ts_ms": 4, "symbol": "BBBUSDT", "realized_pnl_usdt": -0.3, "fee_usdt": 0.2},
        {"event": "RESET", "ts_ms": 5, "cash_usdt": 100.0, "reason": "第二轮"},
        {"event": "FILL", "ts_ms": 6, "symbol": "CCCUSDT", "realized_pnl_usdt": 1.5, "fee_usdt": 0.3},
        {"event": "FILL", "ts_ms": 7, "symbol": "DDDUSDT", "realized_pnl_usdt": -0.5, "fee_usdt": 0.4},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(altcoin, "FILLS_PATH", path)

    out = altcoin.history()
    assert out["count"] == 2
    assert out["reset"]["reason"] == "第二轮"
    assert [f["symbol"] for f in out["fills"]] == ["DDDUSDT", "CCCUSDT"]
    assert out["realized_usdt"] == pytest.approx(1.0)
    assert out["fees_usdt"] == pytest.approx(0.7)
    assert out["truncated"] is False
    assert altcoin.history(limit=1)["truncated"] is True
