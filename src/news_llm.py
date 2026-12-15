"""news_llm.py — ETH 新闻多空判断（只提示，不参与下单）。

三条新闻源：
- 免费 RSS（CoinDesk / CoinTelegraph / Decrypt）；
- OKX 公告接口（上新、下架、维护）；
- 飞书群已落盘的事件（data/processed/news/events.parquet，存在才用）。
抓取结果按 ETH 关键词过滤后交给 DeepSeek 汇总，输出多空评分与理由，
落盘 data/meta/eth_news_sentiment.json(.jsonl) 并推到飞书「仓位详情」群。

纪律：本模块**不写任何下单/仓位状态**，只读新闻、只写 sentiment 文件。
结论未经回测验证，因此按用户要求仅作提示，禁止接入 live_auto_tick 的方向判断。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "config.yaml"
ENV_PATH = ROOT / ".env"
OUT_JSON = ROOT / "data" / "meta" / "eth_news_sentiment.json"
OUT_JSONL = ROOT / "data" / "meta" / "eth_news_sentiment.jsonl"

RSS_FEEDS = (
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
)
OKX_ANNOUNCEMENTS = "https://www.okx.com/api/v5/support/announcements?annType=announcements&page=1"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

# ETH 相关关键词：命中任一即视为相关。中文与英文都要覆盖，
# 因为飞书群里的消息以中文为主，RSS 以英文为主。
ETH_KEYWORDS = (
    "eth", "ethereum", "以太坊", "以太", "vitalik", "v神",
    "ether", "defi", "layer2", "l2", "blob", "eip-", "staking",
)
# eth 这个词太短，容易被 "method" / "together" 误命中，需要词边界
ETH_WORD = re.compile(r"\beth\b", re.IGNORECASE)

MAX_ITEMS = 40
MAX_SUMMARY_CHARS = 80
LOOKBACK_S = 48 * 3600


@dataclass
class NewsItem:
    source: str
    title: str
    summary: str = ""
    published_s: int = 0


@dataclass
class Sentiment:
    bias: str
    score: float
    confidence: float
    reason: str
    key_events: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    model: str = ""
    ts_ms: int = 0
    error: str = ""


def _load_env() -> dict[str, str]:
    """读 .env（不覆盖已有环境变量）。文件缺失返回空字典，不炸。"""
    env: dict[str, str] = {}
    if not ENV_PATH.exists():
        return env
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def _load_config() -> dict[str, Any]:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}


def _proxies(env: dict[str, str]) -> dict[str, str] | None:
    proxy = env.get("BINANCE_PROXY") or env.get("HTTPS_PROXY") or ""
    return {"http": proxy, "https": proxy} if proxy else None


def _is_eth_related(text: str) -> bool:
    low = text.lower()
    if ETH_WORD.search(low):
        return True
    return any(k in low for k in ETH_KEYWORDS if k != "eth")


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def fetch_rss(url: str, proxies: dict[str, str] | None, timeout: float = 12.0) -> list[NewsItem]:
    """抓一个 RSS/Atom 源。失败返回空列表并打印原因——新闻缺一条不影响结论。"""
    try:
        resp = requests.get(url, timeout=timeout, proxies=proxies, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as exc:
        print(f"[RSS] {url} 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return []

    items: list[NewsItem] = []
    # RSS 2.0: channel/item；Atom: feed/entry
    nodes = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for node in nodes:
        title = _clean(_first_text(node, ("title", "{http://www.w3.org/2005/Atom}title")))
        if not title:
            continue
        summary = _clean(
            _first_text(
                node,
                ("description", "summary", "{http://www.w3.org/2005/Atom}summary", "{http://www.w3.org/2005/Atom}content"),
            )
        )[:MAX_SUMMARY_CHARS]
        pub = _parse_pub(_first_text(node, ("pubDate", "updated", "{http://www.w3.org/2005/Atom}updated")))
        items.append(NewsItem(source=_host(url), title=title, summary=summary, published_s=pub))
    return items


def _first_text(node: ET.Element, tags: tuple[str, ...]) -> str:
    for tag in tags:
        found = node.find(tag)
        if found is not None and (found.text or found.get("href")):
            return found.text or ""
    return ""


def _parse_pub(raw: str) -> int:
    """RSS 时间格式五花八门，解析失败就当 0（视为最新）。"""
    if not raw:
        return 0
    from email.utils import parsedate_to_datetime

    try:
        return int(parsedate_to_datetime(raw).timestamp())
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return int(time.mktime(time.strptime(raw[:19], fmt.replace("%z", "").replace("Z", ""))))
        except Exception:
            continue
    return 0


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0].replace("www.", "")


def fetch_okx_announcements(proxies: dict[str, str] | None, timeout: float = 12.0) -> list[NewsItem]:
    """OKX 公告。只取标题，正文太长且与 ETH 相关性靠标题就能判断。"""
    try:
        resp = requests.get(OKX_ANNOUNCEMENTS, timeout=timeout, proxies=proxies)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        print(f"[OKX] 公告接口失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return []
    out: list[NewsItem] = []
    for grp in (data.get("data") or []):
        for row in (grp.get("details") or []):
            title = _clean(str(row.get("title") or ""))
            if not title:
                continue
            try:
                pub = int(int(row.get("pTime") or 0) / 1000)
            except Exception:
                pub = 0
            out.append(NewsItem(source="okx.com", title=title, published_s=pub))
    return out


def load_feishu_events() -> list[NewsItem]:
    """读飞书群已落盘事件。路径不固定，挨个试；都没有就跳过，不影响其它源。"""
    candidates = (
        ROOT / "data" / "processed" / "news" / "events.parquet",
        ROOT / "data" / "raw" / "feishu" / "events.parquet",
        ROOT / "data" / "processed" / "events.parquet",
    )
    for path in candidates:
        if not path.exists():
            continue
        try:
            import pandas as pd

            df = pd.read_parquet(path)
        except Exception as exc:
            print(f"[飞书] 读取 {path} 失败：{type(exc).__name__}", file=sys.stderr)
            continue
        title_col = next((c for c in ("title", "summary", "text", "content") if c in df.columns), None)
        if title_col is None:
            continue
        ts_col = next((c for c in ("ts_s", "ts_ms", "publish_s", "time") if c in df.columns), None)
        out: list[NewsItem] = []
        for _, row in df.tail(400).iterrows():
            text = _clean(str(row.get(title_col) or ""))
            if not text:
                continue
            pub = 0
            if ts_col:
                try:
                    val = int(row.get(ts_col) or 0)
                    pub = val // 1000 if val > 10**12 else val
                except Exception:
                    pub = 0
            out.append(NewsItem(source="feishu", title=text[:120], published_s=pub))
        return out
    return []


def collect(proxies: dict[str, str] | None) -> tuple[list[NewsItem], dict[str, int]]:
    """三源汇总 + ETH 相关过滤 + 时间窗过滤（时间未知的条目保留）。"""
    raw: list[NewsItem] = []
    for url in RSS_FEEDS:
        raw.extend(fetch_rss(url, proxies))
    raw.extend(fetch_okx_announcements(proxies))
    raw.extend(load_feishu_events())

    now = int(time.time())
    kept = [x for x in raw if _is_eth_related(f"{x.title} {x.summary}")]
    kept = [x for x in kept if x.published_s == 0 or now - x.published_s <= LOOKBACK_S]
    # 同一标题在多源重复时只留一条
    seen: set[str] = set()
    uniq: list[NewsItem] = []
    for x in kept:
        key = x.title[:40].lower()
        if key in seen:
            continue
        seen.add(key)
        uniq.append(x)
    uniq.sort(key=lambda x: x.published_s, reverse=True)
    counts = {
        "rss": sum(1 for x in uniq if x.source in ("coindesk.com", "cointelegraph.com", "decrypt.co")),
        "okx": sum(1 for x in uniq if x.source == "okx.com"),
        "feishu": sum(1 for x in uniq if x.source == "feishu"),
        "total": len(uniq),
    }
    return uniq[:MAX_ITEMS], counts


PROMPT = """你是加密货币新闻分析器。下面给出最近 48 小时与 ETH 相关的新闻标题与摘要（编号列表）。
请判断这些新闻对 ETH 未来 24-72 小时价格的净影响，只输出一个 JSON 对象，不要任何解释文字：
{"bias": "bullish 或 bearish 或 neutral", "score": -1.0 到 1.0 的浮点数, "confidence": 0 到 1 的浮点数, "reason": "一句话中文理由，40 字以内", "key_events": ["最多 3 条最关键的中文摘要"]}
score 为正是偏多、为负是偏空；bias 必须与 score 符号一致，|score| < 0.15 时 bias 用 neutral。"""


def analyze(items: list[NewsItem], api_key: str, model: str = "deepseek-chat") -> Sentiment:
    """调 DeepSeek 出多空结论。任何失败都落成 error 字段，不抛给调用方。"""
    if not api_key:
        return Sentiment("neutral", 0.0, 0.0, "", error="缺少 DEEPSEEK_API_KEY")
    if not items:
        return Sentiment("neutral", 0.0, 0.0, "", error="没有抓到 ETH 相关新闻")

    lines = []
    for i, x in enumerate(items, 1):
        body = f"{x.title}｜{x.summary}" if x.summary else x.title
        lines.append(f"{i}. [{x.source}] {body}")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": "\n".join(lines)},
        ],
        "temperature": 0.2,
        "max_tokens": 400,
        "response_format": {"type": "json_object"},
    }
    try:
        resp = requests.post(
            DEEPSEEK_URL,
            json=payload,
            timeout=60,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        data = json.loads(content)
    except Exception as exc:
        return Sentiment("neutral", 0.0, 0.0, "", error=f"DeepSeek 调用失败：{type(exc).__name__}: {exc}")

    bias = str(data.get("bias") or "neutral").lower()
    if bias not in ("bullish", "bearish", "neutral"):
        bias = "neutral"
    try:
        score = max(-1.0, min(1.0, float(data.get("score") or 0.0)))
        conf = max(0.0, min(1.0, float(data.get("confidence") or 0.0)))
    except Exception:
        score, conf = 0.0, 0.0
    events = [str(x)[:80] for x in (data.get("key_events") or [])][:3]
    return Sentiment(
        bias=bias,
        score=round(score, 3),
        confidence=round(conf, 3),
        reason=str(data.get("reason") or "")[:120],
        key_events=events,
        model=model,
    )


def _markdown(s: Sentiment, items: list[NewsItem]) -> str:
    label = {"bullish": "偏多", "bearish": "偏空", "neutral": "中性"}.get(s.bias, "中性")
    head = f"**ETH 新闻多空 · {time.strftime('%m-%d %H:%M', time.localtime(s.ts_ms / 1000))}**"
    lines = [
        head,
        f"倾向：**{label}**（score {s.score:+.2f}，置信 {s.confidence:.2f}）",
    ]
    if s.reason:
        lines.append(f"理由：{s.reason}")
    if s.key_events:
        lines.append("关键事件：")
        lines.extend(f"- {x}" for x in s.key_events)
    c = s.counts
    lines.append(f"参考：{c.get('total', 0)} 条（RSS {c.get('rss', 0)} / OKX {c.get('okx', 0)} / 飞书 {c.get('feishu', 0)}）")
    lines.append("_仅提示，不参与下单；未回测验证_")
    return "\n".join(lines)


def run_once(send: bool = True) -> Sentiment:
    env = _load_env()
    cfg = _load_config()
    proxies = _proxies(env)

    items, counts = collect(proxies)
    sentiment = analyze(items, env.get("DEEPSEEK_API_KEY", ""))
    sentiment.counts = counts
    sentiment.ts_ms = int(time.time() * 1000)

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    record = asdict(sentiment)
    record["items"] = [asdict(x) for x in items[:10]]
    OUT_JSON.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    with OUT_JSONL.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(f"[新闻] {counts} → {sentiment.bias} {sentiment.score:+.2f} 置信 {sentiment.confidence:.2f} {sentiment.error}")
    if send and not sentiment.error:
        _push(cfg, _markdown(sentiment, items))
    return sentiment


def _push(cfg: dict[str, Any], markdown: str) -> None:
    """推飞书。失败只打印，不影响落盘——新闻是旁路信息，不值得让主流程报错。"""
    try:
        sys.path.insert(0, str(ROOT))
        from src.web.notify import FeishuNotifier

        ncfg = (cfg.get("notify") or {})
        chat_id = str(ncfg.get("detail_chat_id") or ncfg.get("chat_id") or "")
        notifier = FeishuNotifier(
            chat_id=chat_id,
            cli_path=str(ncfg.get("cli_path") or ""),
            log_path=ROOT / "data" / "live" / "notify.jsonl",
        )
        res = notifier.send(markdown, key="news_llm")
        print(f"[推送] ok={res.get('ok')} {res.get('skipped') or res.get('error') or ''}")
    except Exception as exc:
        print(f"[推送] 失败：{type(exc).__name__}: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="ETH 新闻多空判断（只提示，不下单）")
    parser.add_argument("--once", action="store_true", help="跑一次就退出")
    parser.add_argument("--interval", type=int, default=3600, help="常驻模式的间隔秒数")
    parser.add_argument("--no-send", action="store_true", help="只落盘不推飞书")
    args = parser.parse_args()

    if args.once:
        run_once(send=not args.no_send)
        return 0
    print(f"[新闻] 常驻模式，每 {args.interval}s 一次；Ctrl+C 退出")
    while True:
        try:
            run_once(send=not args.no_send)
        except Exception as exc:
            print(f"[新闻] 本轮失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
