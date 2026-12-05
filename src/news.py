"""news.py — 飞书群机器人新闻摘要 → 点时间（PIT）事件特征。

外部数据源登记见 agents.md §3：飞书群「币圈赛博蝴蝶」中机器人「田所浩二」的
OKX 通知消息（内含 [新闻] 段落）。读取方式为 lark-cli 用户身份（im 域），
本模块不接触、不落盘任何密钥。

三层结构（每层可独立重建）：
  raw     data/raw/feishu/<chat_id>.jsonl   逐条原始消息，只读
  events  data/processed/news/events.parquet 段落级事件，含 PIT 可用时点
  feature 叠加到 K 线 Parquet 的 feat_news_* 列

红线对应（agents.md §5）：
- §5.1 禁止未来函数：事件可用时点 available_at = max(create_time, update_time)。
  被编辑过的消息按最后一次编辑时刻才视为已知，避免把「事后补进去的信息」回填到
  更早的 K 线；特征在行 T 只使用 available_at <= 该根收线时刻 的事件。
- §5.10 不编造数据：解析不出的字段留 NaN，不插值、不猜；无新闻的窗口计数为 0，
  「距上条新闻」为 NaN 而不是 0。
- §5.11 可复现：原始层逐条落盘，事件层与特征层均由原始层重建，同输入重复运行一致。

已知局限（不掩饰）：段落内出现多个指标时（如同时提到「非农预期」与「ADP 预期」），
规则抽取只取首个命中值，因此 metric/forecast/actual 需要人工抽查；原文完整保留在
text 列，后续可替换为更严格的抽取器而不影响上层。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

LARK_CLI = "lark-cli"
PAGE_SIZE = 50
MAX_PAGES = 400
CALL_TIMEOUT_S = 180
MS_PER_MIN = 60_000
MS_PER_HOUR = 3_600_000

# 指标关键词：命中即视为宏观数据类段落
MACRO_KEYWORDS: tuple[str, ...] = (
    "非农", "ADP", "失业率", "CPI", "PPI", "PCE", "GDP", "初请失业金",
    "零售销售", "时薪", "FOMC", "利率决议", "点阵图", "加息", "降息",
)
# 机器人自己的持仓动作：不入特征（不是新闻，且是他人信号）
ACTION_KEYWORDS: tuple[str, ...] = (
    "开仓", "平仓", "止盈", "止损", "做多", "做空", "减仓", "加仓", "挂单", "撤单",
)
# 高影响指标：用于 feat_news_high_impact_24h。口径只认 headline 级指标；
# 失业率与时薪是同一份就业报告的分项，已知排除（口径选择，非遗漏，见 agents.md §3）。
# 若日后证明时薪有独立预测力，另开一列，不要塞回高影响计数。
HIGH_IMPACT_KEYWORDS: tuple[str, ...] = ("非农", "CPI", "FOMC", "利率决议", "PCE")

_NEWS_MARK = re.compile(r"[\[【]\s*新闻\s*[\]】]")
_PARAGRAPH_SPLIT = re.compile(r"\n+")
_NUM = r"([-+]?\d+(?:\.\d+)?)\s*(万|亿|%|个|点)?"
_FIELD_PATTERNS: dict[str, re.Pattern[str]] = {
    "forecast": re.compile(r"预期(?:新增|值|为)?[^0-9+\-]{0,10}" + _NUM),
    "actual": re.compile(r"实际(?:值|为)?[^0-9+\-]{0,10}" + _NUM),
    "previous": re.compile(r"前值[^0-9+\-]{0,10}" + _NUM),
}


class LarkCliError(RuntimeError):
    """lark-cli 调用失败（鉴权、权限或网络）。"""


# ---------------------------------------------------------------- 原始层


@dataclass(frozen=True)
class MessageRecord:
    """一条已落盘的消息。字段语义固定，禁止事后重新解释。"""

    message_id: str
    chat_id: str
    sender_id: str
    sender_name: str
    msg_type: str
    published_at_ms: int
    updated_at_ms: int
    available_at_ms: int
    deleted: bool
    text: str


@dataclass(frozen=True)
class NewsEvent:
    """段落级事件。text 永远是原文，数值字段解析不出就是 NaN。"""

    event_id: str
    message_id: str
    available_at_ms: int
    kind: str
    metric: str
    forecast: float
    actual: float
    previous: float
    unit: str
    text: str


def _to_ms(value: Any) -> int:
    """create_time / update_time → int64 毫秒。兼容毫秒字符串、秒字符串、ISO 8601。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        raw = int(value)
    else:
        text = str(value).strip()
        if not text:
            return 0
        if re.fullmatch(r"-?\d+", text):
            raw = int(text)
        else:
            ts = pd.Timestamp(text)
            if ts.tzinfo is None:
                ts = ts.tz_localize("UTC")
            return int(ts.timestamp() * 1000)
    # 秒级时间戳（10 位）与毫秒级（13 位）区分
    return raw * 1000 if 0 < raw < 100_000_000_000 else raw


