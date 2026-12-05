"""src/web/bot.py — 群消息监听：@砂糖子 或发「仓位」就回一张仓位卡。

链路：
    lark-cli event consume im.message.receive_v1 --as bot   （长连接，NDJSON）
      → 命中关键词或 @机器人
      → 发一张交互卡片
      → 在 detail_refresh_s 窗口内每 detail_interval_s 原地 patch 同一张

飞书卡片没有 WebSocket，所谓"实时"只能靠服务端不断重绘同一条消息（14 天内、
单卡 ≤30KB）。重绘窗口到期就停在最后一帧，不会无限刷。

本模块只管纯逻辑，进程由 src/web/app.py 的 bot_loop 拉起；也可单独跑：
    python -m src.web.bot            # 前台监听，Ctrl+C 退出
    python -m src.web.bot --debug    # 额外打印每条原始事件
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_KEYWORDS = ("仓位", "持仓", "详情", "卡片")
LIVE_WORDS = ("实盘", "真钱", "交易所")
PAPER_WORDS = ("模拟", "演练", "纸面")

# 同一个群里只允许一条刷新线程，新请求会顶掉旧的，避免两张卡同时跳
_refresh_lock = threading.Lock()
_active_refresh: dict[str, threading.Event] = {}
_seen_ids: list[str] = []


def _seen_before(message_id: str) -> bool:
    """事件可能重投，同一 message_id 只回一次。"""
    if not message_id:
        return False
    if message_id in _seen_ids:
        return True
    _seen_ids.append(message_id)
    del _seen_ids[:-50]
    return False


def should_reply(event: dict[str, Any], *, keywords: tuple[str, ...], chats: set[str]) -> bool:
    """只认人发的、且限定在指定群（p2p 不限），@机器人 或含关键词即触发。"""
    if str(event.get("sender_type") or "") == "bot":
        return False
    if str(event.get("chat_type") or "") != "p2p" and chats:
        if str(event.get("chat_id") or "") not in chats:
            return False
    if _seen_before(str(event.get("message_id") or event.get("id") or "")):
        return False
    if event.get("mentions"):
        return True
    text = str(event.get("content") or "")
    return any(word in text for word in keywords)


def request_scope(event: dict[str, Any]) -> str:
    """「仓位」回两段；「仓位 实盘」只回实盘；「仓位 模拟」只回模拟盘。"""
    text = str(event.get("content") or "")
    wants_live = any(word in text for word in LIVE_WORDS)
    wants_paper = any(word in text for word in PAPER_WORDS)
    if wants_live and not wants_paper:
        return "live"
    if wants_paper and not wants_live:
        return "paper"
    return "both"


def _start_refresh(
    *,
    notifier: Any,
    slot: str,
    message_id: str,
    interval: float,
    refresh_s: float,
    render: Callable[[], dict[str, Any]],
) -> None:
    with _refresh_lock:
        old = _active_refresh.pop(slot, None)
        if old is not None:
            old.set()
        stop = threading.Event()
        _active_refresh[slot] = stop

    def _loop() -> None:
        deadline = time.time() + refresh_s if refresh_s > 0 else 0.0
        while not stop.wait(interval):
            if deadline and time.time() >= deadline:
                break
            try:
                notifier.patch_card(message_id, render())
            except Exception:  # 重绘失败不影响监听，下一拍再试
                continue
        with _refresh_lock:
            if _active_refresh.get(slot) is stop:
                _active_refresh.pop(slot, None)

    threading.Thread(target=_loop, name=f"card-refresh-{slot}", daemon=True).start()


def reply_with_card(
    event: dict[str, Any],
    *,
    notifier: Any,
    render: Callable[[], dict[str, Any]],
    interval: float,
    refresh_s: float,
    slot: str = "",
) -> dict[str, Any]:
    """发卡；成功则挂一个限时重绘线程。返回发送结果字典，不抛异常。"""
    chat_id = str(event.get("chat_id") or "")
    out = notifier.send_card(render(), chat_id)
    message_id = str(out.get("message_id") or "")
    if out.get("ok") and message_id and interval > 0 and refresh_s > 0:
        _start_refresh(
            notifier=notifier,
            slot=slot or chat_id,
            message_id=message_id,
            interval=interval,
            refresh_s=refresh_s,
            render=render,
        )
    return out


def reply_with_cards(
    event: dict[str, Any],
    *,
    notifier: Any,
    renders: dict[str, Callable[[], dict[str, Any]]],
    interval: float,
    refresh_s: float,
    scope: str | None = None,
) -> dict[str, dict[str, Any]]:
    """按关键词回一段或两段卡片：模拟盘在前、实盘在后（PRODUCT.md 通道分离）。"""
    picked = request_scope(event) if scope is None else scope
    names = ("paper", "live") if picked == "both" else (picked,)
    chat_id = str(event.get("chat_id") or "")
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        render = renders.get(name)
        if render is None:
            continue
        # 刷新槽按「群 + 账本」分键，否则后发的那张卡会把前一张的重绘线程顶掉
        out[name] = reply_with_card(
            event, notifier=notifier, render=render,
            interval=interval, refresh_s=refresh_s, slot=f"{chat_id}:{name}",
        )
    return out


# ---------------------------------------------------------------- 单独运行


def main(argv: list[str] | None = None) -> int:
    import argparse
    import subprocess

    ap = argparse.ArgumentParser(prog="python -m src.web.bot", description="群里 @机器人 回仓位卡")
    ap.add_argument("--debug", action="store_true", help="打印每条原始事件")
    args = ap.parse_args(argv)

    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from src.web.app import (  # 延迟导入：避免 app 反向依赖本模块时循环
        _notify_cfg,
        _public_url,
        NOTIFIER,
        live_payload,
        paper_payload,
    )
    from src.web.notify import build_detail_card, build_live_card

    cfg = _notify_cfg()
    keywords = tuple(str(k) for k in (cfg.get("detail_keywords") or DEFAULT_KEYWORDS))
    chats = {str(cfg.get("detail_chat_id") or "").strip(), str(cfg.get("chat_id") or "").strip()} - {""}
    interval = float(cfg.get("detail_interval_s") or 30)
    refresh_s = float(cfg.get("detail_refresh_s") or 0)

    def render_paper() -> dict[str, Any]:
        return build_detail_card(paper=paper_payload(), url=_public_url())

    def render_live() -> dict[str, Any]:
        live = live_payload()
        return build_live_card(live=live, watch=live.get("watch") or {}, url=_public_url())

    renders = {"paper": render_paper, "live": render_live}

    print(f"监听中：群 {chats or '不限'}，关键词 {keywords}，重绘 {refresh_s:.0f}s / {interval:.0f}s")
    while True:
        proc = subprocess.Popen(
            [NOTIFIER.cli_path, "event", "consume", "im.message.receive_v1", "--as", "bot"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if args.debug:
                    print(json.dumps(event, ensure_ascii=False))
                if not should_reply(event, keywords=keywords, chats=chats):
                    continue
                outs = reply_with_cards(
                    event, notifier=NOTIFIER, renders=renders, interval=interval, refresh_s=refresh_s
                )
                print(
                    f"{time.strftime('%H:%M:%S')} 回卡 "
                    + " ".join(
                        f"{'模拟' if k == 'paper' else '实盘'} ok={o.get('ok')} mid={o.get('message_id')}"
                        for k, o in outs.items()
                    )
                )
        except KeyboardInterrupt:
            proc.terminate()
            return 0
        finally:
            if proc.poll() is None:
                proc.terminate()
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
