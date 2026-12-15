"""follow.py — 跟随飞书群机器人「田所浩二」的建仓 / 加仓 / 减仓 / 清仓 / 移动止损播报。

本地模型已停用，实盘动作的唯一来源是群里机器人的卡片消息。本模块只负责三件事：
1. 用 lark-cli 以用户身份读群消息（机器人所在的是外部群，应用机器人读不到）；
2. 把卡片解析成结构化动作（标的、方向、开仓价、止损、止盈、减仓比例）；
3. 维护「已处理消息」与「当前机器人保护价」两份状态。

真正的下单在 src/web/app.py 的 follow_tick 里执行（模块本身不依赖看板层，
避免 follow ↔ app 循环导入）。

纪律：
- 消息先记账后执行（at-most-once）：宁可漏一笔并发告警，也不因重试把仓位开两遍；
- 启动时默认只跟「启动之后」的新消息（bootstrap_min=0），不追溯历史仓位；
- 解析不出来就丢弃并落日志，不猜方向、不猜价格；
- 本模块不写 data/paper，只写 data/live。
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = ROOT / "data" / "live" / "follow_state.json"
LOG_PATH = ROOT / "data" / "live" / "follow.jsonl"

DEFAULT: dict[str, Any] = {
    "enabled": False,
    "chat_id": "",
    "sender": "田所浩二",
    "cli_path": "lark-cli",
    "limit": 50,
    "poll_s": 20,
    "bootstrap_min": 0,      # 首次启动回看多少分钟；0 = 只跟启动后的新消息
    "max_age_s": 900,        # 超过这个时长的消息不追（服务重启/断网恢复后不补开旧仓）
    "leverage": 10,          # 机器人常用的逐仓杠杆；仍受 live_limits.max_leverage 封顶
    "reduce_fraction": 0.5,  # 减仓播报没写比例时的默认平仓比例
}

TITLE_RE = re.compile(r'<card title="([^"]+)"')
SYMBOL_RE = re.compile(r"([A-Z0-9]{2,20})-USDT-SWAP")
NUM = r"([0-9][0-9,]*(?:\.[0-9]+)?)"
ARROW = r"\s*(?:→|->|=>|至|到)\s*"
LEV_RE = re.compile(r"(\d{1,3})\s*[xX]\s*逐仓")

START_RE = re.compile(r"【启动】")
RISK_RE = re.compile(r"单笔风控\s*([0-9.]+)\s*%")
DAILY_RE = re.compile(r"日亏熔断\s*[−\-–]?\s*([0-9.]+)\s*%")
DD_RE = re.compile(r"回撤熔断\s*[−\-–]?\s*([0-9.]+)\s*%")
BAR_RE = re.compile(r"每根\s*(\d+\s*[HhDd])")
SYMBOL_LIST_RE = re.compile(r"标的\s*([A-Z0-9][A-Z0-9/、,，\s]*)")

ACTIONS: tuple[tuple[str, str], ...] = (
    ("移动止损", "stop"),
    ("移动止盈", "stop"),
    ("开仓", "open"),
    ("加仓", "add"),
    ("减仓", "reduce"),
    ("平仓", "close"),
)
# 机器人历史上有过「OKX 模拟盘 · 开仓」这种模拟盘播报，和实盘共用同一个应用与群。
# 只认带【】的实盘动作卡，避免把它的模拟盘仓位跟到真钱账户里。
ACTION_TAGS = tuple((f"【{word}】", name) for word, name in ACTIONS)


def _cfg(overrides: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULT, **(overrides or {})}


def _num(text: str) -> float:
    return float(str(text).replace(",", ""))


def _first(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text)
    return _num(match.group(1)) if match else None


def _stamp_ms(text: str) -> int:
    """lark-cli 的 create_time 形如 2026-12-10 03:06（北京时间，分钟级）。"""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(time.mktime(time.strptime(str(text), fmt)) * 1000)
        except ValueError:
            continue
    return 0


def parse_profile(text: str, ts_ms: int) -> dict[str, Any] | None:
    """解析机器人的【启动】播报，拿到它自己的风控参数。

    形如：单笔风控 3.5%｜日亏熔断 −8%｜回撤熔断 −20% / 标的 BTC｜每根 4H 收盘后决策。
    只认【启动】消息：其它卡片（尤其历史平仓单）里也出现过「单笔风控 1%」，
    拿来覆盖会把参数越读越小。
    """
    body = text or ""
    if not START_RE.search(body):
        return None
    risk = RISK_RE.search(body)
    daily = DAILY_RE.search(body)
    dd = DD_RE.search(body)
    bar = BAR_RE.search(body)
    symbols: list[str] = []
    sym_line = SYMBOL_LIST_RE.search(body)
    if sym_line:
        for raw in re.split(r"[/、,，\s]+", sym_line.group(1).strip()):
            raw = raw.strip().upper()
            if raw and re.fullmatch(r"[A-Z0-9]{2,15}", raw):
                symbols.append(raw if raw.endswith("USDT") else raw + "USDT")
    if not any((risk, daily, dd, bar, symbols)):
        return None
    return {
        "risk_pct": round(_num(risk.group(1)) / 100.0, 4) if risk else None,
        "daily_loss_pct": round(_num(daily.group(1)) / 100.0, 4) if daily else None,
        "drawdown_pct": round(_num(dd.group(1)) / 100.0, 4) if dd else None,
        "decision_bar": bar.group(1).replace(" ", "").upper() if bar else None,
        "symbols": symbols or None,
        "ts_ms": int(ts_ms or 0),
        "ts_text": time.strftime("%m-%d %H:%M", time.localtime(ts_ms / 1000)) if ts_ms else "",
    }


def profile(default: dict[str, Any] | None = None) -> dict[str, Any]:
    """机器人风控参数：config 里是兜底，群里读到【启动】后以状态文件为准。"""
    merged = {**(default or {}), **(load_state().get("profile") or {})}
    return {k: v for k, v in merged.items() if v is not None}


def parse(text: str, message_id: str, ts_ms: int) -> dict[str, Any] | None:
    """把一张动作卡解析成 {action, symbol, side, entry, sl, tp, fraction}。

    只认标题里出现动作词的卡片；资讯 / 研判 / 日报一律返回 None。
    """
    body = text or ""
    title_match = TITLE_RE.search(body)
    title = title_match.group(1) if title_match else body[:60]
    if "模拟盘" in title:
        return None
    action = ""
    for tag, name in ACTION_TAGS:
        if tag in title:
            action = name
            break
    if not action:
        return None

    symbol_match = SYMBOL_RE.search(title) or SYMBOL_RE.search(body)
    if not symbol_match:
        return None
    symbol = symbol_match.group(1).upper() + "USDT"

    side = ""
    if "做多" in title or "做多" in body:
        side = "BUY"
    elif "做空" in title or "做空" in body:
        side = "SELL"
    if not side:
        return None

    clean = re.sub(r"</?card[^>]*>", " ", body)
    entry = _first(r"@\s*" + NUM, clean)
    sl: float | None = None
    tp: float | None = None
    if action == "stop":
        # 「止损收紧：45350 → 45620」「止损 45350 -> 45620」取箭头右侧的新价
        moved = re.search(r"止损[^0-9]{0,20}" + NUM + ARROW + NUM, clean)
        if moved:
            sl = _num(moved.group(2))
        else:
            sl = _first(r"止损[^0-9]{0,12}" + NUM, clean)
        tp_moved = re.search(r"止盈[^0-9]{0,20}" + NUM + ARROW + NUM, clean)
        if tp_moved:
            tp = _num(tp_moved.group(2))
        else:
            tp = _first(r"止盈[^0-9]{0,12}" + NUM, clean)
    else:
        sl = _first(r"止损\s*\*{0,2}\s*" + NUM, clean)
        tp = _first(r"止盈\s*\*{0,2}\s*" + NUM, clean)

    fraction: float | None = None
    pct = _first(r"减仓[^0-9%]{0,12}" + NUM + r"\s*%", clean) or _first(
        r"平(?:掉|仓)[^0-9%]{0,8}" + NUM + r"\s*%", clean
    )
    if pct is not None and 0 < pct <= 100:
        fraction = round(pct / 100.0, 4)
    ratio = re.search(r"(\d+)\s*/\s*(\d+)", clean)
    if fraction is None and ratio:
        try:
            fraction = round(float(ratio.group(1)) / float(ratio.group(2)), 4)
        except (ValueError, ZeroDivisionError):
            fraction = None

    lev_match = LEV_RE.search(clean)
    leverage = int(lev_match.group(1)) if lev_match else None

    return {
        "message_id": message_id,
        "ts_ms": int(ts_ms),
        "ts_text": time.strftime("%m-%d %H:%M", time.localtime(ts_ms / 1000)) if ts_ms else "",
        "action": action,
        "title": title[:80],
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "fraction": fraction,
        "leverage": leverage,
    }


def fetch(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """读群里指定发送者最近 limit 条消息，按时间升序返回 [{message_id, ts_ms, text, sender}]。"""
    chat_id = str(cfg.get("chat_id") or "").strip()
    if not chat_id:
        raise RuntimeError("未配置 follow.chat_id")
    argv = [
        str(cfg.get("cli_path") or "lark-cli"), "im", "+messages-search",
        "--chat-id", chat_id, "--query", "", "--page-size", str(int(cfg.get("limit") or 50)),
        "--as", "user",
    ]
    try:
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
    out: list[dict[str, Any]] = []
    for msg in (payload.get("data") or {}).get("messages") or []:
        who = (msg.get("sender") or {}).get("name") or ""
        if sender and who != sender:
            continue
        text = str(msg.get("content") or "").strip()
        if not text:
            continue
        out.append({
            "message_id": str(msg.get("message_id") or ""),
            "ts_ms": _stamp_ms(str(msg.get("create_time") or "")),
            "text": text,
            "sender": who,
        })
    out.sort(key=lambda x: x["ts_ms"])
    return out


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError:
        pass  # 状态落盘失败不影响本拍执行；最坏是重启后重复解析，由 seen 之外的语义去重兜底


def levels() -> dict[str, dict[str, Any]]:
    """当前机器人给各标的的保护价：{symbol: {side, sl, tp, entry, ts_ms}}。"""
    return load_state().get("levels") or {}


def set_levels(
    symbol: str,
    *,
    side: str,
    entry: float | None = None,
    sl: float | None = None,
    tp: float | None = None,
    ts_ms: int | None = None,
) -> None:
    """合并更新（只覆盖本次播报里出现的字段，未出现的保留旧值）。"""
    state = load_state()
    table = state.get("levels") or {}
    row = dict(table.get(symbol) or {})
    row["side"] = side
    if entry:
        row["entry"] = float(entry)
    if sl:
        row["sl"] = float(sl)
    if tp:
        row["tp"] = float(tp)
    row["ts_ms"] = int(ts_ms or time.time() * 1000)
    table[symbol] = row
    state["levels"] = table
    save_state(state)


def clear_levels(symbol: str) -> None:
    state = load_state()
    table = state.get("levels") or {}
    table.pop(symbol, None)
    state["levels"] = table
    save_state(state)


def claim(cfg: dict[str, Any] | None = None, *, now: float | None = None) -> list[dict[str, Any]]:
    """取出尚未处理的机器人动作，并在返回前把这批消息记为已处理。

    at-most-once：先落 seen 再执行。执行失败由 app.py 发告警，不会自动重放——
    重放一笔失败的市价单，风险远大于漏跟一笔。
    """
    cfg = _cfg(cfg)
    now = time.time() if now is None else now
    state = load_state()
    if not state.get("since_ms"):
        # 播报时间戳只到分钟：向下取整到当前分钟，否则「启动后同一分钟」的播报
        # （如 09:22:45 发、09:22:29 启动）会因为 ts_ms 早于 since 被永久跳过。
        now_ms = int(now * 1000)
        state["since_ms"] = (now_ms - now_ms % 60_000) - int(float(cfg.get("bootstrap_min") or 0) * 60_000)
        save_state(state)

    since_ms = int(state.get("since_ms") or 0)
    seen: list[str] = [str(x) for x in (state.get("seen") or [])]
    seen_set = set(seen)
    max_age_ms = float(cfg.get("max_age_s") or 900) * 1000

    fresh: list[dict[str, Any]] = []
    changed = False
    for msg in fetch(cfg):
        mid = msg["message_id"]
        if not mid or mid in seen_set:
            continue
        if msg["ts_ms"] < since_ms:
            continue
        seen_set.add(mid)
        seen.append(mid)
        changed = True
        prof = parse_profile(msg["text"], msg["ts_ms"])
        if prof:
            state["profile"] = {
                **(state.get("profile") or {}),
                **{k: v for k, v in prof.items() if v is not None},
            }
        if now * 1000 - msg["ts_ms"] > max_age_ms:
            continue  # 太旧：只记账不执行，避免断网恢复后补开一笔过期仓位
        parsed = parse(msg["text"], mid, msg["ts_ms"])
        if parsed:
            fresh.append(parsed)

    if changed:
        # 3 秒一拍，没有新消息时不写盘，避免每小时 1200 次无意义的原子写。
        state["seen"] = seen[-500:]
        state["last_poll_ms"] = int(now * 1000)
        save_state(state)
    return fresh


def record(rec: dict[str, Any], status: str, detail: str = "", extra: dict[str, Any] | None = None) -> None:
    """执行结果落盘（data/live/follow.jsonl），用于事后核对「机器人说了什么 / 我们做了什么」。"""
    row = {
        "ts_ms": int(time.time() * 1000),
        "message_id": rec.get("message_id"),
        "msg_ts_ms": rec.get("ts_ms"),
        "action": rec.get("action"),
        "symbol": rec.get("symbol"),
        "side": rec.get("side"),
        "status": status,
        "detail": detail[:400],
    }
    if extra:
        row.update(extra)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _main() -> int:
    """只读自检：打印最近可解析的动作卡，不记账、不下单。"""
    import argparse

    parser = argparse.ArgumentParser(description="跟随机器人播报（只读自检）")
    parser.add_argument("--check", action="store_true", help="只打印最近的动作卡")
    args = parser.parse_args()
    cfg = _cfg((_load_config().get("follow") or {}))
    if not args.check:
        print("本模块只提供解析与状态；执行请跑看板（uvicorn src.web.app:app）")
        return 0
    for msg in fetch(cfg):
        parsed = parse(msg["text"], msg["message_id"], msg["ts_ms"])
        if parsed:
            print(json.dumps(parsed, ensure_ascii=False))
    return 0


def _load_config() -> dict[str, Any]:
    import yaml

    try:
        return yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8")) or {}
    except OSError:
        return {}


if __name__ == "__main__":
    raise SystemExit(_main())
