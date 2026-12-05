"""消息面裁判：逐标的独立判断、压缩留档、逆势半仓、失败放行。"""

import json

import pytest

from src.web import news_gate


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path_factory):
    monkeypatch.setattr(news_gate, "_save_snapshot", lambda *a, **k: None)  # 别写进 data/meta
    monkeypatch.setattr(
        news_gate, "JUDGEMENT_PATH", tmp_path_factory.mktemp("gate") / "judgements.jsonl"
    )
    monkeypatch.setattr(
        news_gate, "FORECAST_PATH", tmp_path_factory.mktemp("gate") / "forecasts.json"
    )
    news_gate.reset_caches()
    yield
    news_gate.reset_caches()


def _news_fetch(items):
    return lambda cfg: [
        {"ts": t, "stamp": i, "text": text, "sender": "田所浩二", "kind": "news"}
        for i, (t, text) in enumerate(items)
    ]


def test_disabled_makes_no_calls(monkeypatch):
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        raise AssertionError("未启用时不该取新闻")

    monkeypatch.setattr(news_gate, "fetch_news", boom)
    out = news_gate.assess("BTCUSDT", "BUY", {}, {"enabled": False})
    assert out["opposed"] is False and called["n"] == 0
    assert news_gate.market({"enabled": False})["bias"] == "neutral"


def test_each_symbol_judged_separately(monkeypatch):
    """同一批资讯，不同标的必须各自给出方向与理由，不能一个结论套所有。"""
    monkeypatch.setattr(news_gate, "fetch_news", _news_fetch([
        ("2026-12-04 22:00", "[NEWS] 英伟达财报延迟，AI 板块承压"),
        ("2026-12-04 22:05", "[NEWS] 央行增持黄金，避险升温"),
    ]))
    seen: list[str] = []

    def fake_ask(cfg, system, user):
        seen.append(user)
        if "NVDAUSDT" in user:
            return {"score": -0.8, "confidence": 0.8, "reason": "22:00 英伟达财报延迟，AI 板块承压"}
        return {"score": 0.6, "confidence": 0.8, "reason": "22:05 央行增持黄金，避险升温"}

    monkeypatch.setattr(news_gate, "_ask", fake_ask)
    a = news_gate.assess("NVDAUSDT", "BUY", {"rank": 23}, {"enabled": True})
    b = news_gate.assess("XAUUSDT", "BUY", {"rank": 3}, {"enabled": True})
    assert a["opposed"] and a["action"] == "half"      # 逆势 → 半仓
    assert b["opposed"] is False                        # 顺向 → 全额
    assert "英伟达" in a["reason"] and "黄金" in b["reason"]
    assert len(seen) == 2                                # 不是一个批次一个结论


def test_same_symbol_reuses_judgement(monkeypatch):
    monkeypatch.setattr(news_gate, "fetch_news", _news_fetch([("2026-12-04 22:00", "[NEWS] 横盘")]))
    calls = {"n": 0}

    def fake_ask(cfg, system, user):
        calls["n"] += 1
        return {"score": -0.5, "confidence": 0.7, "reason": "偏空"}

    monkeypatch.setattr(news_gate, "_ask", fake_ask)
    first = news_gate.assess("BTCUSDT", "SELL", {}, {"enabled": True})
    second = news_gate.assess("BTCUSDT", "SELL", {}, {"enabled": True})
    assert first["opposed"] is False        # 空头遇到偏空 = 顺向
    assert second["cached"] is True and calls["n"] == 1


def test_compress_strips_links_dedupes_truncates():
    items = [
        {"ts": "a", "text": "  [NEWS] 美联储   讲话 https://x.co/1 偏鹰  ", "kind": "news"},
        {"ts": "b", "text": "[NEWS] 美联储 讲话 https://x.co/2 偏鹰", "kind": "news"},
        {"ts": "c", "text": "x" * 400, "kind": "news"},
    ]
    out = news_gate._compress(items, {"item_chars": 40, "prompt_items": 5})
    assert len(out) == 2
    assert "http" not in out[0]["text"]
    assert len(out[1]["text"]) == 40


def test_kind_splits_news_and_bot():
    assert news_gate._kind("[NEWS] 非农数据超预期") == "news"
    assert news_gate._kind("【平仓】BTCUSDT 已实现 -3.2") == "bot"
    assert news_gate._kind("本周复盘：胜率 42%") == "bot"
    assert news_gate._kind("随便一句闲聊") == ""


def test_fetch_failure_fails_open_and_is_reported(monkeypatch):
    def boom(cfg):
        raise RuntimeError("无法执行 lark-cli：FileNotFoundError")

    monkeypatch.setattr(news_gate, "fetch_news", boom)
    out = news_gate.assess("BTCUSDT", "BUY", {}, {"enabled": True, "fail_open": True})
    assert out["opposed"] is False
    assert "取新闻失败" in out["reason"] and "lark-cli" in out["reason"]
    assert news_gate.market({"enabled": True})["score"] is None


def test_fail_closed_uses_opposed_action(monkeypatch):
    def boom(cfg):
        raise RuntimeError("boom")

    monkeypatch.setattr(news_gate, "fetch_news", boom)
    out = news_gate.assess("BTCUSDT", "BUY", {}, {"enabled": True, "fail_open": False, "opposed_action": "block"})
    assert out["opposed"] is True and out["action"] == "block"


def test_market_bias_and_reason(monkeypatch):
    monkeypatch.setattr(news_gate, "fetch_news", _news_fetch([("2026-12-04 22:00", "[NEWS] 非农负增长")]))
    monkeypatch.setattr(
        news_gate, "_ask",
        lambda cfg, system, user: {"score": -0.6, "confidence": 0.7, "reason": "非农负增长"},
    )
    out = news_gate.market({"enabled": True, "block_below": -0.3})
    assert out["bias"] == "bearish" and out["score"] == -0.6


