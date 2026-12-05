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
