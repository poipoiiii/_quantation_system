"""src/web/optimize.py — 模型递归寻优循环。

一次运行 = 多轮「训练 → 验证 → 门槛筛选 → 依结果收窄搜索域 → 下一轮」，
每轮把搜索域、候选结果、选取理由落盘 experiments/opt_<run>/round_<n>/，
最终只在收尾时打开测试集一次（agents.md §5.7）。

纪律：
- 时间切分固定 train 60% / valid 20% / test 20%，禁止随机切分；
- 特征标准化只用训练段统计量，验证/测试段不回流；
- 门槛取 config.yaml 的 factor_thresholds，寻优过程不得自行放宽；
- 数据不足直接失败并说明，不用近似样本凑数（红线 5.10）；
- 循环可中止：中止时已完成的轮次保留，未完成轮次不写半成品。
"""

from __future__ import annotations

import copy
import json
import threading
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge

from src.ingest import FREQ_MS
from src.labels import forward_return
from src.research import information_ratio, rolling_ic

TRAIN_RATIO = 0.60
VALID_RATIO = 0.20
MAX_ROUNDS = 5
MIN_ROUNDS = 2


def _now_ms() -> int:
    return int(time.time() * 1000)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


@dataclass(frozen=True)
class Candidate:
    horizon: int        # 标签前瞻根数
    ic_window: int      # 评分滚动窗口（根）
    alpha: float        # Ridge 正则强度

    def label(self) -> str:
        return f"h{self.horizon}·w{self.ic_window}·a{self.alpha:g}"


@dataclass(frozen=True)
class Thresholds:
    ic_min: float = 0.03
    ir_min: float = 0.5
    ic_positive_ratio_min: float = 0.55

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "Thresholds":
        raw = (config.get("research") or {}).get("factor_thresholds") or {}
        return cls(
            ic_min=float(raw.get("ic_min", 0.03)),
            ir_min=float(raw.get("ir_min", 0.5)),
            ic_positive_ratio_min=float(raw.get("ic_positive_ratio_min", 0.55)),
        )

    def evaluate(self, metrics: dict[str, float]) -> tuple[bool, list[str]]:
        fails: list[str] = []
        if not (metrics["ic"] > self.ic_min):
            fails.append(f"IC {metrics['ic']:.4f} ≤ {self.ic_min}")
        if not (metrics["ir"] > self.ir_min):
            fails.append(f"IR {metrics['ir']:.3f} ≤ {self.ir_min}")
        if not (metrics["ic_positive_ratio"] > self.ic_positive_ratio_min):
            fails.append(
                f"正 IC 占比 {metrics['ic_positive_ratio']:.2%} ≤ {self.ic_positive_ratio_min:.0%}"
            )
        return (not fails), fails


