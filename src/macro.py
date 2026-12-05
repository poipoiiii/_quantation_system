"""macro.py — FRED/ALFRED 宏观数据发布 → 点时间（PIT）事件层。

外部数据源登记见 agents.md §3：圣路易斯联储 FRED（含 ALFRED 版本历史）。
免费 key 走环境变量 `FRED_API_KEY`（.env 已 gitignore），项目内零密钥。

产出 `data/processed/news/macro_events.parquet`，schema 与 `src/news.py` 的
`events.parquet` 完全一致（直接复用 `NewsEvent` / `events_frame`），
由 `news.py features` 在读取端 concat 后并入 `feat_news_*`。
**不写进 events.parquet**：飞书侧事件每次 `news.py events` 整表覆盖重建，混写会互相清掉。

点时间（agents.md §5.1）：
- FRED 的 `realtime_start` / `realtime_end` 是「该数值在 ALFRED 中生效的版本区间」。
  取 `realtime_start` 作为首次可知日，并把可用时点保守推到该日 23:59:59.999 UTC：
  FRED 只给日期级 realtime，没有公布时刻；美东发布时刻都落在同一 UTC 日内，
  取日末只会让事件晚一点可用，绝不会提前。
- 修订按「发布日」聚合：同一版本日改写的多个历史期次合并成一条事件，
  避免年度基准修订（单日可改上百期）把事件计数放大两个量级。

不编造（agents.md §5.10）：
- FRED 不提供市场预期，`forecast` 恒为 NaN，因此 `feat_news_surprise_last` 对本源
  恒为 NaN；不用「上一期数值」冒充预期。
- `value` 为 `"."` 的缺失观测直接跳过，不插值。

已知局限：本层只描述「某指标在某日公布了什么、何时可知」，不含市场预期与影响力权重；
需要意外值（actual - forecast）的场景必须另接带预期的数据源。

口径选择（非遗漏，改动须同步 agents.md §3）：
- 指数类（CPIAUCSL、PCEPILFE）转同比 % 入事件层：指数水平带长期趋势与基数效应，
  直接进模型无信息量。基数取「同一版本时点已公布」的 12 个月前值，不用后来修订回填；
  观测起点前 12 个月无基数，对应发布日不入事件层（缺失不补 0）。
- 高影响口径只认 headline 级指标（非农 / CPI / PCE）。失业率与时薪是同一份就业报告
  的分项，计入会稀释 feat_news_high_impact_24h 的「headline 冲击」语义；若日后证明
  时薪有独立预测力，另开一列，不塞回高影响计数。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # 兼容 `python src/macro.py` 与 `from src.macro import ...`
    sys.path.insert(0, str(ROOT))

from src.news import NewsEvent, events_frame  # noqa: E402

FRED_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
API_KEY_URL = "https://fred.stlouisfed.org/docs/api/api_key.html"
DEFAULT_OBSERVATION_START = "1990-01-01"
# FRED 的 realtime 下限（1776-07-04）：取足够早的起点，一次拿回全部版本区间
REALTIME_START = "1776-07-04"
REALTIME_END = "9999-12-31"
MS_PER_DAY = 86_400_000
CALL_TIMEOUT_S = 60
RETRIES = 3
OUT_NAME = "macro_events.parquet"


class FredError(RuntimeError):
    """FRED 调用或配置错误（缺 key、限流、参数非法）。"""


@dataclass(frozen=True)
class SeriesSpec:
    """一个 FRED 系列。metric 必须与 news.py 的 HIGH_IMPACT_KEYWORDS 同一套中文标签。

    transform:
      level  原值（千人、%、美元/小时）——存量口径本身可读
      yoy    同比 %，指数水平有长期趋势与基数效应，直接进模型无意义
    """

    series_id: str
    metric: str
    unit: str
    title: str
    transform: str = "level"


DEFAULT_SERIES: tuple[SeriesSpec, ...] = (
    SeriesSpec("PAYEMS", "非农", "千人", "All Employees, Total Nonfarm"),
    SeriesSpec("UNRATE", "失业率", "%", "Unemployment Rate"),
    SeriesSpec(
        "CPIAUCSL", "CPI", "指数",
        "Consumer Price Index for All Urban Consumers: All Items",
        transform="yoy",
    ),
    SeriesSpec(
        "PCEPILFE", "PCE", "指数",
        "Core PCE Price Index",
        transform="yoy",
    ),
    SeriesSpec("CES0500000003", "时薪", "美元/小时", "Average Hourly Earnings of All Employees, Total Private"),
)

SERIES_BY_ID: dict[str, SeriesSpec] = {spec.series_id: spec for spec in DEFAULT_SERIES}


@dataclass(frozen=True)
class Vintage:
    """一条 ALFRED 版本记录：某期观测自 realtime_start 起以该值生效。"""

    date: str            # 观测期（如 2024-05-01）
    realtime_start: str  # 该值首次生效日（如 2024-06-07）
    value: float | None  # 缺失为 None，不插值


# ---------------------------------------------------------------- 原始层


def load_api_key() -> str:
    """从环境变量取 key。缺失直接报错——不静默跳过，否则会误以为已接入。

    与 src/download.py 同款：装了 python-dotenv 就先加载仓库根的 .env，
    没装则只认进程环境变量（不因此报错）。
    """
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    key = (os.environ.get("FRED_API_KEY") or "").strip()
    if not key:
        raise FredError(
            "缺环境变量 FRED_API_KEY。到 " + API_KEY_URL + " 免费申领，写进 .env 后重跑。"
        )
    return key


def _to_float(raw: Any) -> float | None:
    """FRED 用 "." 表示缺失。解析不出就是 None，不猜。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if text in ("", ".", "NaN", "NaN "):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_observations(payload: Mapping[str, Any]) -> list[Vintage]:
    """FRED 响应 → Vintage 列表。缺期次或缺版本信息无法定点，丢弃而不是猜。"""
    rows: list[Vintage] = []
    for obs in payload.get("observations") or []:
        date = str(obs.get("date") or "").strip()
        realtime_start = str(obs.get("realtime_start") or "").strip()
        if not date or not realtime_start:
            continue
        rows.append(
            Vintage(date=date, realtime_start=realtime_start, value=_to_float(obs.get("value")))
        )
    return rows