def test_low_confidence_treated_neutral(monkeypatch):
    monkeypatch.setattr(news_gate, "fetch_news", _news_fetch([("2026-12-04 22:00", "[NEWS] 无关")]))
    monkeypatch.setattr(
        news_gate, "_ask",
        lambda cfg, system, user: {"score": -0.9, "confidence": 0.0, "reason": "没把握"},
    )
    out = news_gate.assess("BTCUSDT", "BUY", {}, {"enabled": True})
    assert out["opposed"] is False


def test_judgement_logged_once_per_fresh_call(monkeypatch, tmp_path):
    """每次新判断落一行（缓存命中不落），调阈值前先有顺/逆的对照数据。"""
    path = tmp_path / "judgements.jsonl"
    monkeypatch.setattr(news_gate, "JUDGEMENT_PATH", path)
    monkeypatch.setattr(news_gate, "fetch_news", _news_fetch([("2026-12-04 22:00", "[NEWS] 非农负增长")]))
    monkeypatch.setattr(
        news_gate, "_ask",
        lambda cfg, system, user: {"score": -0.5, "confidence": 0.7, "reason": "非农负增长"},
    )
    news_gate.assess("BTCUSDT", "BUY", {"rank": 66, "atr_pct": 0.021}, {"enabled": True})
    news_gate.assess("BTCUSDT", "BUY", {"rank": 66}, {"enabled": True})  # 缓存命中，不再写
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["symbol"] == "BTCUSDT" and rec["opposed"] is True
    assert rec["rank"] == 66 and rec["score"] == -0.5


def test_forecast_settle_and_accuracy(monkeypatch):
    """整点保底：落预测 → 回填真实收益 → 给出命中率/多空均值/秩相关。"""
    import pandas as pd

    t0 = 1_796_400_000_000 - (1_796_400_000_000 % 3_600_000)   # 对齐到整点
    monkeypatch.setattr(news_gate, "fetch_news", _news_fetch([("2026-12-04 22:00", "[NEWS] 非农负增长")]))
    monkeypatch.setattr(
        news_gate, "_ask",
        lambda cfg, system, user: {"score": -0.5, "confidence": 0.8, "reason": "偏空"},
    )

    fresh = news_gate.forecast(["BTCUSDT"], {"enabled": True}, {"BTCUSDT": 100.0}, now=t0 / 1000)
    assert len(fresh) == 1 and fresh[0]["ret_1h"] is None and fresh[0]["price"] == 100.0

    class FakeClient:
        def fetch_recent_klines(self, symbol, interval, start_ms, end_ms):
            closes = {t0: 101.0, t0 + 3 * 3_600_000: 104.0, t0 + 23 * 3_600_000: 120.0}
            return pd.DataFrame(
                [{"open_time": t, "open": c, "high": c, "low": c, "close": c, "volume": 1.0}
                 for t, c in sorted(closes.items())]
            )

    done = news_gate.settle(FakeClient(), now=(t0 / 1000) + 25 * 3600)
    assert done["filled"] == 3

    rows = news_gate._load_forecasts()
    assert rows[0]["ret_1h"] == 0.01 and rows[0]["ret_4h"] == 0.04 and rows[0]["ret_24h"] == 0.2

    acc = news_gate.accuracy()["horizons"]
    assert acc["1h"]["n"] == 1
    assert acc["1h"]["hit_rate"] == 0.0          # 预测偏空（-0.5）但收益为正 → 未命中
    assert acc["24h"]["mean_ret_short"] == 0.2


def test_driver_message_quotes_per_symbol_gate():
    """开仓推送要写清每个标的自己的判断，并标出逆势半仓。"""
    from src.web.notify import build_driver_message

    text = build_driver_message(
        trigger="定时对齐",
        reason="截面时点变化",
        ts_text="12-04 23:00:00",
        actions=[
            {
                "symbol": "BTCUSDT", "action": "OPEN", "side": "SELL", "quantity": 0.1,
                "price": 51_000, "leverage": 8, "tp_price": 45_000, "sl_price": 53_000,
                "gate": {"score": -0.6, "confidence": 0.7, "items": 8, "ts_ms": 0,
                         "opposed": False, "reason": "非农负增长，BTC 承压"},
            },
            {
                "symbol": "NVDAUSDT", "action": "OPEN", "side": "BUY", "quantity": 3,
                "price": 140, "leverage": 5, "tp_price": 160, "sl_price": 130,
                "gate": {"score": -0.8, "confidence": 0.8, "items": 8, "ts_ms": 0,
                         "opposed": True, "reason": "22:00 英伟达财报延迟"},
            },
        ],
        guard_fills=[],
        errors=[],
        notes=[],
        account={"equity_usdt": 500},
    )
    assert "消息面 · DeepSeek 逐标的判断" in text
    assert "顺向 · 全额 -0.60" in text and "非农负增长，BTC 承压" in text
    assert "逆势 · 半仓 -0.80" in text and "英伟达财报延迟" in text


def test_flip_message_states_direction_and_effect():
    from src.web.notify import build_gate_message

    text = build_gate_message(
        {"bias": "bullish", "score": 0.45, "confidence": 0.7, "items": 8,
         "reason": "ETF 净流入、风险偏好回升", "ts_ms": 0},
        "bearish",
        "half",
    )
    assert "偏空 → **偏多**" in text
    assert "+0.45" in text and "样本 8 条" in text
    assert "逆着偏多的开仓减半" in text