def build_space(center: dict[str, Any], round_no: int) -> list[Candidate]:
    """第 n 轮在上一轮最优点附近收窄：偏移与倍率随轮次递减。"""
    h0 = max(1, int(center["horizon"]))
    w0 = max(30, int(center["ic_window"]))
    a0 = max(1e-4, float(center["alpha"]))
    h_step = max(1, 12 // round_no)
    w_muls = [(0.5, 1.0, 2.0), (0.75, 1.0, 1.3333), (0.9, 1.0, 1.1111)][min(round_no - 1, 2)]
    a_muls = [(0.1, 1.0, 10.0), (0.5, 1.0, 2.0), (0.8, 1.0, 1.25)][min(round_no - 1, 2)]

    horizons = sorted({max(1, h0 + d) for d in (-h_step, 0, h_step)})
    windows = sorted({max(30, int(w0 * m)) for m in w_muls})
    alphas = sorted({round(a0 * m, 6) for m in a_muls})
    return [Candidate(h, w, a) for h in horizons for w in windows for a in alphas]


def load_dataset(path: Path) -> tuple[pd.DataFrame, list[str]]:
    """读 processed Parquet，返回按时间排序的 DataFrame 与特征列。"""
    df = pd.read_parquet(path)
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError("processed Parquet 缺少 DatetimeIndex，先运行 src/ingest.py")
    df = df.sort_index()
    features = [c for c in df.columns if c.startswith("feat_")]
    if not features:
        raise KeyError("数据中无 feat_* 列，先运行 src/features.py")
    if "close" not in df.columns:
        raise KeyError("数据中无 close 列")
    return df, features


def _score(pred: pd.Series, label: pd.Series, window: int) -> dict[str, float] | None:
    ic = rolling_ic(pred, label, window).dropna()
    if len(ic) < 10:
        return None
    ir = information_ratio(ic)
    if np.isnan(ir):
        return None
    return {
        "ic": float(ic.mean()),
        "ir": float(ir),
        "ic_positive_ratio": float((ic > 0).mean()),
        "n_ic": int(len(ic)),
    }


def _fit_predict(
    frame: pd.DataFrame,
    features: list[str],
    alpha: float,
    fit_end: int,
    predict_slice: slice,
) -> pd.Series | None:
    """训练段拟合 + 目标段预测；标准化统计量只取训练段。"""
    train = frame.iloc[:fit_end]
    if len(train) < 200:
        return None
    mu = train[features].mean()
    sd = train[features].std(ddof=0).replace(0.0, 1.0)
    model = Ridge(alpha=alpha)
    model.fit((train[features] - mu) / sd, train["_y"])
    target = frame.iloc[predict_slice]
    if target.empty:
        return None
    pred = model.predict((target[features] - mu) / sd)
    return pd.Series(pred, index=target.index, name="pred")


class OptimizationManager:
    """单例后台寻优器：同一时刻只允许一个运行。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state: dict[str, Any] = self._blank_state()

    @property
    def experiments_dir(self) -> Path:
        return self.root / "experiments"

    @property
    def processed_dir(self) -> Path:
        return self.root / "data" / "processed"

    # -- 对外 -------------------------------------------------------------

    def status(self, config: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            state = copy.deepcopy(self._state)
        state["thresholds"] = asdict(Thresholds.from_config(config))
        state["history"] = self._history()
        state["blocker"] = self._blocker(state, config)
        return state

    def start(self, symbol: str, freq: str, rounds: int, config: dict[str, Any]) -> dict[str, Any]:
        symbol = (symbol or "").strip().upper()
        freq = (freq or "").strip()
        if freq not in FREQ_MS:
            raise ValueError(f"未知周期 {freq!r}")
        path = self.processed_dir / freq / f"{symbol}.parquet"
        if not path.exists():
            raise FileNotFoundError(f"缺少训练数据 {path}；先运行 ingest/features")
        rounds = max(MIN_ROUNDS, min(MAX_ROUNDS, int(rounds)))
        with self._lock:
            if self._state.get("state") == "running":
                raise RuntimeError("已有寻优任务在运行，先中止或等待完成")
            run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"_{symbol}_{freq}"
            self._stop.clear()
            self._state = {
                **self._blank_state(),
                "state": "running",
                "run_id": run_id,
                "symbol": symbol,
                "freq": freq,
                "rounds_planned": rounds,
                "started_ms": _now_ms(),
                "current_step": "载入数据",
            }
            thread = threading.Thread(
                target=self._run,
                args=(run_id, symbol, freq, rounds, config, path),
                name=f"optimize-{run_id}",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return self.status(config)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        with self._lock:
            if self._state.get("state") == "running":
                self._state["current_step"] = "正在中止（当前候选完成后停）"
        return {"ok": True, "message": "已发出中止信号，当前候选完成后停止并在下一轮前退出"}

    # -- 内部 -------------------------------------------------------------

    @staticmethod
    def _blank_state() -> dict[str, Any]:
        return {
            "state": "idle",
            "run_id": None,
            "symbol": None,
            "freq": None,
            "rounds_planned": 0,
            "rounds_done": 0,
            "current_round": None,
            "current_step": None,
            "current_candidate": None,
            "candidates_total": 0,
            "candidates_done": 0,
            "rounds": [],
            "final": None,
            "test_holdout": None,
            "verdict": None,
            "notes": [],
            "started_ms": None,
            "finished_ms": None,
            "updated_ms": _now_ms(),
        }

    def _blocker(self, state: dict[str, Any], config: dict[str, Any]) -> dict[str, Any] | None:
        if state.get("state") == "running":
            return None
        universe = config.get("universe") or {}
        symbols = universe.get("symbols") or ["BTCUSDT"]
        freqs = universe.get("freqs") or ["1h"]
        for symbol in symbols:
            for freq in freqs:
                if (self.processed_dir / freq / f"{symbol}.parquet").exists():
                    return None
        return {
            "code": "NO_DATA",
            "message": "data/processed 下没有可训练的数据集，寻优循环无法启动",
            "hint": (
                "先按 agents.md §3 走归档站：python src/download.py --symbols "
                f"{symbols[0]} --start 2022-01-01 --end 2025-12-31，"
                f"再 python src/ingest.py --symbols {symbols[0]} --freq {freqs[0]}，"
                f"然后 python src/features.py --symbols {symbols[0]} --freq {freqs[0]}"
            ),
        }

    def _history(self) -> list[dict[str, Any]]:
        if not self.experiments_dir.exists():
            return []
        rows: list[dict[str, Any]] = []
        for run_file in sorted(self.experiments_dir.glob("opt_*/run.json"), reverse=True)[:8]:
            try:
                run = json.loads(run_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            rows.append({
                "run_id": run.get("run_id"),
                "symbol": run.get("symbol"),
                "freq": run.get("freq"),
                "status": run.get("status"),
                "verdict": run.get("verdict"),
                "rounds_done": run.get("rounds_done"),
                "finished_ms": run.get("finished_ms"),
                "metrics": run.get("final_metrics"),
            })
        return rows

    def _update(self, **changes: Any) -> None:
        with self._lock:
            self._state.update(changes)
            self._state["updated_ms"] = _now_ms()

    def _run(
        self,
        run_id: str,
        symbol: str,
        freq: str,
        rounds: int,
        config: dict[str, Any],
        data_path: Path,
    ) -> None:
        run_dir = self.experiments_dir / f"opt_{run_id}"
        thresholds = Thresholds.from_config(config)
        started = _now_ms()
        try:
            df, features = load_dataset(data_path)
            if len(df) < 500:
                raise ValueError(f"样本仅 {len(df)} 行，少于 500 行，无法做时间切分，拒绝凑数")
            span = {
                "rows": int(len(df)),
                "first_ms": int(df.index[0].timestamp() * 1000),
                "last_ms": int(df.index[-1].timestamp() * 1000),
                "features": features,
            }
            self._update(current_step="划分时间切分", notes=[f"样本 {len(df)} 行 · {len(features)} 个特征"])

            center: dict[str, Any] = {
                "horizon": int((config.get("research") or {}).get("label_horizon", 24)),
                "ic_window": int((config.get("research") or {}).get("ic_window", 720)),
                "alpha": 1.0,
            }
            best_round: dict[str, Any] | None = None
            round_logs: list[dict[str, Any]] = []

            for round_no in range(1, rounds + 1):
                if self._stop.is_set():
                    break
                space = build_space(center, round_no)
                self._update(
                    current_round=round_no,
                    current_step="评估候选",
                    candidates_total=len(space),
                    candidates_done=0,
                    current_candidate=None,
                )
                evaluations: list[dict[str, Any]] = []
                for idx, cand in enumerate(space, start=1):
                    if self._stop.is_set():
                        break
                    self._update(
                        candidates_done=idx - 1,
                        current_candidate={"label": cand.label(), "params": asdict(cand)},
                    )
                    evaluations.append(self._evaluate_candidate(df, features, cand, thresholds))
                self._update(candidates_done=len(evaluations))

                scored = [e for e in evaluations if e.get("metrics")]
                if not scored:
                    raise ValueError(
                        f"第 {round_no} 轮全部候选无法计算 IC：验证段不足或特征全为 NaN，"
                        "请扩大样本后再跑"
                    )
                passing = [e for e in scored if e.get("gate_passed")]
                pool = passing or scored
                best = max(pool, key=lambda e: (e["metrics"]["ir"], e["metrics"]["ic"]))
                gate_passed, fails = thresholds.evaluate(best["metrics"])
                decision = (
                    f"下一轮在 h={best['params']['horizon']}、w={best['params']['ic_window']}、"
                    f"alpha={best['params']['alpha']:g} 附近收窄"
                    if round_no < rounds
                    else "最后一轮，转测试集终评"
                )
                round_record = {
                    "round": round_no,
                    "search_space": {
                        "horizons": sorted({e["params"]["horizon"] for e in evaluations}),
                        "windows": sorted({e["params"]["ic_window"] for e in evaluations}),
                        "alphas": sorted({e["params"]["alpha"] for e in evaluations}),
                    },
                    "evaluated": len(evaluations),
                    "best": best,
                    "gate_passed": gate_passed,
                    "gate_fails": fails,
                    "decision": decision,
                    "duration_ms": None,
                }
                round_logs.append(round_record)
                best_round = round_record
                center = dict(best["params"])

                _write_json(run_dir / f"round_{round_no}" / "params.json", {
                    "round": round_no,
                    "search_space": round_record["search_space"],
                    "thresholds": asdict(thresholds),
                    "split": {"train": TRAIN_RATIO, "valid": VALID_RATIO, "test": 1 - TRAIN_RATIO - VALID_RATIO},
                    "span": span,
                })
                _write_json(run_dir / f"round_{round_no}" / "metrics.json", {
                    "top5": sorted(scored, key=lambda e: (e["metrics"]["ir"], e["metrics"]["ic"]), reverse=True)[:5],
                    "all": evaluations,
                    "best": best,
                    "gate_passed": gate_passed,
                    "gate_fails": fails,
                    "decision": decision,
                })
                self._update(rounds_done=round_no, rounds=copy.deepcopy(round_logs))
                if self._stop.is_set():
                    break

            aborted = self._stop.is_set()
            if aborted:
                self._finalize(run_dir, run_id, symbol, freq, round_logs, None, "ABORTED",
                               status="aborted",
                               notes=["用户中止：已完成的轮次保留，未做测试集终评"],
                               span=span)
                return
            if best_round is None:
                raise ValueError("没有产生任何有效轮次")

            # —— 测试集只在此处打开一次（红线 §5.7）——
            self._update(current_step="测试集终评（只打开一次）", current_candidate=None)
            best_params = best_round["best"]["params"]
            holdout, holdout_reason = self._holdout(df, features, Candidate(**best_params), thresholds)
            gate_passed = best_round["gate_passed"]
            if holdout is None:
                verdict = "INSUFFICIENT"
                notes = [f"测试集终评无法计算：{holdout_reason}"]
            elif gate_passed and holdout["passed"]:
                verdict = "PASS"
                notes = ["验证段与测试集同时跨过门槛，可进入组合候选（仍需人工复核）"]
            else:
                verdict = "REJECT"
                notes = ["未同时跨过验证段与测试集门槛，不得进入组合"]
                if best_round["gate_fails"]:
                    notes.append("验证段未达标：" + "；".join(best_round["gate_fails"]))
                if holdout and holdout["fails"]:
                    notes.append("测试集未达标：" + "；".join(holdout["fails"]))

            self._finalize(run_dir, run_id, symbol, freq, round_logs, holdout, verdict,
                           status="done", notes=notes, span=span,
                           thresholds=thresholds, best=best_round["best"])
        except Exception as exc:  # 任何失败都要落盘原因，不静默
            error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
            _write_json(run_dir / "run.json", {
                "run_id": run_id,
                "symbol": symbol,
                "freq": freq,
                "status": "failed",
                "verdict": "FAILED",
                "started_ms": started,
                "finished_ms": _now_ms(),
                "rounds_planned": rounds,
                "rounds_done": self._state.get("rounds_done", 0),
                "rounds": self._state.get("rounds", []),
                "error": error,
            })
            self._update(
                state="failed",
                current_step="失败",
                finished_ms=_now_ms(),
                notes=[*(self._state.get("notes") or []), error],
            )

    def _evaluate_candidate(
        self,
        df: pd.DataFrame,
        features: list[str],
        cand: Candidate,
        thresholds: Thresholds,
    ) -> dict[str, Any]:
        base = {"params": asdict(cand), "label": cand.label()}
        label = forward_return(df["close"], cand.horizon).rename("_y")
        frame = pd.concat([df[features], label], axis=1).dropna()
        n = len(frame)
        i1, i2 = int(n * TRAIN_RATIO), int(n * (TRAIN_RATIO + VALID_RATIO))
        if i1 < 200 or i2 - i1 < 50 or n - i2 < 50:
            return {**base, "metrics": None, "reason": f"切分后样本不足（train {i1} / valid {i2 - i1} / test {n - i2}）"}
        if i2 - i1 <= cand.ic_window + 10:
            return {**base, "metrics": None, "reason": f"验证段 {i2 - i1} 行不足以覆盖 IC 窗口 {cand.ic_window}"}

        pred = _fit_predict(frame, features, cand.alpha, i1, slice(i1, i2))
        if pred is None:
            return {**base, "metrics": None, "reason": "验证段预测失败"}
        metrics = _score(pred, frame["_y"].iloc[i1:i2], cand.ic_window)
        if metrics is None:
            return {**base, "metrics": None, "reason": "验证段 IC 有效点不足 10 个"}
        passed, fails = thresholds.evaluate(metrics)
        return {**base, "metrics": metrics, "gate_passed": passed, "gate_fails": fails}

    def _holdout(
        self,
        df: pd.DataFrame,
        features: list[str],
        cand: Candidate,
        thresholds: Thresholds,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """train+valid 重新拟合，测试段只评估这一次。"""
        label = forward_return(df["close"], cand.horizon).rename("_y")
        frame = pd.concat([df[features], label], axis=1).dropna()
        n = len(frame)
        i1, i2 = int(n * TRAIN_RATIO), int(n * (TRAIN_RATIO + VALID_RATIO))
        if n - i2 < 50:
            return None, f"测试段仅 {n - i2} 行"
        if n - i2 <= cand.ic_window + 10:
            return None, f"测试段 {n - i2} 行不足以覆盖 IC 窗口 {cand.ic_window}"
        pred = _fit_predict(frame, features, cand.alpha, i2, slice(i2, n))
        if pred is None:
            return None, "测试段预测失败"
        metrics = _score(pred, frame["_y"].iloc[i2:n], cand.ic_window)
        if metrics is None:
            return None, "测试段 IC 有效点不足 10 个"
        passed, fails = thresholds.evaluate(metrics)
        return {**metrics, "passed": passed, "fails": fails, "rows": int(n - i2)}, None

    def _finalize(
        self,
        run_dir: Path,
        run_id: str,
        symbol: str,
        freq: str,
        round_logs: list[dict[str, Any]],
        holdout: dict[str, Any] | None,
        verdict: str | None,
        *,
        status: str,
        notes: list[str],
        span: dict[str, Any] | None = None,
        thresholds: Thresholds | None = None,
        best: dict[str, Any] | None = None,
    ) -> None:
        finished = _now_ms()
        final_metrics = {
            **(best["metrics"] if best else {}),
            "gate_passed": bool(best["gate_passed"]) if best else False,
            "test": holdout,
            "verdict": verdict,
        }
        run = {
            "run_id": run_id,
            "symbol": symbol,
            "freq": freq,
            "runner": "optimize",
            "status": status,
            "verdict": verdict,
            "started_ms": self._state.get("started_ms"),
            "finished_ms": finished,
            "rounds_planned": self._state.get("rounds_planned"),
            "rounds_done": len(round_logs),
            "rounds": round_logs,
            "final_params": best["params"] if best else None,
            "final_metrics": final_metrics,
            "test_holdout": holdout,
            "notes": notes,
            "span": span,
            "thresholds": asdict(thresholds) if thresholds else None,
        }
        _write_json(run_dir / "run.json", run)
        _write_json(run_dir / "params.json", {
            "runner": "optimize",
            "run_id": run_id,
            "symbol": symbol,
            "freq": freq,
            "final_params": best["params"] if best else None,
            "split": {"train": TRAIN_RATIO, "valid": VALID_RATIO, "test": 1 - TRAIN_RATIO - VALID_RATIO},
            "thresholds": asdict(thresholds) if thresholds else None,
        })
        _write_json(run_dir / "metrics.json", final_metrics)
        self._update(
            state=status,
            rounds=round_logs,
            rounds_done=len(round_logs),
            final=best,
            test_holdout=holdout,
            verdict=verdict,
            notes=notes,
            finished_ms=finished,
            current_step="完成" if status == "done" else ("已中止" if status == "aborted" else "失败"),
            current_candidate=None,
        )
