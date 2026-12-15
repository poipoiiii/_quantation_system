"""均线突破提醒（纯函数，不触网）：15m 上穿 MA20 + 1h 多头 + 量比 + 不追高。"""

from __future__ import annotations

import pandas as pd

from src.web import altalert

TF = 900_000
H1 = 3_600_000


def make_15m(now_ms: int, n: int = 100, last_vol: float = 30.0, last_close: float = 101.2,
             prev_close: float = 99.8) -> pd.DataFrame:
    rows = []
    for i in range(n):
        t = now_ms - (n - i) * TF
        if i < 70:
            c = 99.0
        elif i < n - 2:
            c = 100.0
        elif i == n - 2:
            c = prev_close
        else:
            c = last_close
        o = 99.0 if i < 70 else 100.0
        if i == n - 2:
            o = 100.0
        if i == n - 1:
            o = prev_close
        rows.append({
            "open_time": t,
            "open": o,
            "high": max(o, c) + 0.1,
            "low": min(o, c) - 0.2,
            "close": c,
            "volume": last_vol if i == n - 1 else 10.0,
        })
    return pd.DataFrame(rows)


def make_1h(now_ms: int, n: int = 100, up: bool = True) -> pd.DataFrame:
    rows = []
    for i in range(n):
        t = now_ms - (n - i) * H1
        if up:
            c = 90.0 + max(i - 69, 0) * 0.5
        else:
            c = 110.0 - max(i - 69, 0) * 0.5
        rows.append({
            "open_time": t,
            "open": c - 0.1,
            "high": c + 0.2,
            "low": c - 0.2,
            "close": c,
            "volume": 10.0,
        })
    return pd.DataFrame(rows)


def test_ma_breakout_accepted() -> None:
    now = 1_700_000_000_000
    sig = altalert.evaluate(
        "TESTUSDT", make_15m(now), make_1h(now), {"change_pct": 12.0, "quote_vol_usdt": 8e6},
        {}, now,
    )
    assert sig is not None
    assert sig["symbol"] == "TESTUSDT"
    assert sig["stop"] < sig["price"] < sig["tp1"] < sig["tp2"]
    assert sig["vol_ratio"] >= 2.0
    assert sig["dist_ma"] <= 0.03


def test_ma_breakout_rejects_low_volume() -> None:
    now = 1_700_000_000_000
    assert altalert.evaluate("TESTUSDT", make_15m(now, last_vol=15.0), make_1h(now), {}, {}, now) is None


def test_ma_breakout_rejects_extended() -> None:
    now = 1_700_000_000_000
    assert altalert.evaluate("TESTUSDT", make_15m(now, last_close=107.0), make_1h(now), {}, {}, now) is None


def test_ma_breakout_rejects_downtrend_1h() -> None:
    now = 1_700_000_000_000
    assert altalert.evaluate("TESTUSDT", make_15m(now), make_1h(now, up=False), {}, {}, now) is None


def test_ma_breakout_rejects_no_24h_breakout() -> None:
    now = 1_700_000_000_000
    frame = make_15m(now, last_close=100.0)
    assert altalert.evaluate("TESTUSDT", frame, make_1h(now), {}, {}, now) is None


def test_ma_breakout_rejects_change_out_of_range() -> None:
    now = 1_700_000_000_000
    frame, trend = make_15m(now), make_1h(now)
    assert altalert.evaluate("TESTUSDT", frame, trend, {"change_pct": 2.0}, {}, now) is None
    assert altalert.evaluate("TESTUSDT", frame, trend, {"change_pct": 60.0}, {}, now) is None


def test_alert_cooldown_and_hourly_cap(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(altalert, "ALERT_STATE", tmp_path / "alerts.json")
    monkeypatch.setattr(altalert, "ALERT_LOG", tmp_path / "alerts.jsonl")
    sigs = [
        {"symbol": "AAAUSDT", "vol_ratio": 5.0},
        {"symbol": "BBBUSDT", "vol_ratio": 4.0},
    ]
    monkeypatch.setattr(altalert, "scan", lambda client, cfg, now: (sigs, []))
    cfg = {"alert": {"enabled": True, "cooldown_s": 14400, "max_per_hour": 1}}
    sent: list[str] = []

    def notice(sig):
        sent.append(sig["symbol"])
        return True

    t0 = 1_700_000_000_000
    res = altalert.scan_and_alert(None, cfg, t0, notice)
    assert res["sent"] == ["AAAUSDT"]
    # 一小时后：AAA 还在 4 小时冷却里，BBB 补发
    res2 = altalert.scan_and_alert(None, cfg, t0 + 3_600_000, notice)
    assert res2["sent"] == ["BBBUSDT"]
