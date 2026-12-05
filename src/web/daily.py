"""src/web/daily.py — 每日复盘：把过去 24 小时的账本压成一行表格 + 一条群消息。

设计约束：
- 只读账本与日志，不做补值：任何字段缺失都写 None（红线 5.10 不编造数据）；
- 「当日收益」只报已实现，不推算未实现变化——没有窗口起点权益快照，推算就是编；
- CSV 追加一行/天，同日重复触发时按日期覆盖，避免机器重启导致一天两行。
"""

from __future__ import annotations

import csv
import json
import time
from pathlib import Path
from typing import Any

DAY_MS = 86_400_000

FIELDS = [
    "date", "equity", "ret_pct", "peak", "dd_pct", "cash", "realized_24h", "fees_24h",
    "trades", "opens", "closes", "wins", "win_rate", "notional", "margin_used",
    "guard_actions", "driver_errors", "news_judged", "news_opposed",
    "hit_1h", "ic_1h", "hit_4h", "ic_4h", "positions",
    # 实盘列（2026-12 追加）：旧 CSV 没有这几列，读取端按缺失留空，不重算历史
    "live_trades", "live_realized", "live_fees", "live_funding",
    "live_positions", "live_missing_sl",
]


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _num(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):+.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _plain(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def build(
    payload: dict[str, Any],
    paper_dir: Path,
    now_ms: int,
    *,
    news: dict[str, Any] | None = None,
    live: dict[str, Any] | None = None,
    live_dir: Path | None = None,
) -> dict[str, Any]:
    """payload 是 paper_payload()；news 是 news_gate.accuracy()；live 是 live_payload()。

    实盘段只陈述事实：成交数取本机 fills.jsonl，已实现/手续费取交易所 income 的
    UTC 当日口径（与「过去 24 小时」不同源，字段名带 live_ 前缀区分）。
    """
    start_ms = now_ms - DAY_MS
    fills = [f for f in _jsonl(paper_dir / "fills.jsonl")
             if f.get("event") == "FILL" and start_ms <= int(f.get("ts_ms") or 0) <= now_ms]
    closes = [f for f in fills if abs(float(f.get("realized_pnl_usdt") or 0)) > 1e-9]
    opens = [f for f in fills if abs(float(f.get("realized_pnl_usdt") or 0)) <= 1e-9]
    wins = [f for f in closes if float(f["realized_pnl_usdt"]) > 0]

    guard = [e for rec in _jsonl(paper_dir / "guard.jsonl")
             if start_ms <= int(rec.get("ts_ms") or 0) <= now_ms for e in (rec.get("exits") or [])]
    errors = [d for d in _jsonl(paper_dir / "drivers.jsonl")
              if start_ms <= int(d.get("ts_ms") or 0) <= now_ms and d.get("trigger") == "error"]

    judges = [j for j in _jsonl(paper_dir.parent / "meta" / "news_judgements.jsonl")
              if start_ms <= int(j.get("ts_ms") or 0) <= now_ms]
    horizons = (news or {}).get("horizons") or {}

    live = live or {}
    live_dir = live_dir or (paper_dir.parent / "live")
    live_fills = [f for f in _jsonl(live_dir / "fills.jsonl")
                  if start_ms <= int(f.get("ts_ms") or 0) <= now_ms]
    live_ok = bool(live.get("has_keys")) and not live.get("error")
    live_income = live.get("today_income") or {}
    live_positions = live.get("positions") if live_ok else None
    live_watch = live.get("watch") or {}
    live_missing_sl = (
        sum(1 for i in (live_watch.get("items") or []) if (i.get("sl") or {}).get("present") is not True)
        if live_ok else None
    )

    per_symbol: dict[str, list[float]] = {}
    for f in closes:
        slot = per_symbol.setdefault(str(f.get("symbol")), [0, 0.0])
        slot[0] += 1
        slot[1] += float(f["realized_pnl_usdt"])

    day = time.strftime("%Y-%m-%d", time.localtime(now_ms / 1000))
    return {
        "date": day,
        "equity": payload.get("equity_usdt"),
        "ret_pct": payload.get("return_pct"),
        "peak": payload.get("peak_equity_usdt"),
        "dd_pct": payload.get("drawdown_pct"),
        "cash": payload.get("cash_usdt"),
        "realized_24h": round(sum(float(f["realized_pnl_usdt"]) for f in closes), 2),
        "fees_24h": round(sum(float(f.get("fee_usdt") or 0) for f in fills), 2),
        "trades": len(fills),
        "opens": len(opens),
        "closes": len(closes),
        "wins": len(wins),
        "win_rate": round(len(wins) / len(closes), 4) if closes else None,
        "notional": payload.get("gross_notional_usdt"),
        "margin_used": payload.get("margin_used_usdt"),
        "guard_actions": len(guard),
        "driver_errors": len(errors),
        "news_judged": len(judges),
        "news_opposed": sum(1 for j in judges if j.get("opposed")),
        "hit_1h": (horizons.get("1h") or {}).get("hit_rate"),
        "ic_1h": (horizons.get("1h") or {}).get("ic_spearman"),
        "hit_4h": (horizons.get("4h") or {}).get("hit_rate"),
        "ic_4h": (horizons.get("4h") or {}).get("ic_spearman"),
        "positions": len(payload.get("positions") or []),
        "live_trades": len(live_fills),
        "live_realized": live_income.get("realized") if live_ok else None,
        "live_fees": live_income.get("commission") if live_ok else None,
        "live_funding": live_income.get("funding") if live_ok else None,
        "live_positions": None if live_positions is None else len(live_positions),
        "live_missing_sl": live_missing_sl,
        # 仅用于拼消息，不写进 CSV
        "_per_symbol": {k: [v[0], round(v[1], 2)] for k, v in per_symbol.items()},
        "_positions": payload.get("positions") or [],
        "_live_positions": live_positions or [],
        "_guard_detail": {a["action"]: sum(1 for x in guard if x["action"] == a["action"]) for a in guard},
    }


def markdown(rep: dict[str, Any]) -> str:
    day = str(rep["date"])[5:]
    ret = rep.get("ret_pct")
    dd = rep.get("dd_pct")
    head = (
        f"净值 {_plain(rep['equity'])}（{'—' if ret is None else f'{float(ret) * 100:+.2f}%'}）"
        f" ｜ 回撤 {'—' if dd is None else f'{float(dd) * 100:.2f}%'} ｜ 峰值 {_plain(rep['peak'])}"
    )
    lines = [f"**每日复盘 · {day}**", head]
    lines.append(
        f"成交 {rep['trades']} 笔（开 {rep['opens']} / 平 {rep['closes']}，胜 {rep['wins']}）"
        f" ｜ 已实现 {_num(rep['realized_24h'])} ｜ 手续费 {_plain(rep['fees_24h'])}"
    )

    per = rep.get("_per_symbol") or {}
    if per:
        lines += ["", "**标的贡献**"]
        for symbol, (n, pnl) in sorted(per.items(), key=lambda x: -x[1][1]):
            lines.append(f"· {symbol} {_num(pnl)}（{n} 笔）")

    positions = rep.get("_positions") or []
    lines += ["", f"**当前持仓 {len(positions)} 个**"]
    if not positions:
        lines.append("· 空仓")
    for p in positions:
        lines.append(
            f"· {p.get('symbol')} {p.get('side')} {p.get('qty')} @ {_plain(p.get('entry_price'), 4)}"
            f" · SL {_plain(p.get('sl_price'), 4)} / TP {_plain(p.get('tp_price'), 4)}"
            f" · {_plain(p.get('leverage'), 0)}x · 浮盈 {_num(p.get('unrealized_usdt'))}"
        )

    guard = rep.get("_guard_detail") or {}
    live_positions = rep.get("_live_positions") or []
    live_lines = [
        "**实盘（UTC 当日口径）**",
        f"· 成交 {rep.get('live_trades')} 笔 ｜ 已实现 {_num(rep.get('live_realized'))}"
        f" ｜ 手续费 {_plain(rep.get('live_fees'))} ｜ 资金费 {_num(rep.get('live_funding'))}",
        f"· 持仓 {_plain(rep.get('live_positions'), 0)} 个"
        f" ｜ 缺止损 {_plain(rep.get('live_missing_sl'), 0)} 个",
    ]
    for p in live_positions:
        live_lines.append(
            f"· {p.get('symbol')} {'多' if p.get('side') == 'LONG' else '空'} {p.get('qty')}"
            f" @ {_plain(p.get('entry_price'), 4)} · 浮盈 {_num(p.get('unrealized_usdt'))}"
        )
    lines += ["", *live_lines]
    lines += [
        "",
        "**新闻层（累计）**",
        f"· 开仓判决 {rep['news_judged']} 条，判逆势 {rep['news_opposed']} 条",
        f"· 整点预测：1h 命中 {_plain(rep['hit_1h'] and rep['hit_1h'] * 100, 1)}% / IC {_plain(rep['ic_1h'], 3)}，"
        f"4h 命中 {_plain(rep['hit_4h'] and rep['hit_4h'] * 100, 1)}% / IC {_plain(rep['ic_4h'], 3)}",
        "",
        "**系统**",
        f"· guard 动作 {rep['guard_actions']} 次"
        + (f"（{' / '.join(f'{k} {v}' for k, v in guard.items())}）" if guard else "")
        + f" ｜ 驱动异常 {rep['driver_errors']} 次",
    ]
    return "\n".join(lines)


def has_day(path: Path, day: str) -> bool:
    """CSV 里已有这一天的行 → 说明当天已经复盘过（重启后不重复推）。"""
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8", newline="") as fh:
        return any(r.get("date") == day for r in csv.DictReader(fh))


def append_csv(path: Path, rep: dict[str, Any]) -> None:
    """按日期幂等：同日已有行就整文件重写替换，不追加第二行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    if path.exists():
        with path.open("r", encoding="utf-8", newline="") as fh:
            rows = [r for r in csv.DictReader(fh) if r.get("date") != rep["date"]]
    rows.append({k: ("" if rep.get(k) is None else rep.get(k)) for k in FIELDS})
    rows.sort(key=lambda r: str(r.get("date") or ""))
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