def _get_json(url: str, params: Mapping[str, Any], session: Any = None,
              retries: int = RETRIES) -> dict[str, Any]:
    """带退避重试的 GET。429/5xx 与网络故障重试，其余 4xx 立即暴露（agents.md §6）。"""
    requester = session or requests
    last_error = ""
    for attempt in range(retries):
        try:
            resp = requester.get(url, params=params, timeout=CALL_TIMEOUT_S)
        except requests.RequestException as exc:  # 网络级故障 → 退避后重试
            last_error = str(exc)
            time.sleep(2**attempt)
            continue
        if resp.status_code in (429, 500, 502, 503, 504):
            last_error = f"HTTP {resp.status_code}"
            time.sleep(2**attempt)
            continue
        if resp.status_code != 200:
            raise FredError(f"FRED 返回 HTTP {resp.status_code}：{resp.text[:500]}")
        return dict(resp.json())
    raise FredError(f"FRED 连续 {retries} 次请求失败：{last_error}")


def fetch_observations(
    series_id: str,
    api_key: str,
    observation_start: str = DEFAULT_OBSERVATION_START,
    session: Any = None,
) -> list[Vintage]:
    """拉取一个系列的全部版本区间。真正的网络调用都在这里。"""
    payload = _get_json(
        FRED_OBSERVATIONS_URL,
        {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": observation_start,
            "realtime_start": REALTIME_START,
            "realtime_end": REALTIME_END,
        },
        session=session,
    )
    return parse_observations(payload)


def raw_path(raw_dir: Path, series_id: str) -> Path:
    return raw_dir / "fred" / f"{series_id}.jsonl"


def _key(vintage: Vintage) -> str:
    return f"{vintage.date}|{vintage.realtime_start}"


def load_raw(path: Path) -> dict[str, Vintage]:
    """读 raw 层 JSONL → {date|realtime_start: Vintage}。文件不存在视为空。"""
    if not path.exists():
        return {}
    out: dict[str, Vintage] = {}
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            vintage = Vintage(
                date=str(rec["date"]),
                realtime_start=str(rec["realtime_start"]),
                value=_to_float(rec.get("value")),
            )
            out[_key(vintage)] = vintage
    return out


