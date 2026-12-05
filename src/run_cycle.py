"""run_cycle.py — 因子研究一轮的编排器（只编排，不重写研究逻辑）。

硬性边界（违反即视为脚本失控）：
1. 只读预登记，不写预登记。预登记是人的动作，`registered_by` 必须是 "human"；
2. 跑完判定完就停，绝不自动决定下一轮跑什么；
3. 结果符号与预登记方向相反时，只记 REDLINE_13 警告并照常归档，不改符号重跑；
4. 门槛只从 research.py 的常量 import，不在这里重复定义。

用法（必须用 -m，与 src/funding.py 一致）：
    python -m src.run_cycle --factor feat_lowvol_20 --stage run
    python -m src.run_cycle --factor feat_lowvol_20 --stage archive --status REJECT
    python -m src.run_cycle --list-candidates
    python -m src.run_cycle --loop
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# 兼容 `python src/run_cycle.py`（此时 sys.path[0] 是 src/，导入不到 src.*）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.research import DEFAULT_IC_MIN, DEFAULT_IR_MIN, DEFAULT_POS_RATIO_MIN

# 预登记必填字段（FR-1）
REQUIRED_FIELDS: tuple[str, ...] = (
    "factor", "direction", "direction_rationale", "window", "ic_freq",
    "min_symbols", "start", "end", "universe_rule", "registered_at", "registered_by",
)

# 判定阈值：唯一来源是 research.py 的常量（FR-5，禁止散落）
THRESHOLDS: dict[str, float] = {
    "ic_min": DEFAULT_IC_MIN,
    "ir_min": DEFAULT_IR_MIN,
    "pos_ratio_min": DEFAULT_POS_RATIO_MIN,
}

# MONITOR 的 IR 容差：距门槛不足 0.05 视为接近门槛
NEAR_THRESHOLD_TOL = 0.05

# 项目既定的时间切分（预登记未显式给 split 时使用）
DEFAULT_SPLIT: dict[str, tuple[str, str]] = {
    "dev": ("2022-01-01", "2024-12-31"),
    "holdout": ("2025-01-01", "2026-11-30"),
}

# 全池轮次（92 标的）实测的有效宽度估计，用于第四项披露的折算基准
FULL_POOL_SYMBOLS = 92
FULL_POOL_EFFECTIVE_BREADTH = 37

# 四项强制披露中前三项与标的池无关，文案固定
FIXED_DISCLOSURE: dict[str, str] = {
    "survivorship_bias": "标的池只含至今仍存续的合约，退市标的（LUNA、MATIC 等）未纳入，存在幸存者偏差",
    "no_liquidity_filter": "未按成交额筛选，小币噪声仍在池内，只剔除了 24 根成交量全为 0 的僵尸标的",
    "overlapping_labels": "24 根标签重叠 23 根，日频 IC 序列自相关，IR 是上限估计",
}


def mandatory_disclosure(n_symbols: int | None) -> dict[str, str]:
    """四项强制披露（FR-4 / 红线 14）：缺一即视为结论高估。

    前三项文案固定；第四项按本轮**实际**名义标的数参数化——把 20 标的轮次的有效
    宽度直接写成「92 标的约 37」会让读者高估这一轮的宽度，等于低估门槛。
    """
    if n_symbols == FULL_POOL_SYMBOLS:
        effective = (
            f"IR ≈ IC·sqrt(有效宽度)；{FULL_POOL_SYMBOLS} 个名义标的的有效宽度约 "
            f"{FULL_POOL_EFFECTIVE_BREADTH}，扩标的数不等于扩独立信息"
        )
    elif n_symbols:
        breadth = max(2, round(FULL_POOL_EFFECTIVE_BREADTH * n_symbols / FULL_POOL_SYMBOLS))
        if breadth == FULL_POOL_EFFECTIVE_BREADTH:
            # 缩池幅度很小（如 91 标的全池）时不要写出「约 37（92 标的约 37）」这种废话
            effective = (
                f"IR ≈ IC·sqrt(有效宽度)；本轮名义标的 {n_symbols} 个，有效宽度约 {breadth}，"
                "与全池轮次同量级，扩标的数不等于扩独立信息"
            )
        else:
            effective = (
                f"IR ≈ IC·sqrt(有效宽度)；本轮名义标的 {n_symbols} 个，有效宽度粗估约 {breadth}"
                f"（全池 {FULL_POOL_SYMBOLS} 标的实测约 {FULL_POOL_EFFECTIVE_BREADTH}，按标的数等比折算，"
                "只折算了缩池损失、不含相关性结构变化），扩标的数不等于扩独立信息"
            )
    else:
        effective = (
            "IR ≈ IC·sqrt(有效宽度)；本轮名义标的数未记录，有效宽度必然小于名义数，"
            "扩标的数不等于扩独立信息"
        )
    return {**FIXED_DISCLOSURE, "effective_breadth": effective}


STATUS_TO_ARCHIVE: dict[str, str] = {
    "REJECT": "rejected_no_cross_sectional_information",
    "MONITOR": "monitor_only_not_in_portfolio",
    "PASS": "passed_pending_simulation",
}

EXIT_OK = 0
EXIT_BAD_PREREG = 2
EXIT_RESEARCH_FAILED = 3
EXIT_ARCHIVE_CONFLICT = 4


class PreregError(RuntimeError):
    """预登记缺失或字段不合法。"""


@dataclass(frozen=True)
class Paths:
    """一次运行涉及的所有落盘位置，都挂在 root 下（便于测试注入临时目录）。"""

    root: Path

    @property
    def meta(self) -> Path:
        return self.root / "data" / "meta"

    @property
    def experiments(self) -> Path:
        return self.root / "experiments"

    def prereg(self, factor: str) -> Path:
        return self.meta / f"pre_registration_{factor}.json"

    def summary(self, factor: str) -> Path:
        return self.meta / f"summary_{factor}.json"

    def summary_md(self, factor: str) -> Path:
        return self.meta / f"summary_{factor}.md"

    def archived(self, factor: str) -> Path:
        return self.meta / f"archived_{factor}.json"

    def candidates(self) -> Path:
        return self.meta / "candidates.json"

    def status_qualifiers(self) -> Path:
        return self.meta / "status_qualifiers.json"

    def log(self) -> Path:
        return self.meta / "run_cycle.log"

    def research_out(self, factor: str) -> Path:
        return self.experiments / f"research_cs_{factor}.json"


# ---------------------------------------------------------------- 基础工具


def atomic_write_text(path: Path, text: str) -> None:
    """原子写：先写同目录临时文件再 os.replace，避免中途失败留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False))


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().replace(microsecond=0).isoformat()


