"""入场消息面裁判：拉飞书群播报 → 本地压缩留档 → 逐标的交给 LLM 独立判方向。

设计约束（agents.md 的口径）：
- 只做「减半 / 拦截」，不催单：不能开新仓、不能改方向、不能加仓；
- **逐标的判断**：同一条资讯对不同标的含义不同（板块、公司事件、监管口径），
  一个全局分数套所有标的，会把「英伟达财报」写成黄金的理由，等于没判；
- 市场级方向单独判一次，只用来发「方向翻转」提醒，不参与开仓决策；
- 新闻先压缩（去重、去链接、截断）再进 prompt，同时落盘
  `data/meta/news_snapshot.json`，事后能还原「模型当时看到了什么」；
- 机器人自身的开平仓与复盘作为次要参考、权重低，不让它主导结论；
- 判断失败（取不到新闻 / 超时 / 解析失败）按 fail_open 放行；
- 结果缓存 refresh_s 秒，避免每拍都调模型。
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_PATH = ROOT / "data" / "meta" / "news_snapshot.json"
JUDGEMENT_PATH = ROOT / "data" / "meta" / "news_judgements.jsonl"

DEFAULT: dict[str, Any] = {
    "enabled": False,
    "chat_id": "",
    "sender": "",
    "limit": 40,
    "lookback_min": 240,
    "refresh_s": 300,
    "model": "deepseek-chat",
    "base_url": "https://api.deepseek.com",
    "block_below": -0.3,      # 该标的得分 ≤ 此值 = 消息面偏空
    "block_above": 0.3,       # 该标的得分 ≥ 此值 = 消息面偏多
    "opposed_action": "half",  # 逆着消息面时：half = 半仓开，block = 直接不开
    "news_only": True,        # 只把资讯类进主文；机器人自身记录另列、低权重
    "prompt_items": 20,       # 进 prompt 的条数上限（压缩后）
    "item_chars": 150,        # 单条截断字数
    "fail_open": True,
    "timeout_s": 20,
    "cli_path": "lark-cli",
}

# 资讯类标记：宏观快讯、资讯摘要
NEWS_MARKERS = ("[DIGEST]", "[CRITICAL]", "[NEWS]", "[WEEKLY]", "来源：", "资讯", "快讯", "消息面")
# 机器人自身的交易播报：不作为资讯，但作为低权重参考保留
TRADE_MARKERS = (
    "【开仓】", "【平仓】", "【加仓】", "【减仓】",
    "[动态双边]", "[动态止损]", "[移动止盈离场]", "[止损离场]", "[止盈离场]", "[开仓]", "[平仓]",
)
REVIEW_MARKERS = ("复盘", "总结", "胜率", "统计", "收益率", "净值")

MARKET_SYSTEM = """你是加密永续合约的消息面裁判，只做一件事：判断最近的市场资讯把整体风险偏好往哪个方向推。
输入：①群里的资讯（带北京时间戳）；②该群机器人自身的交易与复盘记录（次要参考，权重低，不得主导结论）。
给出 -1 到 1 的方向分：正 = 偏多/风险偏好回升，负 = 偏空/风险偏好下降，0 = 无方向性信息。
这是市场级判断，只用于提醒，不针对任何单个标的。

只输出 JSON，不要任何解释：
{"score": <-1~1>, "reason": "<30 字以内>", "confidence": <0~1>}
没有可用信息时 score 给 0、confidence 给 0。"""

SYMBOL_SYSTEM = """你是加密永续合约的「单标的消息面裁判」，每次只判一个标的。
输入三块：①群里的资讯（带北京时间戳）；②机器人自身的交易与复盘（次要参考，权重低）；③待判标的（代码、方向、现价、ATR、截面排名）。
要求：
1. 先在资讯里找出**直接或间接影响这个标的**的条目：所属板块、宏观数据、监管、公司事件、链上/资金面；
2. 与该标的无关的资讯不要硬扯；
3. 分数表示**这个标的**在消息面上的方向：正 = 偏多，负 = 偏空，0 = 消息面没给出方向；
4. reason 必须在 60 字以内点出你依据的具体资讯（含时间或关键词），不要写「整体偏空」这类空话；
5. 不要给仓位建议，只判方向。