def _flatten_post(content: Mapping[str, Any]) -> str:
    """富文本 post → 纯文本，保留段落换行。"""
    lines: list[str] = []
    title = content.get("title")
    if title:
        lines.append(str(title))
    for row in content.get("content") or []:
        segs: list[str] = []
        for el in row or []:
            tag = el.get("tag")
            if tag == "text":
                segs.append(str(el.get("text", "")))
            elif tag in ("a", "link", "md"):
                segs.append(str(el.get("text") or el.get("href") or ""))
            elif tag == "at":
                segs.append(f"@{el.get('user_name', '')}")
            elif tag == "img":
                segs.append("[图片]")
        if segs:
            lines.append("".join(segs))
    return "\n".join(line for line in lines if line)


def _collect_card_text(node: Any, out: list[str]) -> None:
    """交互卡片：递归收集文本字段，其余结构不入训练集。"""
    if isinstance(node, dict):
        for key, val in node.items():
            if key in ("text", "content") and isinstance(val, str) and val.strip():
                out.append(val)
            else:
                _collect_card_text(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_card_text(item, out)


def message_text(msg_type: str, content: Any) -> str:
    """按消息类型取出可读正文；未知类型返回空串而不是伪造内容。"""
    if content is None:
        return ""
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return content
        content = parsed
    if not isinstance(content, dict):
        return ""
    if msg_type == "text":
        return str(content.get("text", ""))
    if msg_type == "post":
        return _flatten_post(content)
    if msg_type == "interactive":
        parts: list[str] = []
        _collect_card_text(content, parts)
        return "\n".join(parts)
    return ""


def normalize_message(raw: Mapping[str, Any], chat_id: str) -> MessageRecord | None:
    """原始消息 → MessageRecord。缺 message_id 时返回 None（不可幂等，不能入库）。"""
    message_id = str(raw.get("message_id") or "")
    if not message_id:
        return None
    sender = raw.get("sender") or {}
    sender_id = str(sender.get("id") or sender.get("sender_id") or "")
    sender_name = str(sender.get("name") or sender.get("sender_name") or sender_id)
    published_ms = _to_ms(raw.get("create_time"))
    updated_ms = _to_ms(raw.get("update_time") or raw.get("updated_at")) or published_ms
    msg_type = str(raw.get("msg_type") or "")
    return MessageRecord(
        message_id=message_id,
        chat_id=str(raw.get("chat_id") or chat_id),
        sender_id=sender_id,
        sender_name=sender_name,
        msg_type=msg_type,
        published_at_ms=published_ms,
        updated_at_ms=updated_ms,
        # 编辑过的消息，正文只在最后一次编辑时刻才可知
        available_at_ms=max(published_ms, updated_ms),
        deleted=bool(raw.get("deleted")),
        text=message_text(msg_type, raw.get("content")),
    )


def _iso(ms: int) -> str:
    return pd.Timestamp(ms, unit="ms", tz="UTC").isoformat()


def _call_lark(argv: Sequence[str], retries: int = 3) -> dict[str, Any]:
    """调用 lark-cli 并返回 data 段。成功判定用 ok == true（lark-shared 输出契约）。"""
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            proc = subprocess.run(
                [LARK_CLI, *argv],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CALL_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:  # 网络/进程级故障 → 退避重试
            last_error = exc
            time.sleep(2**attempt)
            continue
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            # 鉴权与参数错误重试无意义，立即暴露（agents.md §6：停下来说明）
            raise LarkCliError(f"lark-cli 调用失败（exit={proc.returncode}）：{detail[:800]}")
        payload = json.loads(proc.stdout or "{}")
        if not payload.get("ok"):
            raise LarkCliError(f"lark-cli 返回 ok=false：{payload.get('error')}")
        return dict(payload.get("data") or {})
    raise LarkCliError(f"lark-cli 连续 {retries} 次失败：{last_error}")


def fetch_messages(
    chat_id: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
    identity: str = "user",
    max_pages: int = MAX_PAGES,
) -> list[MessageRecord]:
    """翻页拉取群消息。飞书侧无按发送者的服务端过滤，发送者筛选在落盘前完成。"""
    records: list[MessageRecord] = []
    token: str | None = None
    for page in range(max_pages):
        argv = [
            "im", "+chat-messages-list",
            "--as", identity,
            "--chat-id", chat_id,
            "--order", "asc",
            "--page-size", str(PAGE_SIZE),
            "--format", "json",
            "--no-reactions",
        ]
        if start_ms:
            argv += ["--start", _iso(start_ms)]
        if end_ms:
            argv += ["--end", _iso(end_ms)]
        if token:
            argv += ["--page-token", token]
        data = _call_lark(argv)
        for raw in data.get("messages") or data.get("items") or []:
            record = normalize_message(raw, chat_id)
            if record is not None:
                records.append(record)
        token = data.get("page_token") or (data.get("pagination") or {}).get("next_token")
        if not data.get("has_more") or not token:
            break
    else:
        # 触顶即停，不静默当作抓完（agents.md §5.10）
        print(f"[news] 警告：达到翻页上限 {max_pages} 页，可能未取全", file=sys.stderr)
    return records


def load_raw(path: Path) -> dict[str, MessageRecord]:
    """读 raw 层 JSONL → {message_id: record}。文件不存在视为空。"""
    if not path.exists():
        return {}
    out: dict[str, MessageRecord] = {}
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = MessageRecord(**json.loads(line))
            out[rec.message_id] = rec
    return out


def dump_raw(path: Path, records: Mapping[str, MessageRecord]) -> None:
    """按 published_at 排序覆盖写，先写临时文件再原子替换。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    ordered = sorted(records.values(), key=lambda r: (r.published_at_ms, r.message_id))
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in ordered:
            fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def matches_sender(record: MessageRecord, senders: Sequence[str]) -> bool:
    """senders 为空 = 不过滤；否则按发送者名字或 id 精确匹配。"""
    if not senders:
        return True
    return record.sender_name in senders or record.sender_id in senders


def sync(
    chat_id: str,
    raw_dir: Path,
    meta_dir: Path,
    senders: Sequence[str] = (),
    start_ms: int | None = None,
    overlap_ms: int = 36 * MS_PER_HOUR,
    identity: str = "user",
    max_pages: int = MAX_PAGES,
) -> dict[str, Any]:
    """增量同步：抓取 → 按发送者过滤 → 按 message_id 幂等 upsert → 覆盖写 raw。

    overlap_ms 回看窗口用于补回被编辑或延迟推送的旧消息；重复运行结果一致。
    """
    path = raw_dir / f"{chat_id}.jsonl"
    existing = load_raw(path)

    if start_ms is None and existing:
        last_published = max(r.published_at_ms for r in existing.values())
        start_ms = max(0, last_published - overlap_ms)

    fetched = fetch_messages(chat_id, start_ms, None, identity=identity, max_pages=max_pages)
    kept = [r for r in fetched if matches_sender(r, senders)]

    added = updated = 0
    for record in kept:
        old = existing.get(record.message_id)
        if old is None:
            existing[record.message_id] = record
            added += 1
        elif (record.updated_at_ms, record.text) != (old.updated_at_ms, old.text):
            existing[record.message_id] = record
            updated += 1

    dump_raw(path, existing)

    ordered = sorted(existing.values(), key=lambda r: (r.published_at_ms, r.message_id))
    report: dict[str, Any] = {
        "chat_id": chat_id,
        "raw_path": str(path),
        "senders": list(senders),
        "start_ms": start_ms,
        "fetched": len(fetched),
        "dropped_sender_mismatch": len(fetched) - len(kept),
        "added": added,
        "updated": updated,
        "total": len(ordered),
        "first_published_ms": ordered[0].published_at_ms if ordered else None,
        "last_published_ms": ordered[-1].published_at_ms if ordered else None,
        "n_edited": sum(1 for r in ordered if r.updated_at_ms != r.published_at_ms),
        "n_deleted": sum(1 for r in ordered if r.deleted),
        "n_empty_text": sum(1 for r in ordered if not r.text.strip()),
        "synced_at_ms": int(pd.Timestamp.now(tz="UTC").timestamp() * 1000),
    }
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "news_sync.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


# ---------------------------------------------------------------- 事件层


def _first_number(paragraph: str, field: str) -> tuple[float, str]:
    """取该字段的首个数值与单位；解析不出返回 (nan, "")。"""
    match = _FIELD_PATTERNS[field].search(paragraph)
    if not match:
        return float("nan"), ""
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return float("nan"), ""
    return value, (match.group(2) or "")


def _metric_of(paragraph: str) -> str:
    for keyword in MACRO_KEYWORDS:
        if keyword in paragraph:
            return keyword
    return ""


def _has_numeric_field(paragraph: str) -> bool:
    """段落里是否真有「预期/实际/前值 + 数字」，只有形容词不算宏观数据。"""
    return any(pattern.search(paragraph) for pattern in _FIELD_PATTERNS.values())


def classify_paragraph(paragraph: str) -> str:
    """段落分类。action_signal 只记录、不入特征——那是他人仓位，不是新闻。

    判定顺序：带数字的指标发布 > [新闻] 标题 > 只提指标的叙述 > 持仓动作 > 其他。
    先判数字再判标题，是因为机器人常把实际值写在 [新闻] 行里，
    若先判 headline 就会把「实际 11 万，预期 9 万」这类可计算的意外值丢掉。
    """
    metric = _metric_of(paragraph)
    if metric and _has_numeric_field(paragraph):
        return "macro_release"
    if _NEWS_MARK.search(paragraph):
        return "headline"
    if metric:
        return "macro_mention"
    if any(keyword in paragraph for keyword in ACTION_KEYWORDS):
        return "action_signal"
    return "commentary"


def extract_events(records: Iterable[MessageRecord]) -> list[NewsEvent]:
    """消息 → 段落级事件。已撤回的消息不产生事件（撤回时刻不可知，宁可漏用）。"""
    events: list[NewsEvent] = []
    for record in records:
        if record.deleted or not record.text.strip():
            continue
        paragraphs = [p.strip() for p in _PARAGRAPH_SPLIT.split(record.text) if p.strip()]
        for seq, paragraph in enumerate(paragraphs):
            kind = classify_paragraph(paragraph)
            # 数值抽取对所有段落都做：kind 描述段落角色，数值是事实，解析不出才是 NaN
            forecast, unit_f = _first_number(paragraph, "forecast")
            actual, unit_a = _first_number(paragraph, "actual")
            previous, unit_p = _first_number(paragraph, "previous")
            events.append(
                NewsEvent(
                    event_id=f"{record.message_id}:{seq}",
                    message_id=record.message_id,
                    available_at_ms=record.available_at_ms,
                    kind=kind,
                    metric=_metric_of(paragraph),
                    forecast=forecast,
                    actual=actual,
                    previous=previous,
                    unit=unit_a or unit_f or unit_p,
                    text=paragraph,
                )
            )
    events.sort(key=lambda e: (e.available_at_ms, e.event_id))
    return events


def events_frame(events: Sequence[NewsEvent]) -> pd.DataFrame:
    """事件列表 → DataFrame（列名与 dtype 固定，供 Parquet 落盘）。"""
    columns = [
        "event_id", "message_id", "available_at_ms", "kind", "metric",
        "forecast", "actual", "previous", "unit", "text",
    ]
    frame = pd.DataFrame([asdict(e) for e in events], columns=columns)
    if frame.empty:
        return frame.astype({"available_at_ms": "int64"})
    frame["available_at_ms"] = frame["available_at_ms"].astype("int64")
    for col in ("forecast", "actual", "previous"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce").astype("float64")
    return frame


def build_events(records: Iterable[MessageRecord], processed_dir: Path, meta_dir: Path) -> pd.DataFrame:
    """原始消息 → 事件 Parquet + 抽取质量审计。"""
    events = extract_events(records)
    frame = events_frame(events)

    out_dir = processed_dir / "news"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "events.parquet"
    frame.to_parquet(out_path, index=False)

    n_macro = int((frame["kind"] == "macro_release").sum()) if not frame.empty else 0
    n_numeric = int(frame["actual"].notna().sum()) if not frame.empty else 0
    report = {
        "events_path": str(out_path),
        "n_events": int(len(frame)),
        "by_kind": frame["kind"].value_counts().to_dict() if not frame.empty else {},
        "n_macro_release": n_macro,
        # 抽取质量要暴露，不能只报事件总数（agents.md §5.10）
        "n_macro_with_actual": n_numeric,
        "macro_parse_rate": (n_numeric / n_macro) if n_macro else None,
        "first_available_ms": int(frame["available_at_ms"].min()) if not frame.empty else None,
        "last_available_ms": int(frame["available_at_ms"].max()) if not frame.empty else None,
    }
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "news_events.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return frame


def load_events(processed_dir: Path) -> pd.DataFrame:
    """事件层：飞书段落事件 + FRED 宏观发布事件，合并后按可用时点排序。

    两个来源分开落盘（飞书侧 events.parquet 每次 events 整表重建，混写会互相覆盖），
    因此在读取端 concat。任一文件缺失视为该来源为空，两者都缺才算错误。
    """
    paths = [
        processed_dir / "news" / "events.parquet",
        processed_dir / "news" / "macro_events.parquet",
    ]
    frames = [pd.read_parquet(path) for path in paths if path.exists()]
    if not frames:
        raise FileNotFoundError(
            f"缺事件文件：{'、'.join(str(p) for p in paths)}；先跑 news.py events 或 macro.py events"
        )
    merged = pd.concat(frames, ignore_index=True)
    return merged.sort_values(["available_at_ms", "event_id"], kind="stable").reset_index(drop=True)


# ---------------------------------------------------------------- 特征层


def _bar_open_ms(bars: pd.DataFrame) -> np.ndarray:
    """K 线索引（open_time，UTC）→ int64 毫秒数组。

    显式 as_unit("ms")：pandas 3 起 DatetimeIndex 默认精度是微秒，
    直接取 asi8 会得到微秒值，与消息毫秒时间戳对齐时整体错位 1000 倍。
    """
    if not isinstance(bars.index, pd.DatetimeIndex):
        raise TypeError("bars 的索引必须是 DatetimeIndex（open_time, UTC）")
    if bars.index.tz is None:
        raise ValueError("bars 索引必须带时区（UTC），否则与事件时间对齐会错位")
    return np.asarray(bars.index.as_unit("ms").asi8, dtype="int64")


def _bar_step_ms(bar_ms: np.ndarray) -> int:
    """由索引相邻间隔推断周期（取中位数，容忍断档）。"""
    if len(bar_ms) < 2:
        raise ValueError("至少需要 2 根 K 线才能推断周期")
    return int(np.median(np.diff(bar_ms)))


def _window_bars(window_ms: int, step_ms: int) -> int:
    return max(1, int(round(window_ms / step_ms)))


def _trailing_count(counts: np.ndarray, window: int) -> np.ndarray:
    """逐根向前累加 window 根（含当根），窗口不完整时给 NaN 而不是偏小的假值。"""
    if window <= 1:
        return counts.astype("float64")
    series = pd.Series(counts, dtype="float64").rolling(window, min_periods=window).sum()
    return series.to_numpy()


def _carry_last(event_ms: np.ndarray, values: np.ndarray, query_ms: np.ndarray) -> np.ndarray:
    """把 events 上的取值向前携带；无可用事件给 NaN。

    只用「可用时点严格早于 query」的事件（side="left"）：与事件归属规则
    （avail 落在 [open, close) 才计入该根）保持一致，避免同一时刻的事件
    在计数列里归下一根、在携带列里归当根。
    """
    if len(event_ms) == 0:
        return np.full(len(query_ms), np.nan)
    order = np.argsort(event_ms, kind="stable")
    sorted_ms = event_ms[order]
    sorted_vals = values[order]
    pos = np.searchsorted(sorted_ms, query_ms, side="left") - 1
    out = np.full(len(query_ms), np.nan)
    valid = pos >= 0
    out[valid] = sorted_vals[pos[valid]]
    return out


def add_news_features(bars: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """在 K 线上追加 feat_news_* 列。

    PIT 规则：事件归属于「收线时刻 >= available_at 的第一根 K 线」，
    因此行 T 的特征只用收线时刻 <= close(T) 的信息，编辑过的消息按编辑时刻生效。
    幂等：同输入重复调用逐位一致（覆盖写同名列）。
    """
    out = bars.copy()
    bar_ms = _bar_open_ms(out)
    step_ms = _bar_step_ms(bar_ms)
    close_ms = bar_ms + step_ms
    n = len(bar_ms)

    news_cols = [
        "feat_news_cnt_6h",
        "feat_news_cnt_24h",
        "feat_news_headline_cnt_24h",
        "feat_news_macro_cnt_24h",
        "feat_news_high_impact_24h",
        "feat_news_minutes_since_last",
        "feat_news_surprise_last",
    ]

    if events.empty:
        # 没有任何事件时如实给空列：计数为 0，其余为 NaN（不编造）
        for col in news_cols:
            out[col] = np.nan
        for col in ("feat_news_cnt_6h", "feat_news_cnt_24h",
                    "feat_news_headline_cnt_24h", "feat_news_macro_cnt_24h",
                    "feat_news_high_impact_24h"):
            out[col] = 0.0
        return out

    avail = events["available_at_ms"].to_numpy(dtype="int64")
    # 事件归属：第一根收线时刻 >= available_at 的 K 线
    owner = np.searchsorted(bar_ms, avail, side="right") - 1
    keep = owner >= 0
    owner = owner[keep]
    kept_events = events.loc[keep]

    def _counts(mask: np.ndarray | None = None) -> np.ndarray:
        selected = owner if mask is None else owner[mask]
        if len(selected) == 0:
            return np.zeros(n, dtype="float64")
        return np.bincount(selected, minlength=n)[:n].astype("float64")

    kind = kept_events["kind"].to_numpy()
    metric = kept_events["metric"].fillna("").to_numpy()
    high_impact_mask = np.array(
        [any(keyword in m for keyword in HIGH_IMPACT_KEYWORDS) for m in metric], dtype=bool
    )

    cnt_all = _counts()
    cnt_headline = _counts(kind == "headline")
    cnt_macro = _counts(kind == "macro_release")
    cnt_high = _counts(high_impact_mask & (kind == "macro_release"))

    w6 = _window_bars(6 * MS_PER_HOUR, step_ms)
    w24 = _window_bars(24 * MS_PER_HOUR, step_ms)

    out["feat_news_cnt_6h"] = _trailing_count(cnt_all, w6)
    out["feat_news_cnt_24h"] = _trailing_count(cnt_all, w24)
    out["feat_news_headline_cnt_24h"] = _trailing_count(cnt_headline, w24)
    out["feat_news_macro_cnt_24h"] = _trailing_count(cnt_macro, w24)
    out["feat_news_high_impact_24h"] = _trailing_count(cnt_high, w24)

    # 距上条新闻（分钟，按收线时刻计）；确实一条都没有才 NaN。
    # 这里用全部事件而不是 kept：早于首根 K 线的事件没有归属行、不参与计数，
    # 但它确实发生过，「距上条」必须知道它存在，否则序列开头会假称从没发过新闻。
    last_avail_ms = _carry_last(avail, avail.astype("float64"), close_ms)
    out["feat_news_minutes_since_last"] = np.where(
        np.isnan(last_avail_ms), np.nan, (close_ms - last_avail_ms) / MS_PER_MIN
    )

    # 最近一次宏观数据意外值（实际 - 预期），向前携带；缺任一侧则 NaN
    macro_mask = events["actual"].notna().to_numpy() & events["forecast"].notna().to_numpy()
    if macro_mask.any():
        surprise = (
            events.loc[macro_mask, "actual"].to_numpy(dtype="float64")
            - events.loc[macro_mask, "forecast"].to_numpy(dtype="float64")
        )
        out["feat_news_surprise_last"] = _carry_last(
            avail[macro_mask], surprise, close_ms
        )
    else:
        out["feat_news_surprise_last"] = np.nan

    return out


# ---------------------------------------------------------------- CLI


def _load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    import yaml  # 局部导入：仅在 CLI 需要时使用

    return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}


def _news_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    return (config.get("news") or {})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="飞书机器人新闻 → PIT 事件特征")
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="增量抓取飞书消息到 raw 层")
    p_sync.add_argument("--chat-id", default=None, help="oc_xxx；缺省读 config.news.chat_id")
    p_sync.add_argument("--senders", nargs="*", default=None, help="只保留这些发送者（名字或 id）")
    p_sync.add_argument("--start", default=None, help="起始日期 ISO8601；缺省按 raw 层水位回看")
    p_sync.add_argument("--identity", default="user", choices=["user", "bot"])

    p_events = sub.add_parser("events", help="raw 层 → 事件 Parquet")
    p_events.add_argument("--chat-id", default=None)

    p_feat = sub.add_parser("features", help="事件 Parquet → K 线 feat_news_* 列")
    p_feat.add_argument("--symbols", nargs="+", required=True)
    p_feat.add_argument("--freq", required=True)
    p_feat.add_argument("--processed-dir", type=Path, default=Path("data/processed"))

    args = parser.parse_args(argv)
    cfg = _load_config(args.config)
    news_cfg = _news_config(cfg)
    paths = cfg.get("paths") or {}
    raw_dir = Path(paths.get("raw", "data/raw")) / "feishu"
    processed_dir = Path(paths.get("processed", "data/processed"))
    meta_dir = Path(paths.get("meta", "data/meta"))
    chat_id = getattr(args, "chat_id", None) or str(news_cfg.get("chat_id") or "")

    if args.cmd in ("sync", "events") and not chat_id:
        print("错误：未配置 chat_id（config.yaml news.chat_id 或 --chat-id）", file=sys.stderr)
        return 2

    if args.cmd == "sync":
        senders = args.senders if args.senders is not None else list(news_cfg.get("senders") or [])
        start_ms = None
        if args.start:
            start_ms = int(pd.Timestamp(args.start, tz="UTC").timestamp() * 1000)
        report = sync(
            chat_id=chat_id,
            raw_dir=raw_dir,
            meta_dir=meta_dir,
            senders=senders,
            start_ms=start_ms,
            overlap_ms=int(news_cfg.get("overlap_hours", 36)) * MS_PER_HOUR,
            identity=args.identity,
            max_pages=int(news_cfg.get("max_pages", MAX_PAGES)),
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if report["dropped_sender_mismatch"] and not senders:
            print("[news] 注意：未配置 senders，已入库全部发送者的消息", file=sys.stderr)
        return 0

    if args.cmd == "events":
        records = load_raw(raw_dir / f"{chat_id}.jsonl")
        if not records:
            print(f"错误：raw 层为空（{raw_dir / f'{chat_id}.jsonl'}），先跑 sync", file=sys.stderr)
            return 2
        frame = build_events(records.values(), processed_dir, meta_dir)
        print(f"[news] events={len(frame)} kinds={frame['kind'].value_counts().to_dict()}")
        return 0

    # features
    try:
        events = load_events(processed_dir)
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    at_least_one = False
    for symbol in args.symbols:
        path = args.processed_dir / args.freq / f"{symbol}.parquet"
        if not path.exists():
            print(f"错误：先运行 src/ingest.py 生成 {path}", file=sys.stderr)
            return 2
        bars = pd.read_parquet(path)
        featured = add_news_features(bars, events)
        featured.to_parquet(path)
        at_least_one = True
        coverage = int(featured["feat_news_cnt_24h"].notna().sum())
        print(f"[{symbol}] rows={len(featured)} news_24h_covered={coverage}")
    return 0 if at_least_one else 1


if __name__ == "__main__":
    raise SystemExit(main())
