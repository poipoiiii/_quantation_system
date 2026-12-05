"""src/web/card.py — 按需推送「仓位详情」卡片（飞书交互卡片）。

飞书卡片不是网页，卡片里嵌不了 WebSocket；"活"卡片只有一种实现：
先发一张，再用 `im messages patch` 每隔 N 秒重绘同一张（14 天内可改，单卡 ≤30KB）。
所以这里只有两条路径——发一张（默认）、发完后按 `--every` 原地重绘。

不挂任何定时任务：没有人执行就不会推，避免日常刷屏。

    python -m src.web.card                      # 发一张就结束
    python -m src.web.card --every 20           # 发一张后每 20 秒重绘，Ctrl+C 停
    python -m src.web.card --every 20 --times 10
    python -m src.web.card --print              # 只打印卡片 JSON，不发送
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.web.app import load_config, paper_payload  # noqa: E402
from src.web.notify import FeishuNotifier, build_detail_card  # noqa: E402


def _notify_cfg() -> dict[str, Any]:
    cfg = load_config().get("notify") or {}
    return cfg if isinstance(cfg, dict) else {}


def render(url: str) -> dict[str, Any]:
    """现取一次账本快照拼卡片：每次重绘都是当前状态，不用缓存旧数据。"""
    return build_detail_card(paper=paper_payload(), url=url)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m src.web.card", description="按需推送仓位详情卡片")
    ap.add_argument("--chat-id", default="", help="目标群；默认读 config.notify.detail_chat_id")
    ap.add_argument("--every", type=float, default=0.0, help="重绘间隔秒；0 = 只发一张")
    ap.add_argument("--times", type=int, default=0, help="重绘次数；0 = 一直刷到 Ctrl+C")
    ap.add_argument("--print", dest="dump", action="store_true", help="只打印卡片 JSON，不发送")
    args = ap.parse_args(argv)

    cfg = _notify_cfg()
    chat_id = (args.chat_id or str(cfg.get("detail_chat_id") or "")).strip()
    url = str(cfg.get("public_url") or "").strip()

    if args.dump:
        print(json.dumps(render(url), ensure_ascii=False, indent=2))
        return 0
    if not chat_id:
        print("config.notify.detail_chat_id 未配置，且没给 --chat-id", file=sys.stderr)
        return 2

    notifier = FeishuNotifier(
        chat_id=chat_id,
        identity=str(cfg.get("identity") or "bot"),
        cli_path=str(cfg.get("cli_path") or ""),
    )
    sent = notifier.send_card(render(url), chat_id)
    if not sent.get("ok"):
        print(f"发送失败：{sent.get('error') or sent.get('detail') or sent.get('skipped')}", file=sys.stderr)
        return 3
    message_id = str(sent.get("message_id") or "")
    print(f"已发送 message_id={message_id or '—'}")
    if args.every <= 0:
        return 0
    if not message_id:
        print("回包里没有 message_id，无法原地重绘", file=sys.stderr)
        return 4

    done = 0
    try:
        while args.times <= 0 or done < args.times:
            time.sleep(args.every)
            out = notifier.patch_card(message_id, render(url))
            done += 1
            if not out.get("ok"):
                print(f"第 {done} 次重绘失败：{out.get('error') or out.get('detail')}", file=sys.stderr)
                continue
            print(f"第 {done} 次重绘 ok")
    except KeyboardInterrupt:
        print("\n已停止重绘")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