def dump_raw(path: Path, rows: Mapping[str, Vintage]) -> None:
    """按 (date, realtime_start) 排序覆盖写，先写临时文件再原子替换。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    ordered = sorted(rows.values(), key=lambda v: (v.date, v.realtime_start))
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for vintage in ordered:
            fh.write(
                json.dumps(
                    {"date": vintage.date, "realtime_start": vintage.realtime_start,
                     "value": vintage.value},
                    ensure_ascii=False,
                )
                + "\n"
            )
    os.replace(tmp, path)


def sync(
    series_ids: Sequence[str],
    raw_dir: Path,
    api_key: str,
    observation_start: str = DEFAULT_OBSERVATION_START,
    fetch: Callable[[str, str, str], list[Vintage]] | None = None,
) -> dict[str, Any]:
    """增量同步：拉取后按版本键 upsert，重复运行不产生重复行。"""
    fetcher = fetch or fetch_observations
    report: dict[str, Any] = {"observation_start": observation_start, "series": {}}
    for series_id in series_ids:
        if series_id not in SERIES_BY_ID:
            raise FredError(f"未登记的 FRED 系列 {series_id}（见 src/macro.py DEFAULT_SERIES）")
        path = raw_path(raw_dir, series_id)
        rows = load_raw(path)
        before = len(rows)
        fetched = fetcher(series_id, api_key, observation_start)
        for vintage in fetched:
            rows[_key(vintage)] = vintage
        dump_raw(path, rows)
        report["series"][series_id] = {
            "fetched": len(fetched),
            "rows_before": before,
            "rows_after": len(rows),
            "missing_values": sum(1 for v in fetched if v.value is None),
        }
    return report


# ---------------------------------------------------------------- 事件层


def availability_ms(vintage_date: str) -> int:
    """版本生效日 → 保守可用时点（该日 23:59:59.999 UTC）。

    FRED 只有日期级 realtime，没有公布时刻。取日末只会推迟可用，不会提前，
    因此上层特征不会用到「当时还没公布」的数值（agents.md §5.1）。
    """
    day = pd.Timestamp(str(vintage_date))
    day = day.tz_localize("UTC") if day.tzinfo is None else day.tz_convert("UTC")
    day = day.normalize()
    return int(day.timestamp() * 1000) + MS_PER_DAY - 1


def _prior_vintage_value(timeline: Sequence[tuple[str, float]], realtime_start: str) -> float | None:
    """在「期次 → [(版本日, 值)]」时间线上取 <= realtime_start 的最后一个值。

    这样算同比只会用到当时已经公布过的基数，不会拿后来的修订值回填（agents.md §5.1）。
    """
    best: float | None = None
    for start, value in timeline:
        if start <= realtime_start:
            best = value
        else:
            break
    return best


def yoy_lookup(vintages: Sequence[Vintage], months: int = 12) -> dict[tuple[str, str], float | None]:
    """逐版本计算同比（%）。返回 {(期次, 版本日): 同比 | None}。

    基数取「同一版本时点已知」的 months 个月前的数值：ALFRED 会把基数期反复修订，
    用最新基数算旧同比就是未来函数。缺基数（观测起点前 12 个月）给 None，
    对应发布日不入事件层，而不是补 0 或插值。
    """
    timeline: dict[str, list[tuple[str, float]]] = {}
    for vintage in sorted(vintages, key=lambda v: v.realtime_start):
        if vintage.value is not None:
            timeline.setdefault(vintage.date, []).append((vintage.realtime_start, vintage.value))

    out: dict[tuple[str, str], float | None] = {}
    for vintage in vintages:
        key = (vintage.date, vintage.realtime_start)
        if vintage.value is None:
            out[key] = None
            continue
        base_date = (pd.Timestamp(vintage.date) + pd.DateOffset(months=-months)).strftime("%Y-%m-%d")
        base = _prior_vintage_value(timeline.get(base_date, []), vintage.realtime_start)
        out[key] = None if not base else (vintage.value / base - 1.0) * 100.0
    return out


def events_from_vintages(spec: SeriesSpec, vintages: Sequence[Vintage]) -> list[NewsEvent]:
    """版本记录 → 发布事件：一个系列在一个版本日只出一条。

    必须按日聚合：ALFRED 的年度基准修订会在同一天改写数十个历史期次
    （实测 2025-02-07 非农单日 116 条、五系列合计 198 条），逐期入事件层会让
    feat_news_*_count 放大两个量级，等于把「一次修订」记成上百次信息冲击。
    聚合后取当日最新期次的值，被修订的期数写进 text 与 meta 审计。

    spec.transform == "yoy" 时，值先转同比再聚合（基数按 PIT 规则取，见 yoy_lookup）；
    转换后仍不可算（缺 12 个月基数）的期次跳过，不补 0。
    缺失值（"."）不参与聚合，也不入事件；forecast/previous 保持 NaN。
    """
    transformed = yoy_lookup(vintages) if spec.transform == "yoy" else None

    by_day: dict[str, list[tuple[Vintage, float]]] = {}
    for vintage in vintages:
        value = vintage.value if transformed is None else transformed[(vintage.date, vintage.realtime_start)]
        if value is None:
            continue
        by_day.setdefault(vintage.realtime_start, []).append((vintage, float(value)))

    events: list[NewsEvent] = []
    for day in sorted(by_day):
        group = sorted(by_day[day], key=lambda pair: pair[0].date)
        newest, value = group[-1]
        if spec.transform == "yoy":
            head = f"{spec.metric} {newest.date} 期同比 {value:.2f}%"
            unit = "%"
        else:
            suffix = f" {spec.unit}" if spec.unit else ""
            head = f"{spec.metric} {newest.date} 期公布值 {value:g}{suffix}"
            unit = spec.unit
        text = f"{head}（{spec.series_id}，{day} 发布"
        if len(group) > 1:
            text += f"；同日修订 {len(group) - 1} 个历史期次"
        events.append(
            NewsEvent(
                event_id=f"fred:{spec.series_id}:{day}",
                message_id=f"fred:{spec.series_id}",
                available_at_ms=availability_ms(day),
                kind="macro_release",
                metric=spec.metric,
                forecast=float("nan"),   # FRED 不给市场预期
                actual=value,
                previous=float("nan"),
                unit=unit,
                text=text + "）",
            )
        )
    return events


def build_events(
    series_ids: Sequence[str],
    raw_dir: Path,
    processed_dir: Path,
    meta_dir: Path,
) -> pd.DataFrame:
    """raw 层 → macro_events.parquet + 覆盖度审计。"""
    events: list[NewsEvent] = []
    raw_vintages: dict[str, int] = {}
    for series_id in series_ids:
        if series_id not in SERIES_BY_ID:
            raise FredError(f"未登记的 FRED 系列 {series_id}（见 src/macro.py DEFAULT_SERIES）")
        path = raw_path(raw_dir, series_id)
        vintages = load_raw(path)
        if not vintages:
            raise FredError(f"raw 层为空（{path}），先跑 python src/macro.py sync")
        raw_vintages[series_id] = len(vintages)
        events.extend(events_from_vintages(SERIES_BY_ID[series_id], list(vintages.values())))

    frame = events_frame(events)
    if not frame.empty:
        frame = frame.sort_values(["available_at_ms", "event_id"], kind="stable").reset_index(drop=True)

    out_dir = processed_dir / "news"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / OUT_NAME
    frame.to_parquet(out_path, index=False)

    meta_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "events_path": str(out_path),
        "n_events": int(len(frame)),
        "by_metric": frame["metric"].value_counts().to_dict() if not frame.empty else {},
        "n_with_actual": int(frame["actual"].notna().sum()) if not frame.empty else 0,
        # 本层没有预期值，意外值特征恒为 NaN，这里显式记账而不是留空
        "n_with_forecast": int(frame["forecast"].notna().sum()) if not frame.empty else 0,
        "first_available_ms": int(frame["available_at_ms"].min()) if not frame.empty else None,
        "last_available_ms": int(frame["available_at_ms"].max()) if not frame.empty else None,
        # 逐期版本数 vs 发布事件数：压缩比异常说明聚合失效或系列口径变了
        "raw_vintages": raw_vintages,
        "n_raw_vintages": int(sum(raw_vintages.values())),
        "note": "FRED 无市场预期；feat_news_surprise_last 对本源恒为 NaN",
    }
    (meta_dir / "macro_events.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return frame


# ---------------------------------------------------------------- CLI


def _load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    import yaml  # 局部导入：仅在 CLI 需要时使用

    return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FRED/ALFRED 宏观发布 → PIT 事件层")
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="拉取 FRED 版本历史到 raw 层（需 FRED_API_KEY）")
    p_sync.add_argument("--series", nargs="+", default=None, help="系列 id；缺省读 config.macro.series")
    p_sync.add_argument("--observation-start", default=None, help="观测起点 YYYY-MM-DD")

    p_events = sub.add_parser("events", help="raw 层 → macro_events.parquet")
    p_events.add_argument("--series", nargs="+", default=None)

    args = parser.parse_args(argv)
    cfg = _load_config(args.config)
    macro_cfg = cfg.get("macro") or {}
    paths = cfg.get("paths") or {}
    raw_dir = Path(paths.get("raw", "data/raw"))
    processed_dir = Path(paths.get("processed", "data/processed"))
    meta_dir = Path(paths.get("meta", "data/meta"))
    series_ids = list(
        args.series or macro_cfg.get("series") or [spec.series_id for spec in DEFAULT_SERIES]
    )

    try:
        if args.cmd == "sync":
            api_key = load_api_key()
            start = args.observation_start or str(
                macro_cfg.get("observation_start") or DEFAULT_OBSERVATION_START
            )
            report = sync(series_ids, raw_dir, api_key, start)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        frame = build_events(series_ids, raw_dir, processed_dir, meta_dir)
        print(f"[macro] events={len(frame)} metrics={frame['metric'].value_counts().to_dict()}")
        return 0
    except FredError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