只输出 JSON，不要任何解释：
{"score": <-1~1>, "reason": "<60 字以内，点名依据的资讯>", "confidence": <0~1>}"""

# 一次抓取 = 一次快照，所有判断共用；失败后 60 秒内不重复抓，避免逐标的把超时放大 5 倍
_SNAP: dict[str, Any] = {"ts": 0.0, "items": None, "err": "", "err_ts": 0.0}
_MARKET: dict[str, Any] = {"ts": 0.0, "result": None}
_SYMBOL: dict[str, dict[str, Any]] = {}


def _cfg(overrides: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULT, **(overrides or {})}


def _kind(text: str) -> str:
    """news = 资讯；bot = 机器人自身交易/复盘；空串 = 丢弃。"""
    if any(m in text for m in TRADE_MARKERS):
        return "bot"
    if any(m in text for m in REVIEW_MARKERS):
        return "bot"
    if any(m in text for m in NEWS_MARKERS):
        return "news"
    return ""


def _api_key() -> str:
    import os

    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if key:
        return key
    env = ROOT / ".env"
    if not env.exists():
        return ""
    for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("DEEPSEEK_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


def fetch_news(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """取群里指定机器人最近 lookback_min 分钟内的发言（未压缩）。

    失败要抛异常而不是静默回空：闸门取不到新闻和「群里真的没消息」是两件事，
    混在一起时推送只会说「没有取到近期播报」，没法定位是 PATH、鉴权还是群 ID。
    """
    chat_id = str(cfg.get("chat_id") or "").strip()
    if not chat_id:
        raise RuntimeError("未配置 news_gate.chat_id")
    argv = [
        str(cfg.get("cli_path") or "lark-cli"), "im", "+messages-search",
        "--chat-id", chat_id, "--query", "", "--page-size", str(int(cfg.get("limit") or 40)),
        "--as", "user",
    ]
    try:
        # 必须显式 utf-8：从 cp936 的终端起进程时，默认用系统代码页解码会把
        # lark-cli 的 UTF-8 输出解成 UnicodeDecodeError，stdout 直接变 None。
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"无法执行 {argv[0]}：{type(exc).__name__}: {exc}") from exc
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"lark-cli 输出非 JSON：{(proc.stdout or proc.stderr or '').strip()[:100]}") from exc
    if not payload.get("ok"):
        raise RuntimeError(f"lark-cli 返回失败：{json.dumps(payload, ensure_ascii=False)[:100]}")
    sender = str(cfg.get("sender") or "").strip()
    cutoff = time.time() - float(cfg.get("lookback_min") or 240) * 60
    news_only = bool(cfg.get("news_only", True))
    out: list[dict[str, Any]] = []
    for msg in (payload.get("data") or {}).get("messages") or []:
        who = (msg.get("sender") or {}).get("name") or ""
        if sender and who != sender:
            continue
        text = str(msg.get("content") or "").strip()
        if not text:
            continue
        kind = _kind(text)
        if not kind:
            continue
        if news_only and kind == "news" and not any(m in text for m in NEWS_MARKERS):
            continue
        ts_text = str(msg.get("create_time") or "")
        try:
            stamp = time.mktime(time.strptime(ts_text, "%Y-%m-%d %H:%M"))
        except Exception:
            stamp = time.time()
        if stamp < cutoff:
            continue
        out.append({"ts": ts_text, "stamp": stamp, "text": text, "sender": who, "kind": kind})
    # 搜索结果按相关度返回，不是按时间；先按时间升序，再取最近 limit 条
    out.sort(key=lambda x: x["stamp"])
    return out[-int(cfg.get("limit") or 40):]


def _compress(items: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """本地压缩：压空白、去链接、按前缀去重、单条截断、只留最近 N 条。"""
    limit_chars = int(cfg.get("item_chars") or 150)
    max_items = int(cfg.get("prompt_items") or 20)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for it in items:
        # lark-cli 会把卡片消息连标签一起返回，标题/尾部标签对判断无价值，先剔掉
        text = re.sub(r"</?card[^>]*>", " ", it["text"])
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        key = text[:40]
        if key in seen:
            continue
        seen.add(key)
        out.append({"ts": it["ts"], "text": text[:limit_chars], "kind": it["kind"]})
    return out[-max_items:]


def _log_judgement(record: dict[str, Any]) -> None:
    """逐标的判决落盘：调阈值前先有「顺/逆各自的结果」，否则只能拍脑袋。

    每行对应一次**新算出来**的判断（缓存命中不写），事后与 signals/fills 按
    symbol + ts_ms 关联，就能比较 opposed 与顺向仓位的真实表现。
    """
    try:
        JUDGEMENT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with JUDGEMENT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 留档失败不影响判断


def _save_snapshot(items: list[dict[str, Any]], now: float) -> None:
    """把「这一刻模型能看到的资讯」落盘，便于事后核对判断依据。"""
    try:
        SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_PATH.write_text(
            json.dumps(
                {"ts_ms": int(now * 1000), "count": len(items), "items": items},
                ensure_ascii=False, indent=1,
            ) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass  # 留档失败不影响判断


def snapshot(cfg: dict[str, Any], *, now: float | None = None) -> list[dict[str, Any]]:
    """压缩后的播报快照，refresh_s 内所有判断共用。"""
    now = time.time() if now is None else now
    refresh = float(cfg.get("refresh_s") or 300)
    if _SNAP["items"] is not None and now - float(_SNAP["ts"]) < refresh:
        return _SNAP["items"]
    if _SNAP["err"] and now - float(_SNAP["err_ts"]) < 60:
        raise RuntimeError(_SNAP["err"])
    try:
        items = _compress(fetch_news(cfg), cfg)
    except Exception as exc:
        _SNAP.update(err=str(exc), err_ts=now)
        _SNAP.update(items=[], ts=now)  # 别让失败的 60 秒里重复抓
        raise
    _SNAP.update(items=items, ts=now, err="", err_ts=0.0)
    _save_snapshot(items, now)
    return items


def _body(items: list[dict[str, Any]]) -> str:
    """拼 prompt 正文：资讯在前，机器人自身记录在后并标注低权重。"""
    news = [i for i in items if i["kind"] == "news"]
    bot = [i for i in items if i["kind"] == "bot"]

    def line(i: dict[str, Any]) -> str:
        return f"[{str(i['ts'])[-14:]}] {i['text']}"

    parts: list[str] = []
    if news:
        parts.append("【资讯（时间升序，[] 内为北京时间）】")
        parts.extend(line(i) for i in news)
    if bot:
        parts.append("")
        parts.append("【该机器人自身的交易与复盘（次要参考，权重低）】")
        parts.extend(line(i) for i in bot)
    return "\n".join(parts)


def _ask(cfg: dict[str, Any], system: str, user: str) -> dict[str, Any]:
    key = _api_key()
    if not key:
        raise RuntimeError("缺少 DEEPSEEK_API_KEY")
    payload = {
        "model": str(cfg.get("model") or "deepseek-chat"),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        str(cfg.get("base_url") or "https://api.deepseek.com").rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=float(cfg.get("timeout_s") or 20)) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or "{}"
    return json.loads(text)


def _bias_of(score: float, cfg: dict[str, Any]) -> str:
    if score <= float(cfg.get("block_below") or -0.3):
        return "bearish"
    if score >= float(cfg.get("block_above") or 0.3):
        return "bullish"
    return "neutral"


def market(overrides: dict[str, Any] | None = None, *, now: float | None = None) -> dict[str, Any]:
    """市场级方向，只用于「方向翻转」提醒。

    返回 {'bias','score','confidence','reason','items','ts_ms','cached'}。
    """
    cfg = _cfg(overrides)
    now = time.time() if now is None else now
    if not cfg.get("enabled"):
        return {
            "bias": "neutral", "score": None, "reason": "闸门未启用",
            "items": 0, "ts_ms": int(now * 1000), "cached": False,
        }
    refresh = float(cfg.get("refresh_s") or 300)
    cache = _MARKET.get("result")
    if cache and now - float(_MARKET["ts"]) < refresh:
        return {**cache, "cached": True}

    def done(result: dict[str, Any]) -> dict[str, Any]:
        result["ts_ms"] = int(now * 1000)
        _MARKET.update(ts=now, result=result)
        return result

    def fail(reason: str, items: int) -> dict[str, Any]:
        return done({
            "bias": "neutral", "score": None, "reason": reason,
            "items": items, "cached": False,
        })

    try:
        items = snapshot(cfg, now=now)
    except Exception as exc:
        return fail(f"取新闻失败：{exc}"[:90], 0)
    if not items:
        return fail("没有取到近期播报", 0)
    try:
        raw = _ask(cfg, MARKET_SYSTEM, _body(items))
        score = float(raw.get("score"))
        conf = float(raw.get("confidence") or 0)
        reason = str(raw.get("reason") or "")[:60]
    except Exception as exc:
        return fail(f"模型判断失败：{type(exc).__name__}", len(items))
    if conf <= 0:
        score = 0.0
    return done({
        "bias": _bias_of(score, cfg), "score": round(score, 3), "confidence": round(conf, 3),
        "reason": reason, "items": len(items), "cached": False,
    })


def _brief(symbol: str, side: str, ctx: dict[str, Any]) -> str:
    """待判标的的一行描述；整点保底没有方向，就不写多空。"""
    brief = symbol
    if side:
        brief += f" · {'做多' if side == 'BUY' else '做空'}"
    if ctx.get("price"):
        brief += f" · 现价 {float(ctx['price']):.6g}"
    if ctx.get("atr_pct") is not None:
        brief += f" · ATR {float(ctx['atr_pct']) * 100:.2f}%"
    if ctx.get("rank"):
        brief += f" · 截面排名 {ctx['rank']}"
    return brief


def _judge_symbol(cfg: dict[str, Any], symbol: str, brief: str, items: list[dict[str, Any]], now: float) -> dict[str, Any]:
    """一次 LLM 调用；失败不抛，把原因带回给调用方决定放行与否。"""
    try:
        raw = _ask(cfg, SYMBOL_SYSTEM, f"{_body(items)}\n\n【待判标的】\n{brief}")
        score = float(raw.get("score"))
        conf = float(raw.get("confidence") or 0)
        return {
            "score": 0.0 if conf <= 0 else round(score, 3),
            "confidence": round(conf, 3),
            "reason": str(raw.get("reason") or "")[:80],
            "items": len(items), "ts_ms": int(now * 1000), "failed": False,
        }
    except Exception as exc:
        return {
            "score": None, "confidence": None,
            "reason": f"模型判断失败：{type(exc).__name__}",
            "items": len(items), "ts_ms": int(now * 1000), "failed": True,
        }


def assess(
    symbol: str,
    side: str,
    ctx: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """单标的独立判断。

    返回 {'symbol','side','score','confidence','reason','opposed','action','items','ts_ms','cached'}；
    `opposed` = 方向与消息面相反，`action` 取 opposed_action（half / block）。
    """
    cfg = _cfg(overrides)
    now = time.time() if now is None else now
    if not cfg.get("enabled"):
        return {
            "symbol": symbol, "side": side, "score": None, "reason": "闸门未启用",
            "opposed": False, "action": "", "items": 0, "ts_ms": int(now * 1000), "cached": False,
        }
    ctx = ctx or {}
    refresh = float(cfg.get("refresh_s") or 300)
    cache = _SYMBOL.get(symbol.upper())
    cached = bool(cache and now - float(cache["ts"]) < refresh)

    if cached:
        judge = cache["judge"]
    else:
        try:
            items = snapshot(cfg, now=now)
        except Exception as exc:
            judge = {"score": None, "confidence": None, "reason": f"取新闻失败：{exc}"[:90],
                     "items": 0, "ts_ms": int(now * 1000), "failed": True}
        else:
            if items:
                judge = _judge_symbol(cfg, symbol, _brief(symbol, side, ctx), items, now)
            else:
                judge = {"score": None, "confidence": None, "reason": "没有取到近期播报",
                         "items": 0, "ts_ms": int(now * 1000), "failed": True}
        _SYMBOL[symbol.upper()] = {"ts": now, "judge": judge}

    score = judge.get("score")
    if judge.get("failed"):
        # 失败按 fail_open：默认放行；关掉时按 opposed_action 处理
        opposed = not cfg.get("fail_open")
    else:
        below = float(cfg.get("block_below") or -0.3)
        above = float(cfg.get("block_above") or 0.3)
        opposed = score is not None and (
            (side == "BUY" and score <= below) or (side == "SELL" and score >= above)
        )
    result = {
        "symbol": symbol, "side": side, "score": score,
        "confidence": judge.get("confidence"), "reason": judge.get("reason"),
        "opposed": opposed,
        "action": str(cfg.get("opposed_action") or "half") if opposed else "",
        "items": judge.get("items") or 0, "ts_ms": judge.get("ts_ms") or int(now * 1000),
        "cached": cached,
    }
    if not cached:
        # 只在真正算过一次时落盘：缓存命中写日志会让同一判断重复计数
        _log_judgement({
            "ts_ms": result["ts_ms"], "symbol": symbol, "side": side,
            "score": score, "confidence": result["confidence"],
            "opposed": opposed, "action": result["action"],
            "items": result["items"], "rank": ctx.get("rank"),
            "atr_pct": ctx.get("atr_pct"), "price": ctx.get("price"),
            "reason": result["reason"],
        })
    return result


# ---------------------------------------------------------------- 整点保底与事后结算
# 开仓候选不常有，光靠 assess 攒样本太慢：整点强制给白名单每个标的判一次，
# 记下分数与当时价格，之后按 1h/4h/24h 结算真实收益，才能回答「它到底准不准」。

FORECAST_PATH = ROOT / "data" / "meta" / "news_forecasts.json"
FORECAST_HORIZONS = (1, 4, 24)


def _load_forecasts() -> list[dict[str, Any]]:
    if not FORECAST_PATH.exists():
        return []
    try:
        rows = json.loads(FORECAST_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return [r for r in rows if isinstance(r, dict) and r.get("symbol") and r.get("ts_ms")]


def _save_forecasts(rows: list[dict[str, Any]]) -> None:
    try:
        FORECAST_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = FORECAST_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
        tmp.replace(FORECAST_PATH)
    except OSError:
        pass


def forecast(
    symbols: list[str],
    overrides: dict[str, Any] | None = None,
    marks: dict[str, float] | None = None,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """整点保底：不看有没有开仓候选，白名单每个标的都判一次并落盘。"""
    cfg = _cfg(overrides)
    now = time.time() if now is None else now
    if not cfg.get("enabled") or not symbols:
        return []
    try:
        items = snapshot(cfg, now=now)
    except Exception:
        return []
    if not items:
        return []
    rows = _load_forecasts()
    fresh: list[dict[str, Any]] = []
    for symbol in symbols:
        price = (marks or {}).get(symbol)
        judge = _judge_symbol(cfg, symbol, _brief(symbol, "", {"price": price}), items, now)
        if judge.get("failed") or judge.get("score") is None:
            continue
        rec = {
            "ts_ms": judge["ts_ms"], "symbol": symbol,
            "score": judge["score"], "confidence": judge["confidence"],
            "price": price, "reason": judge["reason"], "items": judge["items"],
        }
        for h in FORECAST_HORIZONS:
            rec[f"ret_{h}h"] = None
        rows.append(rec)
        fresh.append(rec)
    cutoff = int(now * 1000) - 7 * 86_400_000   # 只留最近 7 天
    _save_forecasts([r for r in rows if int(r.get("ts_ms") or 0) >= cutoff])
    return fresh


def settle(client: Any, *, now: float | None = None, span_h: int = 72) -> dict[str, int]:
    """回填已到期的 1h/4h/24h 真实收益（用 1h 收盘价，整点对齐）。"""
    now = time.time() if now is None else now
    rows = _load_forecasts()
    if not rows:
        return {"filled": 0, "pending": 0}
    now_ms = int(now * 1000)
    need = {
        r["symbol"] for r in rows
        if any(r.get(f"ret_{h}h") is None for h in FORECAST_HORIZONS)
    }
    bar_close: dict[str, dict[int, float]] = {}
    bar_open: dict[str, dict[int, float]] = {}
    for symbol in need:
        try:
            df = client.fetch_recent_klines(symbol, "1h", now_ms - span_h * 3_600_000, now_ms)
        except Exception:
            continue
        if getattr(df, "empty", True):
            continue
        stamps = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        bar_close[symbol] = {int(t.timestamp() * 1000): float(c) for t, c in zip(stamps, df["close"])}
        bar_open[symbol] = {int(t.timestamp() * 1000): float(o) for t, o in zip(stamps, df["open"])}
    filled = 0
    for rec in rows:
        closes = bar_close.get(rec["symbol"])
        if not closes:
            continue
        anchor = int(rec["ts_ms"]) - int(rec["ts_ms"]) % 3_600_000
        # 没有记录时价时用「记录所在小时那根 K 线的开盘」当入场，误差不超过一根小时线
        entry = rec.get("price") or (bar_open.get(rec["symbol"]) or {}).get(anchor)
        if not entry:
            continue
        rec["price"] = entry
        for h in FORECAST_HORIZONS:
            if rec.get(f"ret_{h}h") is not None:
                continue
            # 跨度 h 小时：取「结束于 anchor+h 小时」那根 K 线的收盘；未收盘不结算
            target = anchor + (h - 1) * 3_600_000
            if target + 3_600_000 > now_ms:
                continue
            close = closes.get(target)
            if close is None:
                continue
            rec[f"ret_{h}h"] = round(close / float(entry) - 1, 6)
            filled += 1
    if filled:
        _save_forecasts(rows)
    return {"filled": filled, "pending": sum(
        1 for r in rows for h in FORECAST_HORIZONS if r.get(f"ret_{h}h") is None
    )}


def accuracy() -> dict[str, Any]:
    """按预测周期统计：命中率（分数符号 vs 真实收益符号）、多空各自平均收益、秩相关。"""
    rows = _load_forecasts()
    out: dict[str, Any] = {"n_total": len(rows), "horizons": {}}
    for h in FORECAST_HORIZONS:
        pairs = [
            (float(r["score"]), float(r[f"ret_{h}h"]), float(r.get("confidence") or 0))
            for r in rows
            if r.get(f"ret_{h}h") is not None and r.get("score") is not None
        ]
        if not pairs:
            continue
        scored = [(s, x) for s, x, _ in pairs if s != 0]
        hits = sum(1 for s, x in scored if (s > 0) == (x > 0))
        longs = [x for s, x, _ in pairs if s > 0]
        shorts = [x for s, x, _ in pairs if s < 0]
        ic = None
        if len(scored) >= 3:
            s_ser = pd.Series([s for s, _ in scored])
            r_ser = pd.Series([x for _, x in scored])
            if s_ser.nunique() > 1 and r_ser.nunique() > 1:
                ic = round(float(s_ser.corr(r_ser, method="spearman")), 4)
        out["horizons"][f"{h}h"] = {
            "n": len(pairs),
            "hit_rate": round(hits / len(scored), 4) if scored else None,
            "mean_ret_long": round(sum(longs) / len(longs), 6) if longs else None,
            "mean_ret_short": round(sum(shorts) / len(shorts), 6) if shorts else None,
            "ic_spearman": ic,
        }
    return out


def reset_caches() -> None:
    """测试与手动刷新用：清掉快照/市场/标的判断。"""
    _SNAP.update(ts=0.0, items=None, err="", err_ts=0.0)
    _MARKET.update(ts=0.0, result=None)
    _SYMBOL.clear()