def file_sha256(path: Path) -> str:
    """文件内容哈希；归档证据链用它证明「当时读到的就是这个文件」。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def append_log(paths: Paths, factor: str, stage: str, status: str,
               exit_code: int, warnings: list[str]) -> None:
    """审计日志：每行一条 JSON，记录谁在什么时候跑了什么、判了什么（FR-8）。"""
    line = json.dumps({
        "timestamp": now_iso(),
        "factor": factor,
        "stage": stage,
        "status": status,
        "exit_code": exit_code,
        "warnings": warnings,
    }, ensure_ascii=False)
    paths.meta.mkdir(parents=True, exist_ok=True)
    with paths.log().open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")


# ---------------------------------------------------------------- 预登记


def load_prereg(paths: Paths, factor: str) -> dict[str, Any]:
    """读取并校验预登记。缺文件或字段不合法时抛 PreregError（调用方退 2）。"""
    path = paths.prereg(factor)
    if not path.exists():
        raise PreregError(f"缺少预登记文件 {path}；预登记是人的动作，脚本不会代写")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PreregError(f"预登记 {path} 不是合法 JSON：{exc}") from exc

    missing = [k for k in REQUIRED_FIELDS if data.get(k) in (None, "")]
    if missing:
        raise PreregError(f"预登记 {path} 缺少必填字段：{missing}")

    if data["factor"] != factor:
        raise PreregError(f"预登记 factor={data['factor']!r} 与命令行 --factor={factor!r} 不一致")
    if data["direction"] not in ("positive", "negative"):
        raise PreregError(f"direction 必须是 positive/negative，实际 {data['direction']!r}")
    if data["registered_by"] != "human":
        raise PreregError(f"registered_by 必须是 'human'，实际 {data['registered_by']!r}")
    if int(data["min_symbols"]) < 2:
        raise PreregError(f"min_symbols 必须 >= 2，实际 {data['min_symbols']}")
    return data


def load_qualifier(paths: Paths, factor: str) -> dict[str, Any] | None:
    """读取人工填写的结论限定语（status_qualifier / related_hypotheses）。

    限定语是人的判断，脚本只负责把它注入摘要、Markdown 顶部与归档，不生成、不改写。
    文件不存在返回 None，不影响判定。
    """
    path = paths.status_qualifiers()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PreregError(f"{path} 不是合法 JSON：{exc}") from exc
    return (payload.get("qualifiers") or {}).get(factor)


def split_ranges(prereg: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """三段区间：full 用预登记的 start/end，dev/holdout 用预登记 split 或项目默认。"""
    split = prereg.get("split") or {}
    dev = split.get("development") or list(DEFAULT_SPLIT["dev"])
    holdout = split.get("confirmation") or list(DEFAULT_SPLIT["holdout"])
    return {
        "full": (prereg["start"], prereg["end"]),
        "dev": (dev[0], dev[1]),
        "holdout": (holdout[0], holdout[1]),
    }


# ---------------------------------------------------------------- 执行


def research_segment(
    paths: Paths,
    prereg: dict[str, Any],
    start: str,
    end: str,
    out_path: Path,
) -> list[dict[str, Any]]:
    """调用 src/research.py 跑一个区段，返回其产出的报告列表。

    单独成函数是为了让测试能注入结果，不必真的跑一遍全量数据。
    """
    cmd = [
        sys.executable, "-m", "src.research",
        "--symbols", "config",
        "--freq", str(prereg["window"]),
        "--mode", "cs",
        "--ic-freq", str(prereg["ic_freq"]),
        "--min-symbols", str(int(prereg["min_symbols"])),
        "--start", start,
        "--end", end,
        "--factor", str(prereg["factor"]),
        "--out", str(out_path),
        "--ic-min", str(THRESHOLDS["ic_min"]),
        "--ir-min", str(THRESHOLDS["ir_min"]),
        "--pos-ratio-min", str(THRESHOLDS["pos_ratio_min"]),
    ]
    result = subprocess.run(cmd, cwd=str(paths.root), capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"research.py 失败（exit={result.returncode}）\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise RuntimeError(f"{out_path} 结构异常：期望列表")
    return payload


def pick_metrics(rows: list[dict[str, Any]], factor: str) -> dict[str, Any]:
    """从研究产物中取出该因子的 IC/IR/正占比与实际参与标的数。"""
    for row in rows:
        if row.get("feature") == factor:
            n_symbols = row.get("n_symbols")
            return {
                "ic": float(row["ic_mean"]),
                "ir": float(row["ic_ir"]),
                "pos_ratio": float(row["ic_positive_ratio"]),
                "n_symbols": int(n_symbols) if n_symbols is not None else None,
            }
    raise RuntimeError(f"研究产物中找不到因子 {factor!r}")


def collect_metrics(
    paths: Paths,
    prereg: dict[str, Any],
    runner: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """依次跑 full / dev / holdout 三段，返回三段指标。"""
    run = runner or research_segment
    metrics: dict[str, dict[str, Any]] = {}
    for name, (start, end) in split_ranges(prereg).items():
        out_path = paths.research_out(f"{prereg['factor']}_{name}")
        rows = run(paths, prereg, start, end, out_path)
        metrics[name] = pick_metrics(rows, str(prereg["factor"]))
    return metrics


# ---------------------------------------------------------------- 判定


def judge(metric: dict[str, float], direction: str) -> tuple[str, list[str]]:
    """按红线 8 判定 PASS / MONITOR / REJECT，并给出警告列表。

    符号纪律：direction 为 negative 时把 IC/IR 取反、正占比换成 (1-正占比) 再比门槛，
    否则负向假设永远不可能通过。符号与预登记相反只记 REDLINE_13，不改符号重跑。
    """
    warnings: list[str] = []
    ic = metric["ic"]
    ir = metric["ir"]
    pos = metric["pos_ratio"]

    actual = "positive" if ic > 0 else ("negative" if ic < 0 else "none")
    if actual != "none" and actual != direction:
        warnings.append(
            f"REDLINE_13: 结果 IC={ic:+.4f} 方向为 {actual}，与预登记 direction={direction} 相反；"
            "只记录不纠正，禁止改符号重跑"
        )

    abs_ic = abs(ic)
    abs_ir = abs(ir)
    eff_pos = pos if direction == "positive" else 1.0 - pos

    passed = (
        abs_ic >= THRESHOLDS["ic_min"]
        and abs_ir >= THRESHOLDS["ir_min"]
        and eff_pos >= THRESHOLDS["pos_ratio_min"]
    )
    if passed:
        return "PASS", warnings

    near = abs_ic >= THRESHOLDS["ic_min"] and abs_ir >= THRESHOLDS["ir_min"] - NEAR_THRESHOLD_TOL
    if near:
        warnings.append(
            f"NEAR_THRESHOLD: |IR|={abs_ir:.3f} 距门槛 {THRESHOLDS['ir_min']} 不足 "
            f"{NEAR_THRESHOLD_TOL}，按 MONITOR 处理，不入组合"
        )
        return "MONITOR", warnings
    return "REJECT", warnings


# ---------------------------------------------------------------- 摘要


def build_summary(
    prereg: dict[str, Any],
    metrics: dict[str, dict[str, Any]],
    status: str,
    warnings: list[str],
    status_basis: str,
    previous: dict[str, Any] | None,
) -> dict[str, Any]:
    delta: dict[str, Any] | None = None
    if previous:
        prev = previous.get("metrics", {}).get(status_basis) or {}
        cur = metrics[status_basis]
        if prev:
            delta = {
                "segment": status_basis,
                "ic_delta": round(cur["ic"] - float(prev["ic"]), 6),
                "ir_delta": round(cur["ir"] - float(prev["ir"]), 6),
                "sign_flipped": (cur["ic"] > 0) != (float(prev["ic"]) > 0),
            }

    return {
        "factor": prereg["factor"],
        "run_at": now_iso(),
        "status": status,
        "status_basis": status_basis,
        "prereg_direction": prereg["direction"],
        "metrics": {
            name: {
                "ic": round(metrics[name]["ic"], 6),
                "ir": round(metrics[name]["ir"], 6),
                "pos_ratio": round(metrics[name]["pos_ratio"], 6),
            }
            for name in ("full", "dev", "holdout")
        },
        "warnings": warnings,
        "mandatory_disclosure": mandatory_disclosure(metrics[status_basis].get("n_symbols")),
        "delta_vs_previous": delta,
        # 限定语默认空；由 load_qualifier 按人工填写的内容覆盖，保证字段结构稳定
        "status_qualifier": None,
        "status_qualifier_reason": "",
        "status_warning": "",
        "related_hypotheses": [],
    }


def apply_qualifier(summary: dict[str, Any], qualifier: dict[str, Any] | None) -> None:
    """把人工限定语写进摘要：prior 结论的限制必须比 status 更显眼。"""
    if not qualifier:
        return
    summary["status_qualifier"] = qualifier.get("status_qualifier")
    summary["status_qualifier_reason"] = qualifier.get("reason", "")
    summary["status_warning"] = qualifier.get("warning", "不可直接配置权重")
    summary["related_hypotheses"] = qualifier.get("related_hypotheses") or []


def render_qualifier_banner(summary: dict[str, Any]) -> str:
    """限定语横幅：放在 Markdown 最上方，位置比 status 更显眼。

    有 status_qualifier 时，先告诉读者「这个 PASS 不能直接用」，再讲指标；
    否则一张 PASS 表格会被单独引用出去。
    """
    qualifier = summary.get("status_qualifier")
    if not qualifier:
        return ""
    warning = summary.get("status_warning") or "不可直接配置权重"
    reason = summary.get("status_qualifier_reason") or ""
    lines = [f"> **{warning}**", f"> status_qualifier = `{qualifier}`"]
    if reason:
        lines.append(f"> {reason}")
    related = summary.get("related_hypotheses") or []
    if related:
        items = "；".join(
            f"{r.get('factor')}（{r.get('relation', '同族假设')}）" for r in related
        )
        lines.append(f"> 同族假设：{items}；引用本结论时必须同时引用，禁止单引")
    return "\n".join(lines) + "\n\n"


def render_markdown(summary: dict[str, Any]) -> str:
    m = summary["metrics"]
    rows = "\n".join(
        f"| {name} | {m[name]['ic']:+.4f} | {m[name]['ir']:+.3f} | {m[name]['pos_ratio']:.2f} |"
        for name in ("full", "dev", "holdout")
    )
    warnings = "\n".join(f"- {w}" for w in summary["warnings"]) or "- 无"
    delta = summary["delta_vs_previous"]
    delta_text = "首次运行，无对比" if not delta else (
        f"以 {delta['segment']} 段为基准：IC {delta['ic_delta']:+.4f}、"
        f"IR {delta['ir_delta']:+.3f}、符号翻转={delta['sign_flipped']}"
    )
    disclosure = "\n".join(f"- **{k}**：{v}" for k, v in summary["mandatory_disclosure"].items())
    qualifier = render_qualifier_banner(summary)
    return f"""# 因子评审：{summary['factor']}

