"""src/web/notify.py — 仓位操作推送（飞书群，走 lark-cli，项目内零密钥）。

为什么走 lark-cli：src/news.py 已经用 `lark-cli im` 以用户身份读群消息，
发送复用同一条通道就不必再往仓库里放 webhook URL 或应用令牌（agents.md §4）。

纪律：
- 推送失败只落盘、不抛出：通知丢一条不能影响仓位执行；
- 只有真正产生了动作（下单 / 减仓 / 风控触发 / 失败）才推，纯定时无动作不推，
  否则每分钟一条会把群刷成噪音；
- 同一标的在 min_interval_s 内合并，避免连环减仓刷屏。
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

LARK_CLI = "lark-cli"
SEND_TIMEOUT_S = 20


def _price(value: Any) -> str:
    """价格可能是 68_900 也可能是 0.00001234，统一按有效数字输出，不丢精度。"""
    try:
        return f"{float(value):.10g}"
    except (TypeError, ValueError):
        return "—"


def _money(value: Any) -> str:
    try:
        return f"{float(value):+.2f}"
    except (TypeError, ValueError):
        return "—"


def _pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "—"


def build_driver_message(
    *,
    trigger: str,
    reason: str,
    ts_text: str,
    actions: list[dict[str, Any]],
    guard_fills: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    notes: list[str],
    account: dict[str, Any],
    exit_actions: list[dict[str, Any]] | None = None,
) -> str:
    """把一次驱动的决策拼成一条飞书消息：先说触发源，再说动作，再说账户。"""
    lines = [f"**仓位驱动 · {trigger}**", f"原因：{reason}", f"时间：{ts_text}"]

    body: list[str] = []
    for act in actions:
        name = act.get("action") or "?"
        symbol = act.get("symbol") or "?"
        if name in ("OPEN", "RESTORE"):
            body.append(
                f"· {name} {symbol} {act.get('side') or ''} "
                f"{_price(act.get('quantity'))} @ {_price(act.get('price') or act.get('mark_price'))}"
                f"，杠杆 {act.get('leverage') or '—'}x，止盈 {_price(act.get('tp_price'))}，止损 {_price(act.get('sl_price'))}"
            )
        elif name == "PROTECT":
            body.append(
                f"· PROTECT {symbol} 补挂止盈 {_price(act.get('tp_price'))} / 止损 {_price(act.get('sl_price'))}"
            )
        else:
            body.append(f"· {name} {symbol} 数量 {_price(act.get('quantity'))}")
    if body:
        lines += ["", "**仓位动作**", *body]

    # 开仓依据：每笔的 DeepSeek 逐标的判断原样贴出，
    # 分数/置信/样本数/判断时刻一个不缺，事后能核对「这笔为什么开、为什么只有半仓」。
    gate_lines: list[str] = []
    for act in actions:
        if act.get("action") != "OPEN":
            continue
        gate = act.get("gate") or {}
        if not gate:   # 闸门关闭 / 当拍没取到资讯：不提这一段，免得误导成「模型说没方向」
            continue
        if gate.get("score") is None:
            gate_lines.append(
                f"· {act.get('symbol')}：模型未给方向"
                f"（{gate.get('reason') or '—'}），按失败放行"
            )
            continue
        conf = gate.get("confidence")
        ts_ms = gate.get("ts_ms")
        when = time.strftime("%H:%M:%S", time.localtime(ts_ms / 1000)) if ts_ms else "—"
        verdict = "逆势 · 半仓" if gate.get("opposed") else "顺向 · 全额"
        gate_lines.append(
            f"· {act.get('symbol')} {act.get('side')}：{verdict} {float(gate.get('score')):+.2f}"
            f"（置信 {'—' if conf is None else f'{float(conf):.2f}'}，"
            f"样本 {gate.get('items') or 0} 条，判断于 {when}）"
            f"\n  {gate.get('reason') or '无理由'}"
        )
    if gate_lines:
        lines += ["", "**消息面 · DeepSeek 逐标的判断**", *gate_lines]

    guard_lines: list[str] = []
    for fill in guard_fills:
        label = "减仓" if fill.get("action") == "REDUCE" else "清仓"
        guard_lines.append(
            f"· {fill.get('kind')} {label} {fill.get('symbol')} "
            f"{_price(fill.get('quantity'))} @ {_price(fill.get('price'))}"
            f"，已实现 {_money(fill.get('realized_pnl_usdt'))} USDT\n  {fill.get('reason')}"
        )
    if guard_lines:
        lines += ["", "**风控触发**", *guard_lines]

    exit_lines: list[str] = []
    labels = {"TRAIL": "保本移损", "TRIM": "止盈减半", "CLOSE": "止盈清仓"}
    for act in exit_actions or []:
        tail = (
            f"止损移到 {_price(act.get('sl_price'))}"
            if act.get("action") == "TRAIL"
            else f"{_price(act.get('quantity'))} @ {_price(act.get('price'))}"
                 f"，已实现 {_money(act.get('realized_pnl_usdt'))} USDT"
        )
        exit_lines.append(
            f"· {labels.get(act.get('action'), act.get('action'))} {act.get('symbol')} {tail}"
            f"\n  {act.get('reason')}"
        )
    if exit_lines:
        lines += ["", "**持仓复核**", *exit_lines]

    if notes:
        lines += ["", "**本次未开**", *[f"· {n}" for n in notes]]

    if errors:
        lines += ["", "**失败**", *[f"· {e.get('symbol')} {e.get('action')}：{e.get('error')}" for e in errors]]

    equity = account.get("equity_usdt")
    lines += [
        "",
        "**账户**",
        f"净值 {_price(equity)} ｜ 已实现 {_money(account.get('realized_pnl'))} "
        f"｜ 未实现 {_money(account.get('unrealized_usdt'))} "
        f"｜ 收益率 {_pct(account.get('return_pct'))} "
        f"｜ 占用保证金 {_price(account.get('margin_used_usdt'))} "
        f"｜ 持仓 {len(account.get('positions') or [])}",
    ]
    return "\n".join(lines)


def build_gate_message(gate: dict[str, Any], prev_bias: str, opposed_action: str = "half") -> str:
    """消息面方向翻转提醒：只报方向与理由，不掺任何仓位建议。"""
    bias_cn = {"bearish": "偏空", "bullish": "偏多"}.get(gate.get("bias"), "中性")
    prev_cn = {"bearish": "偏空", "bullish": "偏多"}.get(prev_bias, "无记录")
    score = gate.get("score")
    conf = gate.get("confidence")
    ts_ms = gate.get("ts_ms")
    when = time.strftime("%m-%d %H:%M:%S", time.localtime(ts_ms / 1000)) if ts_ms else "—"
    if str(opposed_action) == "block":
        effect = f"影响：此后只拦 {bias_cn} 的反向开仓，另一方向照常开"
    else:
        effect = f"影响：此后逆着{bias_cn}的开仓减半，其余照常"
    head = f"{prev_cn} → **{bias_cn}**"
    if score is not None:
        head += f" {float(score):+.2f}"
    head += f" ｜ 置信 {'—' if conf is None else f'{float(conf):.2f}'} · 样本 {gate.get('items') or 0} 条 · 判断于 {when}"
    return "\n".join([
        "**消息面 · 方向翻转**",
        head,
        f"理由：{gate.get('reason') or '无理由'}",
        effect,
    ])


def build_gate_card(gate: dict[str, Any], prev_bias: str, opposed_action: str = "half") -> dict[str, Any]:
    """消息面方向翻转卡：只报方向与理由，不掺任何仓位建议。"""
    bias_cn = {"bearish": "偏空", "bullish": "偏多"}.get(gate.get("bias"), "中性")
    prev_cn = {"bearish": "偏空", "bullish": "偏多"}.get(prev_bias, "无记录")
    score = gate.get("score")
    conf = gate.get("confidence")
    ts_ms = gate.get("ts_ms")
    when = time.strftime("%m-%d %H:%M", time.localtime(ts_ms / 1000)) if ts_ms else "—"
    if str(opposed_action) == "block":
        effect = f"此后只拦{bias_cn}的反向开仓，另一方向照常开"
    else:
        effect = f"此后逆着{bias_cn}的开仓减半，其余照常"
    return build_notice_card(
        title="消息面 · 方向翻转",
        template="orange",
        fields=[
            ("前值", prev_cn),
            ("现值", bias_cn),
            ("评分", "—" if score is None else f"{float(score):+.2f}"),
            ("置信", "—" if conf is None else f"{float(conf):.2f}"),
            ("样本", f"{gate.get('items') or 0} 条"),
            ("判断于", when),
        ],
        sections=[("理由", [str(gate.get("reason") or "无理由")]), ("影响", [effect])],
        ts_text=time.strftime("%m-%d %H:%M:%S"),
    )


class FeishuNotifier:
    """lark-cli 发送器。chat_id 留空时只落盘不推送，启动阶段不炸。"""

    def __init__(
        self,
        chat_id: str = "",
        identity: str = "bot",
        enabled: bool = True,
        min_interval_s: float = 60.0,
        log_path: Path | None = None,
        cli_path: str = "",
    ) -> None:
        self.chat_id = (chat_id or "").strip()
        self.identity = identity or "bot"
        self.enabled = bool(enabled)
        self.min_interval_s = max(float(min_interval_s), 0.0)
        self.log_path = log_path
        # lark-cli 往往只装在插件目录里，不在用户终端的 PATH 上，
        # 所以允许在 config.notify.cli_path 写死绝对路径；留空则退回 PATH。
        self.cli_path = (cli_path or "").strip() or LARK_CLI
        self._last_sent: dict[str, float] = {}
        self._lock = threading.Lock()

    def available(self) -> bool:
        return bool(self.enabled and self.chat_id)

    def _log(self, record: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def changed(self, key: str, now: float | None = None) -> bool:
        """同 key 在合并窗口内只放行一次。"""
        now = time.time() if now is None else now
        with self._lock:
            last = self._last_sent.get(key, 0.0)
            if now - last < self.min_interval_s:
                return False
            self._last_sent[key] = now
            return True

    def send(self, markdown: str, key: str = "driver", chat_id: str = "") -> dict[str, Any]:
        """阻塞发送（调用方负责丢到线程里）。永远返回结果字典，不抛异常。

        chat_id 留空 = 发到 notify.chat_id（「仓位异动」）；传值则发到指定群，
        用于把资金费/成交类消息和每日复盘分开（三个群各有分工）。
        """
        cid = (chat_id or self.chat_id or "").strip()
        record: dict[str, Any] = {"ts_ms": int(time.time() * 1000), "key": key, "chat_id": cid}
        if not self.enabled or not cid:
            record.update({"ok": False, "skipped": "未配置目标群或已关闭推送"})
            self._log(record)
            return record
        argv = [
            self.cli_path, "im", "+messages-send",
            "--as", self.identity,
            "--chat-id", cid,
            "--markdown", markdown,
            "--format", "json",
        ]
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SEND_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            record.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            self._log(record)
            return record
        detail = (proc.stdout or proc.stderr or "").strip()
        ok = proc.returncode == 0
        if ok:
            try:
                ok = bool(json.loads(detail).get("ok", True))
            except json.JSONDecodeError:
                pass
        record.update({"ok": ok, "detail": detail[:600]})
        self._log(record)
        return record

    def _exec(self, argv: list[str], record: dict[str, Any]) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SEND_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            record.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            self._log(record)
            return record
        detail = (proc.stdout or proc.stderr or "").strip()
        ok = proc.returncode == 0
        if ok:
            try:
                ok = bool(json.loads(detail).get("ok", True))
            except json.JSONDecodeError:
                pass
        record.update({"ok": ok, "detail": detail[:600], "message_id": _extract_message_id(detail)})
        self._log(record)
        return record

    def send_card(self, card: dict[str, Any], chat_id: str = "") -> dict[str, Any]:
        """发一张交互卡片，返回体里带 message_id，供后续 patch 原地重绘。"""
        cid = (chat_id or self.chat_id or "").strip()
        record: dict[str, Any] = {"ts_ms": int(time.time() * 1000), "key": "card", "chat_id": cid}
        if not cid:
            record.update({"ok": False, "skipped": "未配置 chat_id"})
            self._log(record)
            return record
        argv = [
            self.cli_path, "im", "+messages-send",
            "--as", self.identity,
            "--chat-id", cid,
            "--msg-type", "interactive",
            "--content", json.dumps(card, ensure_ascii=False),
            "--format", "json",
        ]
        return self._exec(argv, record)

    def patch_card(self, message_id: str, card: dict[str, Any]) -> dict[str, Any]:
        """就地改已发出的卡片；飞书卡片不支持 WebSocket，实时性只能靠这条重绘。"""
        record: dict[str, Any] = {"ts_ms": int(time.time() * 1000), "key": "card_patch"}
        if not message_id:
            record.update({"ok": False, "skipped": "缺少 message_id"})
            self._log(record)
            return record
        body = json.dumps({"content": json.dumps(card, ensure_ascii=False)}, ensure_ascii=False)
        argv = [
            self.cli_path, "im", "messages", "patch",
            "--as", self.identity,
            "--message-id", message_id,
            "--data", body,
            "--format", "json",
        ]
        return self._exec(argv, record)


def _extract_message_id(detail: str) -> str:
    """发送回包里逗 message_id（om_ 开头），供 patch 复用。"""
    try:
        data = json.loads(detail)
    except json.JSONDecodeError:
        return ""
    stack: list[Any] = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            mid = cur.get("message_id")
            if isinstance(mid, str) and mid.startswith("om_"):
                return mid
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return ""


def _signed(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):+.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _plain(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _color(value: Any) -> str:
    try:
        return "green" if float(value) >= 0 else "red"
    except (TypeError, ValueError):
        return "grey"


def _field(label: str, value: str) -> dict[str, Any]:
    return {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}


def build_detail_card(
    *,
    paper: dict[str, Any],
    url: str = "",
    title: str = "仓位详情 · 模拟盘",
    ts_text: str = "",
) -> dict[str, Any]:
    """把 paper_payload() 拼成一张飞书交互卡片。

    只读快照，不做任何计算或补值（红线 5.10）：字段缺失就显示「—」。
    """
    positions = paper.get("positions") or []
    equity = paper.get("equity_usdt")
    ret = paper.get("return_pct")
    realized = paper.get("realized_pnl")
    unreal = paper.get("unrealized_usdt")
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "fields": [
                _field("净值", f"{_plain(equity)} USDT"),
                _field("收益率", f"<font color='{_color(ret)}'>{_pct(ret)}</font>"),
                _field("回撤", _pct(paper.get("drawdown_pct"))),
                _field("保证金占用", f"{_plain(paper.get('margin_used_usdt'))} UT"),
                _field("已实现", f"<font color='{_color(realized)}'>{_money(realized)}</font>"),
                _field("未实现", f"<font color='{_color(unreal)}'>{_money(unreal)}</font>"),
            ],
        },
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**持仓 {len(positions)} 个**"},
        },
    ]
    if not positions:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "空仓"}})
    for pos in positions:
        upl = pos.get("unrealized_usdt")
        elements.append({
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**{pos.get('symbol')} · {pos.get('side')}** "
                    f"{_price(pos.get('qty'))} @ {_price(pos.get('entry_price'))}\n"
                    f"现价 {_price(pos.get('mark_price'))} · "
                    f"浮盈 <font color='{_color(upl)}'>{_money(upl)}</font> · "
                    f"保证金 {_plain(pos.get('margin_usdt'))} UT · {_price(pos.get('leverage'))}x"
                ),
            },
        })
    sched = paper.get("scheduler") or {}
    data = sched.get("data") or {}
    newest = data.get("newest_open_ms") or 0
    lag_h = None if not newest else max(0.0, (time.time() * 1000 - (newest + 3_600_000)) / 3_600_000)
    elements += [
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"截面时点 {time.strftime('%m-%d %H:%M', time.localtime(newest / 1000)) if newest else '—'}"
                    f"（滞后 {'—' if lag_h is None else f'{lag_h:.1f} 小时'}）· "
                    f"补洞 {data.get('checked_symbols')} 标的 / 落后 {data.get('behind')} · "
                    f"成交 {paper.get('fill_count')} 笔"
                ),
            },
        },
    ]
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template="blue")


def _finish_card(
    elements: list[dict[str, Any]],
    *,
    title: str,
    url: str = "",
    ts_text: str = "",
    template: str = "blue",
) -> dict[str, Any]:
    """卡片的公共收尾：链接按钮 + 时间脚注 + 外壳。模拟/实盘两张卡共用。"""
    if url:
        elements.append({
            "tag": "action",
            "actions": [{
                "tag": "button",
                "text": {"tag": "plain_text", "content": "打开完整看板"},
                "type": "primary",
                "url": url,
            }],
        })
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": ts_text or time.strftime("%m-%d %H:%M:%S")}],
    })
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def build_trade_receipt_card(
    trades: list[dict[str, Any]],
    *,
    title: str = "实盘成交回报",
    url: str = "",
    ts_text: str = "",
) -> dict[str, Any]:
    """成交回报卡：先给「几笔 / 合计实现 / 手续费」，再逐笔列明细。"""
    labels = {"SL": "止损触发", "TP": "止盈触发", "manual": "手工/其他平仓"}
    realized = sum(float(t.get("realized") or 0) for t in trades)
    fees = sum(float(t.get("commission") or 0) for t in trades)
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "fields": [
                _field("成交", f"{len(trades)} 笔"),
                _field("合计实现", f"<font color='{_color(realized)}'>{_money(realized)}</font>"),
                _field("手续费", f"{_plain(fees)} USDT"),
            ],
        },
        {"tag": "hr"},
    ]
    for t in trades:
        side_cn = "买入" if str(t.get("side") or "").upper() in ("BUY", "LONG") else "卖出"
        elements.append(_md(
            f"**{t.get('symbol')} · {labels.get(str(t.get('source')), '成交')}** {side_cn} "
            f"{float(t.get('qty') or 0):g} @ {float(t.get('price') or 0):g}\n"
            f"实现 <font color='{_color(t.get('realized'))}'>{_money(t.get('realized'))}</font>"
            f" · 手续费 {_plain(t.get('commission'))} USDT"
        ))
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template="green")


def build_live_order_card(
    record: dict[str, Any],
    gate: dict[str, Any],
    protective: dict[str, Any],
    live: dict[str, Any],
    *,
    url: str = "",
    ts_text: str = "",
) -> dict[str, Any]:
    """手动下单回执卡：成交事实 + 新闻闸门结论 + 保护单结果，三段都不省略。"""
    acc = live.get("account") or {}
    fill = record.get("fill") or {}
    sections: list[tuple[str, list[str]]] = []
    score = gate.get("score")
    if score is None:
        sections.append(("消息面", [f"{gate.get('reason') or '无判断'}（未拦截，人工决定）"]))
    else:
        verdict = "逆势" if gate.get("opposed") else "顺向"
        conf = gate.get("confidence")
        rows = [
            f"{verdict} {float(score):+.2f} · 置信 {'—' if conf is None else f'{float(conf):.2f}'}"
            f" · 样本 {gate.get('items') or 0} 条"
        ]
        if gate.get("reason"):
            rows.append(str(gate["reason"]))
        sections.append(("消息面", rows))
    parts: list[str] = []
    for key, label in (("sl", "止损"), ("tp", "止盈")):
        got = protective.get(key) or {}
        if got:
            parts.append(f"{label} @ {_price(got.get('trigger'))}")
    notes = [str(n) for n in (protective.get("notes") or [])]
    if parts or notes:
        sections.append(("保护单", ([(" · ".join(parts))] if parts else []) + notes))
    return build_notice_card(
        title=f"实盘成交 · {record.get('symbol')} {record.get('side')}",
        template="green",
        fields=[
            ("数量", f"{record.get('quantity')}"),
            ("名义", f"{_plain(record.get('notional_usdt'))} USDT"),
            ("成交价", _price(fill.get("price")) if fill else "—"),
            ("标记价", _price(record.get("mark_price"))),
            ("状态", f"{record.get('status')}"),
            ("可用", f"{_plain(acc.get('available_usdt'))} USDT"),
        ],
        sections=sections,
        url=url,
        ts_text=ts_text,
    )


def build_live_watch_card(
    watch: dict[str, Any],
    *,
    title: str = "实盘巡检 · 保护单告警",
    url: str = "",
    ts_text: str = "",
) -> dict[str, Any]:
    """巡检告警卡：只说「缺了什么、补没补上、对账差在哪」，不掺仓位建议。"""
    ts_ms = watch.get("ts_ms")
    watched = time.strftime("%m-%d %H:%M", time.localtime(ts_ms / 1000)) if ts_ms else "—"
    items = watch.get("items") or []
    missing = [
        (item, kind) for item in items for kind in ("sl", "tp")
        if (item.get(kind) or {}).get("present") is not True
    ]
    recon = watch.get("recon") or []
    errors = watch.get("errors") or []
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "fields": [
                _field("巡检", watched),
                _field("对账源", "交易所条件单" if watch.get("source") == "exchange" else "本地登记"),
                _field("缺失", f"{len(missing)} 项"),
            ],
        },
        {"tag": "hr"},
    ]
    if not missing and not recon and not errors:
        elements.append(_md("保护单齐全，未发现缺失"))
    for item, kind in missing:
        state = item.get(kind) or {}
        text = (
            f"**{item.get('symbol')} {'止损' if kind == 'sl' else '止盈'}缺失**\n"
            f"动作 {state.get('action') or '无法补挂'}"
        )
        if state.get("reason"):
            text += f"\n{state.get('reason')}"
        elements.append(_md(text))
    for row in recon:
        elements.append(_md(
            f"**对账不一致 {row.get('symbol')}**\n"
            f"本地 {_price(row.get('local'))} / 交易所 {_price(row.get('exchange'))}"
        ))
    for err in errors:
        elements.append(_md(f"**巡检失败 {err.get('symbol') or '—'}**\n{err.get('error')}"))
    if watch.get("error"):
        elements.append(_md(f"读取失败：{watch['error']}"))
    if watch.get("note"):
        elements.append(_md(str(watch["note"])))
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template="red")


def build_driver_card(
    *,
    trigger: str,
    reason: str,
    ts_text: str,
    actions: list[dict[str, Any]],
    guard_fills: list[dict[str, Any]],
    errors: list[dict[str, Any]],
    notes: list[str],
    account: dict[str, Any],
    exit_actions: list[dict[str, Any]] | None = None,
    series: list[tuple[str, Any]] | None = None,
    url: str = "",
    title: str = "",
) -> dict[str, Any]:
    """仓位驱动卡：触发与原因在头部，动作/消息面/风控/复核分块，账户用字段网格收尾。"""
    elements: list[dict[str, Any]] = [
        {"tag": "div", "fields": [_field("触发", trigger), _field("时间", ts_text)]},
        _md(f"原因：{reason}"),
    ]

    body: list[str] = []
    for act in actions:
        name = act.get("action") or "?"
        symbol = act.get("symbol") or "?"
        if name in ("OPEN", "RESTORE"):
            body.append(
                f"· {name} {symbol} {act.get('side') or ''} "
                f"{_price(act.get('quantity'))} @ {_price(act.get('price') or act.get('mark_price'))}"
                f"，杠杆 {act.get('leverage') or '—'}x，止盈 {_price(act.get('tp_price'))}，止损 {_price(act.get('sl_price'))}"
            )
        elif name == "PROTECT":
            body.append(
                f"· PROTECT {symbol} 补挂止盈 {_price(act.get('tp_price'))} / 止损 {_price(act.get('sl_price'))}"
            )
        else:
            body.append(f"· {name} {symbol} 数量 {_price(act.get('quantity'))}")
    sections: list[tuple[str, list[str]]] = []
    if body:
        sections.append(("仓位动作", body))

    gate_lines: list[str] = []
    for act in actions:
        if act.get("action") != "OPEN":
            continue
        gate = act.get("gate") or {}
        if not gate:   # 闸门关闭 / 当拍没取到资讯：不提这一段，免得误导成「模型说没方向」
            continue
        if gate.get("score") is None:
            gate_lines.append(
                f"· {act.get('symbol')}：模型未给方向（{gate.get('reason') or '—'}），按失败放行"
            )
            continue
        conf = gate.get("confidence")
        ts_ms = gate.get("ts_ms")
        when = time.strftime("%H:%M:%S", time.localtime(ts_ms / 1000)) if ts_ms else "—"
        verdict = "逆势 · 半仓" if gate.get("opposed") else "顺向 · 全额"
        gate_lines.append(
            f"· {act.get('symbol')} {act.get('side')}：{verdict} {float(gate.get('score')):+.2f}"
            f"（置信 {'—' if conf is None else f'{float(conf):.2f}'}，"
            f"样本 {gate.get('items') or 0} 条，判断于 {when}）"
            f"\n  {gate.get('reason') or '无理由'}"
        )
    if gate_lines:
        sections.append(("消息面 · DeepSeek 逐标的判断", gate_lines))

    guard_lines: list[str] = []
    for fill in guard_fills:
        label = "减仓" if fill.get("action") == "REDUCE" else "清仓"
        guard_lines.append(
            f"· {fill.get('kind')} {label} {fill.get('symbol')} "
            f"{_price(fill.get('quantity'))} @ {_price(fill.get('price'))}"
            f"，已实现 {_money(fill.get('realized_pnl_usdt'))} USDT\n  {fill.get('reason')}"
        )
    if guard_lines:
        sections.append(("风控触发", guard_lines))

    exit_lines: list[str] = []
    labels = {"TRAIL": "保本移损", "TRIM": "止盈减半", "CLOSE": "止盈清仓"}
    for act in exit_actions or []:
        tail = (
            f"止损移到 {_price(act.get('sl_price'))}"
            if act.get("action") == "TRAIL"
            else f"{_price(act.get('quantity'))} @ {_price(act.get('price'))}"
                 f"，已实现 {_money(act.get('realized_pnl_usdt'))} USDT"
        )
        exit_lines.append(
            f"· {labels.get(act.get('action'), act.get('action'))} {act.get('symbol')} {tail}"
            f"\n  {act.get('reason')}"
        )
    if exit_lines:
        sections.append(("持仓复核", exit_lines))

    if notes:
        sections.append(("本次未开", [f"· {n}" for n in notes]))
    if errors:
        sections.append(("失败", [f"· {e.get('symbol')} {e.get('action')}：{e.get('error')}" for e in errors]))

    for heading, rows in sections:
        elements += [{"tag": "hr"}, _md(f"**{heading}**")]
        elements.append(_md("\n".join(rows)))

    positions = account.get("positions") or []
    elements += [{"tag": "hr"}, _md("**账户**")]
    elements += _equity_block(series or [], label="净值走势")
    elements.append({
        "tag": "div",
        "fields": [
            _field("净值", f"{_price(account.get('equity_usdt'))} USDT"),
            _field("收益率", f"<font color='{_color(account.get('return_pct'))}'>{_pct(account.get('return_pct'))}</font>"),
            _field("已实现", f"<font color='{_color(account.get('realized_pnl'))}'>{_money(account.get('realized_pnl'))}</font>"),
            _field("未实现", f"<font color='{_color(account.get('unrealized_usdt'))}'>{_money(account.get('unrealized_usdt'))}</font>"),
            _field("占用保证金", f"{_price(account.get('margin_used_usdt'))} USDT"),
            _field("持仓", f"{len(positions)} 个"),
        ],
    })
    used = account.get("margin_used_usdt")
    equity = account.get("equity_usdt")
    try:
        ratio = float(used) / float(equity) if float(equity) > 0 else None
    except (TypeError, ValueError):
        ratio = None
    if ratio is not None:
        elements.append(_md(
            f"保证金占用 {pct_bar(ratio)} {_price(used)} / {_price(equity)} USDT（{ratio:.0%}）"
        ))
    return _finish_card(
        elements, title=title or f"仓位驱动 · {trigger}", url=url, ts_text=ts_text, template="blue"
    )


def build_notice_card(
    *,
    title: str,
    template: str = "blue",
    fields: list[tuple[str, str]] | None = None,
    sections: list[tuple[str, list[str]]] | None = None,
    note: str = "",
    url: str = "",
    ts_text: str = "",
) -> dict[str, Any]:
    """通用通知卡骨架：顶部字段网格 + 若干分块 + 脚注。

    资金费、失败告警、保本止损这类短消息不必各写一个 builder，
    统一套这个骨架，群里所有消息的排版才是同一套。
    """
    elements: list[dict[str, Any]] = []
    if fields:
        elements.append({"tag": "div", "fields": [_field(k, v) for k, v in fields]})
    for heading, rows in sections or []:
        if elements:
            elements.append({"tag": "hr"})
        if heading:
            elements.append(_md(f"**{heading}**"))
        if rows:
            elements.append(_md("\n".join(rows)))
    if note:
        elements.append(_md(note))
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template=template)


def _live_side(side: Any) -> str:
    return "多" if str(side or "").upper() in ("LONG", "BUY") else "空"


def _dist_to_sl_pct(side: Any, mark: Any, trigger: Any) -> str:
    """距止损还有多远：正数表示还没被扫到，负数表示标记价已经穿过条件价。"""
    try:
        m = float(mark)
        t = float(trigger)
    except (TypeError, ValueError):
        return "—"
    if m <= 0:
        return "—"
    gap = (m - t) / m if _live_side(side) == "多" else (t - m) / m
    return f"{gap * 100:+.2f}%"


def _protective_label(state: dict[str, Any]) -> str:
    """有 / 缺 / 无法核对：None 是「查不到」，不能写成「缺」，否则会误导人以为止损被撤了。"""
    present = state.get("present")
    if present is True:
        return "有"
    if present is False:
        return "缺 · 巡检会补挂"
    return "? 无法核对"


def build_live_card(
    *,
    live: dict[str, Any],
    watch: dict[str, Any] | None = None,
    url: str = "",
    title: str = "仓位详情 · 实盘",
    ts_text: str = "",
) -> dict[str, Any]:
    """把 live_payload() 拼成和模拟盘同构的卡片；字段缺失一律显示「—」。

    实盘卡片是红色的（真钱区），但排版、字段顺序与模拟盘卡完全一致，
    这样群里两段消息并排出现时能一眼看出差异只在数据来源。
    """
    account = live.get("account") or {}
    positions = live.get("positions") or []
    income = live.get("today_income") or {}
    watch = watch or live.get("watch") or {}
    watch_items = {str(i.get("symbol")): i for i in (watch.get("items") or [])}
    equity = account.get("equity_usdt")
    available = account.get("available_usdt")
    unreal = account.get("unrealized_usdt")
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "fields": [
                _field("权益", f"{_plain(equity)} USDT"),
                _field("可用", f"{_plain(available)} USDT"),
                _field("未实现", f"<font color='{_color(unreal)}'>{_money(unreal)}</font>"),
                _field("已实现(UTC 当日)", f"<font color='{_color(income.get('realized'))}'>{_money(income.get('realized'))}</font>"),
                _field("手续费(UTC 当日)", _plain(income.get("commission"))),
                _field("持仓", f"{len(positions)} 个"),
            ],
        },
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**持仓 {len(positions)} 个**"},
        },
    ]
    if not positions:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "交易所无持仓"}})
    for pos in positions:
        upl = pos.get("unrealized_usdt")
        item = watch_items.get(str(pos.get("symbol"))) or {}
        sl = item.get("sl") or {}
        tp = item.get("tp") or {}
        elements.append({
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**{pos.get('symbol')} · {_live_side(pos.get('side'))}** "
                    f"{_price(pos.get('qty'))} @ {_price(pos.get('entry_price'))}\n"
                    f"标记 {_price(pos.get('mark_price'))} · "
                    f"浮盈 <font color='{_color(upl)}'>{_money(upl)}</font> · "
                    f"强平 {_price(pos.get('liq_price'))} · "
                    f"距 SL {_dist_to_sl_pct(pos.get('side'), pos.get('mark_price'), sl.get('trigger'))}\n"
                    f"条件单 SL {_protective_label(sl)}"
                    f"（{_price(sl.get('trigger'))}） / TP {_protective_label(tp)}"
                    f"（{_price(tp.get('trigger'))}）"
                ),
            },
        })
    ts_ms = watch.get("ts_ms")
    watched = time.strftime("%m-%d %H:%M", time.localtime(ts_ms / 1000)) if ts_ms else "—"
    alerts = watch.get("alerts") or []
    elements += [
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"巡检 {watched} · {'交易所对账' if watch.get('source') == 'exchange' else '本地登记对账'}"
                    f" · 告警 {len(alerts)} 条"
                    + ("" if not watch.get("error") else f"\n读取失败：{watch.get('error')}")
                ),
            },
        },
    ]
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template="red")


def _md(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _live_fields(live: dict[str, Any]) -> list[dict[str, Any]]:
    """实盘头部的两列字段；读不到账户时退化成一个说明块。"""
    if not live.get("has_keys"):
        return [_md("未配置密钥（.env 填 BINANCE_API_KEY / BINANCE_SECRET）")]
    if live.get("error"):
        return [_md(f"读取失败：{live['error']}")]
    acc = live.get("account") or {}
    inc = live.get("today_income") or {}
    today = live.get("today") or {}
    positions = live.get("positions") or []
    return [{
        "tag": "div",
        "fields": [
            _field("权益", f"{_plain(acc.get('equity_usdt'))} USDT"),
            _field("未实现", f"<font color='{_color(acc.get('unrealized_usdt'))}'>{_money(acc.get('unrealized_usdt'))}</font>"),
            _field("今日已实现", f"<font color='{_color(inc.get('realized'))}'>{_money(inc.get('realized'))}</font>"),
            _field("手续费", f"{_plain(inc.get('commission'))} USDT"),
            _field("今日下单", f"{today.get('orders')} 笔 / {_plain(today.get('notional_usdt'))} USDT"),
            _field("持仓", f"{len(positions)} 个"),
        ],
    }]


def _pos_block(positions: list[dict[str, Any]], *, price_key: str = "mark_price") -> list[dict[str, Any]]:
    """持仓逐行：第一行标的/方向/数量@成本，第二行现价与着色浮盈。"""
    out: list[dict[str, Any]] = []
    for pos in positions[:5]:
        upl = pos.get("unrealized_usdt")
        out.append(_md(
            f"**{pos.get('symbol')} · {_live_side(pos.get('side'))}** "
            f"{_price(pos.get('qty'))} @ {_price(pos.get('entry_price'))}\n"
            f"现价 {_price(pos.get(price_key))} · "
            f"浮盈 <font color='{_color(upl)}'>{_money(upl)}</font>"
        ))
    return out


_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def sparkline(values: list[Any], width: int = 24) -> str:
    """把一串净值压成等宽方块走势：手机上一眼看出方向，不用逐个读数字。

    采样点超过 width 时等距抽稀（保留首尾），点太少（<2）返回空串，
    由调用方决定是省略这一行还是不显示。
    """
    nums: list[float] = []
    for value in values:
        try:
            nums.append(float(value))
        except (TypeError, ValueError):
            continue
    if len(nums) < 2:
        return ""
    if len(nums) > width:
        step = (len(nums) - 1) / (width - 1)
        nums = [nums[round(i * step)] for i in range(width)]
    lo, hi = min(nums), max(nums)
    if hi - lo < 1e-12:
        return _SPARK_BLOCKS[0] * len(nums)
    span = hi - lo
    top = len(_SPARK_BLOCKS) - 1
    return "".join(_SPARK_BLOCKS[min(top, int((v - lo) / span * top + 0.5))] for v in nums)


def pct_bar(pct: Any, width: int = 10) -> str:
    """百分比条：占用额度、回撤这类「离上限还有多远」比数字直观。"""
    try:
        value = max(0.0, min(1.0, float(pct)))
    except (TypeError, ValueError):
        return ""
    filled = int(round(value * width))
    return "█" * filled + "░" * (width - filled)


def equity_chart(series: list[tuple[str, Any]], *, limit: int = 36) -> dict[str, Any] | None:
    """净值折线（卡片 JSON 1.0 的 chart 组件，客户端 7.1+）。

    series 是 [(标签, 数值)]；少于 2 个点返回 None，不画一条看不出趋势的假线。
    两个必须显式关掉的默认项：
    - 数据点标签：小账户权益几乎是一条水平线，点标签会全部叠在顶部（截图中那排
      「5.87225.87225…」就是它），必须 label.visible=false；
    - 0 基线：权益 30 USDT 时 0~30 的纵轴会把几美分的真实波动压成一条直线，
      所以纵轴按数据范围收紧（min/max + 15% 留白）。
    """
    values: list[dict[str, Any]] = []
    for label, value in series[-limit:]:
        try:
            values.append({"x": str(label), "y": round(float(value), 6)})
        except (TypeError, ValueError):
            continue
    if len(values) < 2:
        return None
    nums = [v["y"] for v in values]
    lo, hi = min(nums), max(nums)
    span = hi - lo
    pad = max(span * 0.25, abs(hi) * 0.0004, 1e-6)
    up = nums[-1] >= nums[0]
    return {
        "tag": "chart",
        "aspect_ratio": "2:1",
        "color_theme": "brand",
        "chart_spec": {
            "type": "line",
            "data": {"values": values},
            "xField": "x",
            "yField": "y",
            "padding": {"top": 10, "right": 14, "bottom": 6, "left": 10},
            "line": {"style": {"stroke": "#2EA121" if up else "#F54A45", "lineWidth": 2}},
            "point": {"visible": False},
            "label": {"visible": False},
            "legends": {"visible": False},
            "tooltip": {"visible": True},
            "axes": [
                {
                    "orient": "left",
                    "min": lo - pad,
                    "max": hi + pad,
                    "label": {
                        "visible": True,
                        "format": "#,##0.00",
                        "style": {"fill": "#8A8F99", "fontSize": 10},
                    },
                    "grid": {
                        "visible": True,
                        "style": {"stroke": "#ECECEC", "lineDash": [4, 4]},
                    },
                    "domainLine": {"visible": False},
                    "tick": {"visible": False},
                },
                {
                    "orient": "bottom",
                    "label": {
                        "visible": True,
                        "style": {"fill": "#8A8F99", "fontSize": 10},
                    },
                    "grid": {"visible": False},
                    "domainLine": {"visible": False},
                    "tick": {"visible": False},
                },
            ],
        },
    }


def _equity_block(series: list[tuple[str, Any]], *, label: str = "净值走势") -> list[dict[str, Any]]:
    """有图就发图；点太少时退回一行字符走势。图上方固定给一行起/高/低/现。"""
    nums: list[float] = []
    for _, value in series:
        try:
            nums.append(float(value))
        except (TypeError, ValueError):
            continue
    chart = equity_chart(series)
    if chart is not None and len(nums) >= 2:
        summary = (
            f"{label} 起 {nums[0]:.2f} / 高 {max(nums):.2f} / 低 {min(nums):.2f} / 现 {nums[-1]:.2f}"
        )
        return [_md(summary), chart]
    spark = sparkline(nums)
    return [_md(f"{label} {spark}")] if spark else []


def build_live_brief_card(
    *,
    live: dict[str, Any],
    series: list[tuple[str, Any]] | None = None,
    url: str = "",
    title: str = "实盘摘要",
    ts_text: str = "",
) -> dict[str, Any]:
    """实盘心跳卡：字段网格 + 权益折线 + 持仓块。读不到账户时只报原因。"""
    elements: list[dict[str, Any]] = _live_fields(live)
    if live.get("has_keys") and not live.get("error"):
        limits = live.get("limits") or {}
        today = live.get("today") or {}
        limit = float(limits.get("max_daily_margin") or 0)
        used = float(today.get("open_margin_usdt") or 0)
        if limit > 0:
            elements.append(_md(
                f"额度占用 {pct_bar(used / limit)} {used:.2f} / {limit:.2f} USDT（{used / limit:.0%}）"
            ))
        elements += _equity_block(series or [], label="权益走势")
        elements += _pos_block(live.get("positions") or [])
        watch = live.get("watch") or {}
        unverified = [
            i.get("symbol") for i in (watch.get("items") or [])
            if (i.get("sl") or {}).get("present") is not True
        ]
        if unverified:
            elements.append(_md(f"保护单待核 {len(unverified)} 个：{'、'.join(str(s) for s in unverified[:5])}"))
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template="red")


def build_paper_brief_card(
    *,
    paper: dict[str, Any],
    series: list[tuple[str, Any]] | None = None,
    url: str = "",
    title: str = "模拟盘摘要",
    ts_text: str = "",
) -> dict[str, Any]:
    """模拟盘心跳卡：与实盘同构，蓝色标题，单独发到模拟盘群。"""
    equity = paper.get("equity_usdt")
    ret = paper.get("return_pct")
    positions = paper.get("positions") or []
    # 只放浮盈绝对值最大的 5 个，剩下的交给链接里的完整看板
    top = sorted(positions, key=lambda p: abs(float(p.get("unrealized_usdt") or 0.0)), reverse=True)[:5]
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "fields": [
                _field("净值", f"{_plain(equity)} USDT"),
                _field("收益率", f"<font color='{_color(ret)}'>{_pct(ret)}</font>"),
                _field("回撤", _pct(paper.get("drawdown_pct"))),
                _field("成交", f"{paper.get('fill_count')} 笔"),
            ],
        },
    ]
    elements += _equity_block(series or [], label="净值走势")
    if top:
        elements += _pos_block(top)
    else:
        elements.append(_md("空仓"))
    if len(positions) > len(top):
        elements.append(_md(f"另有 {len(positions) - len(top)} 个持仓，打开看板查看"))
    return _finish_card(elements, title=title, url=url, ts_text=ts_text, template="blue")


def build_live_watch_message(watch: dict[str, Any]) -> str:
    """巡检告警消息：只说「缺了什么、补没补上」，不掺仓位建议。"""
    lines = ["**实盘巡检 · 保护单告警**"]
    ts_ms = watch.get("ts_ms")
    if ts_ms:
        lines.append("时间 " + time.strftime("%m-%d %H:%M:%S", time.localtime(ts_ms / 1000)))
    for item in watch.get("items") or []:
        for kind, label in (("sl", "止损"), ("tp", "止盈")):
            state = item.get(kind) or {}
            if state.get("present"):
                continue
            action = state.get("action") or ""
            lines.append(
                f"· {item.get('symbol')} {label}缺失"
                + (f"：{action}" if action else "（无法补挂）")
                + (f"\n  {state.get('reason')}" if state.get("reason") else "")
            )
    for recon in watch.get("recon") or []:
        lines.append(
            f"· 对账不一致 {recon.get('symbol')}：本地 {_price(recon.get('local'))}"
            f" / 交易所 {_price(recon.get('exchange'))}"
        )
    for err in watch.get("errors") or []:
        lines.append(f"· 巡检失败 {err.get('symbol') or '—'}：{err.get('error')}")
    if not watch.get("error"):
        lines.append(f"对账源：{'交易所条件单' if watch.get('source') == 'exchange' else '本地 algo.jsonl'}")
    else:
        lines.append(f"读取失败：{watch['error']}")
    return "\n".join(lines)