{qualifier}- 运行时间：{summary['run_at']}
- 判定：**{summary['status']}**（依据 {summary['status_basis']} 段）
- 预登记方向：{summary['prereg_direction']}
- 与上一版对比：{delta_text}

| 区段 | IC | IR | 正占比 |
|---|---|---|---|
{rows}

## 警告

{warnings}

## 强制披露（缺一即视为结论高估）

{disclosure}
"""


# ---------------------------------------------------------------- 归档


def build_evidence_chain(
    paths: Paths,
    prereg: dict[str, Any],
    summary: dict[str, Any],
    status: str,
) -> list[dict[str, Any]]:
    """证据链：预登记 → 三段研究产物 → 摘要，逐项带 sha256。

    归档只写结论时，事后无法证明「当时读到的是哪份文件、门槛是否被改过」。
    这里把链路上的每个文件连哈希一起冻进归档，最后一项是判定依据本身。
    """
    links: list[tuple[str, Path | None, str]] = [
        ("pre_registration", paths.prereg(prereg["factor"]),
         "人的预登记：方向、窗口、标的池在看结果前冻结"),
    ]
    if paths.status_qualifiers().exists():
        links.append(("status_qualifiers", paths.status_qualifiers(),
                      "人工限定的结论限定语与同族假设，决定本轮结论能否被单独引用"))
    for name in ("full", "dev", "holdout"):
        links.append((f"research_{name}", paths.research_out(f"{prereg['factor']}_{name}"),
                      f"{name} 段截面 IC 原始产物（IC/IR/正占比由此而来）"))
    links.append(("summary", paths.summary(prereg["factor"]), "本轮判定摘要，即本归档指标的来源"))

    chain: list[dict[str, Any]] = []
    for step, (role, path, note) in enumerate(links, start=1):
        chain.append({
            "step": step,
            "role": role,
            "path": path.relative_to(paths.root).as_posix() if path else None,
            "sha256": file_sha256(path) if path and path.exists() else None,
            "note": note,
        })

    m = summary["metrics"][summary["status_basis"]]
    chain.append({
        "step": len(chain) + 1,
        "role": "judgement",
        "path": None,
        "sha256": None,
        "note": (
            f"依据 {summary['status_basis']} 段 IC={m['ic']:+.6f}、IR={m['ir']:+.3f}、"
            f"正占比={m['pos_ratio']:.3f}；门槛 |IC|>={THRESHOLDS['ic_min']}、"
            f"|IR|>={THRESHOLDS['ir_min']}、方向调整后正占比>={THRESHOLDS['pos_ratio_min']}"
            f"（常量来自 src/research.py）→ {status}"
        ),
    })
    return chain


def archive_factor(
    paths: Paths,
    prereg: dict[str, Any],
    summary: dict[str, Any],
    status: str,
    force: bool,
) -> Path:
    """写归档文件；已存在且无 --force 时抛 FileExistsError。"""
    path = paths.archived(prereg["factor"])
    if path.exists() and not force:
        raise FileExistsError(f"{path} 已存在；确需覆盖请显式传 --force")
    payload = {
        "factor": prereg["factor"],
        "status": STATUS_TO_ARCHIVE[status],
        "frozen": "禁止再改符号/窗口/聚合频率/标的池重试",
        "final_metrics": summary["metrics"],
        "status_basis": summary["status_basis"],
        "status_qualifier": summary.get("status_qualifier"),
        "status_qualifier_reason": summary.get("status_qualifier_reason", ""),
        "related_hypotheses": summary.get("related_hypotheses") or [],
        "warnings": summary["warnings"],
        "archived_at": now_iso(),
        "forced": bool(force and path.exists()),
        "evidence_chain": build_evidence_chain(paths, prereg, summary, status),
        "prereg": prereg,
    }
    atomic_write_json(path, payload)
    return path


# ---------------------------------------------------------------- 主流程


def run_once(
    paths: Paths,
    factor: str,
    stage: str,
    status_override: str | None,
    force: bool,
    runner: Callable[..., list[dict[str, Any]]] | None = None,
) -> int:
    prereg = load_prereg(paths, factor)
    metrics = collect_metrics(paths, prereg, runner)

    basis = "holdout" if "holdout" in metrics else "full"
    status, warnings = judge(metrics[basis], str(prereg["direction"]))
    # FR-5：--force 覆盖已存在的归档必须在日志里留痕，不能只写在归档文件里
    overwriting = stage == "archive" and force and paths.archived(factor).exists()
    if overwriting:
        warnings.append(
            f"FORCED_OVERWRITE: 显式 --force 覆盖了已存在的归档 {paths.archived(factor).name}"
        )
    if status_override and status_override != status:
        warnings.append(
            f"STATUS_OVERRIDE: 命令行指定 {status_override}，与自动判定 {status} 不一致"
        )
        status = status_override

    previous = None
    if paths.summary(factor).exists():
        previous = json.loads(paths.summary(factor).read_text(encoding="utf-8"))

    summary = build_summary(prereg, metrics, status, warnings, basis, previous)
    apply_qualifier(summary, load_qualifier(paths, factor))
    atomic_write_json(paths.summary(factor), summary)
    atomic_write_text(paths.summary_md(factor), render_markdown(summary))
    print(render_markdown(summary))

    if stage == "archive":
        try:
            path = archive_factor(paths, prereg, summary, status, force)
        except FileExistsError as exc:
            print(f"[归档拒绝] {exc}", file=sys.stderr)
            append_log(paths, factor, stage, status, EXIT_ARCHIVE_CONFLICT, warnings)
            return EXIT_ARCHIVE_CONFLICT
        print(f"[归档] {path}")

    append_log(paths, factor, stage, status, EXIT_OK, warnings)
    return EXIT_OK


def list_candidates(paths: Paths) -> int:
    """只打印候选清单，绝不执行（FR-6）。"""
    path = paths.candidates()
    if not path.exists():
        print(f"没有候选清单 {path}", file=sys.stderr)
        return EXIT_OK
    payload = json.loads(path.read_text(encoding="utf-8"))
    print(f"候选下一步（更新于 {payload.get('updated_at', '未记录')}）—— 只打印，不执行\n")
    for item in payload.get("candidates", []):
        print(f"- {item.get('id')}: {item.get('description', '')}")
        print(f"    成本：{item.get('estimated_cost', '未评估')}；"
              f"需要预登记：{item.get('requires_prereg', True)}；状态：{item.get('status', '未开始')}")
        if item.get("note"):
            print(f"    备注：{item['note']}")
    return EXIT_OK


def loop(paths: Paths, stage: str, force: bool,
         reader: Callable[[str], str] | None = None) -> int:
    """半自动循环：跑完一轮就阻塞等人输入下一个 factor，绝不自动推进（FR-7）。"""
    ask = reader or input
    while True:
        try:
            answer = ask("\n下一个 factor（输入 exit 结束）：").strip()
        except EOFError:
            print("\n[loop] 无人工输入，按规则停止。")
            return EXIT_OK
        if answer in ("exit", "quit"):
            return EXIT_OK
        if not answer:
            continue  # 空输入继续等，不自动选下一个
        try:
            run_once(paths, answer, stage=stage, status_override=None, force=force)
        except PreregError as exc:
            print(f"[预登记拒绝] {exc}", file=sys.stderr)
            append_log(paths, answer, stage or "run", "BAD_PREREG", EXIT_BAD_PREREG, [str(exc)])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="因子研究一轮的编排器（只编排，不重写研究）")
    parser.add_argument("--factor", default=None, help="已预登记的因子名")
    parser.add_argument("--stage", choices=("run", "archive"), default="run")
    parser.add_argument("--status", choices=("PASS", "MONITOR", "REJECT"), default=None,
                        help="仅 --stage archive；不传则用自动判定结果")
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的归档文件")
    parser.add_argument("--list-candidates", action="store_true", help="只打印候选下一步")
    parser.add_argument("--loop", action="store_true", help="半自动循环，跑完等人输入")
    parser.add_argument("--root", type=Path, default=Path("."), help="项目根目录")
    args = parser.parse_args(argv)

    paths = Paths(root=args.root.resolve())

    if args.list_candidates:
        return list_candidates(paths)

    if args.loop:
        return loop(paths, args.stage, args.force)

    if not args.factor:
        parser.error("需要 --factor（或用 --list-candidates / --loop）")

    try:
        load_prereg(paths, args.factor)
    except PreregError as exc:
        print(f"[预登记拒绝] {exc}", file=sys.stderr)
        append_log(paths, args.factor, args.stage, "BAD_PREREG", EXIT_BAD_PREREG, [str(exc)])
        return EXIT_BAD_PREREG

    try:
        return run_once(paths, args.factor, args.stage, args.status, args.force)
    except PreregError as exc:
        print(f"[预登记拒绝] {exc}", file=sys.stderr)
        append_log(paths, args.factor, args.stage, "BAD_PREREG", EXIT_BAD_PREREG, [str(exc)])
        return EXIT_BAD_PREREG
    except RuntimeError as exc:
        print(f"[研究执行失败] {exc}", file=sys.stderr)
        append_log(paths, args.factor, args.stage, "RESEARCH_FAILED", EXIT_RESEARCH_FAILED, [str(exc)])
        return EXIT_RESEARCH_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
