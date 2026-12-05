"""src/rebalance_weekly.py — 周频再平衡检验（预登记：data/meta/pre_registration_rebalance_weekly.json）。

回答的问题只有一个：把再平衡从每天降到每 7 天，同一个 lowvol 信号在
「手续费 + 滑点 + 资金费率」全成本口径下还能不能赚钱。

纪律：
- §5.1 无未来函数：信号与权重都取自该 bar 收盘时已知的值，收益取其后第 7 天；
- §5.7 时间切分：development / confirmation 由预登记文件给出；
- §5.9 计入成本：CostModel 的手续费+滑点，外加资金费率 1bp/8h × 3 次/天 × 7 天。

运行：python -m src.rebalance_weekly
输出：experiments/rebalance_weekly.json
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from src.backtest import CostModel

ROOT = Path(__file__).resolve().parents[1]
PRE_REG = ROOT / "data" / "meta" / "pre_registration_rebalance_weekly.json"
PROCESSED = ROOT / "data" / "processed" / "1h"
OUT = ROOT / "experiments" / "rebalance_weekly.json"

COST_MODEL = CostModel()
COST_RATE = COST_MODEL.per_side_bps / 10_000.0
FUNDING_PER_DAY = COST_MODEL.funding_bps_per_8h * 3 / 10_000.0
STEP = 7
LEGS = 4


def load_panels(symbols: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    closes, vols = {}, {}
    for symbol in symbols:
        path = PROCESSED / f"{symbol}.parquet"
        if not path.exists():
            continue
        df = pd.read_parquet(path, columns=["close", "feat_vol_20"])
        df.index = df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")
        daily = df[df.index.hour == 0]
        closes[symbol] = daily["close"]
        vols[symbol] = daily["feat_vol_20"]
    return pd.DataFrame(closes).sort_index(), pd.DataFrame(vols).sort_index()


def run(close_d: pd.DataFrame, vol_d: pd.DataFrame) -> pd.DataFrame:
    index = close_d.index[::STEP]  # 固定相位：自首个 bar 起每 7 天
    rows = []
    prev = pd.Series(dtype="float64")
    for i in range(len(index) - 1):
        t, nxt = index[i], index[i + 1]
        vol = vol_d.loc[t].dropna()
        c0, c1 = close_d.loc[t], close_d.loc[nxt]
        usable = [s for s in vol.index if np.isfinite(c0.get(s, np.nan)) and np.isfinite(c1.get(s, np.nan))]
        vol = vol[usable]
        if len(vol) < LEGS * 2:
            continue
        ordered = vol.sort_values()
        longs, shorts = ordered.index[:LEGS], ordered.index[-LEGS:]
        w = pd.concat([pd.Series(0.5 / LEGS, index=longs), pd.Series(-0.5 / LEGS, index=shorts)])
        rets = (c1[usable] / c0[usable] - 1.0).reindex(w.index)
        gross = float((w * rets.fillna(0.0)).sum())
        union = w.index.union(prev.index)
        turnover = float((w.reindex(union, fill_value=0.0) - prev.reindex(union, fill_value=0.0)).abs().sum())
        fee = turnover * COST_RATE
        funding = float(w.abs().sum()) * FUNDING_PER_DAY * STEP
        rows.append({"ts": t, "gross": gross, "turnover": turnover, "fee": fee,
                     "funding": funding, "net": gross - fee - funding})
        prev = w
    return pd.DataFrame(rows).set_index("ts")


def stats(net: pd.Series) -> dict:
    if net.empty:
        return {}
    ann = 365.0 / STEP
    equity = (1.0 + net).cumprod()
    vol = float(net.std() * np.sqrt(ann))
    return {
        "periods": int(len(net)),
        "years": round(len(net) / ann, 2),
        "cagr": round(float(equity.iloc[-1] ** (ann / len(net)) - 1.0), 4),
        "vol": round(vol, 4),
        "sharpe": round(float(net.mean() / net.std() * np.sqrt(ann)), 3) if net.std() > 0 else 0.0,
        "max_drawdown": round(float((equity / equity.cummax() - 1.0).min()), 4),
        "total_return": round(float(equity.iloc[-1] - 1.0), 4),
    }


def main() -> int:
    reg = json.loads(PRE_REG.read_text(encoding="utf-8"))
    close_d, vol_d = load_panels(reg["symbols"])
    if close_d.empty:
        print("没有可用数据")
        return 1
    frame = run(close_d, vol_d)

    out: dict = {
        "experiment": reg["experiment"],
        "registered_at": reg["registered_at"],
        "rebalance_days": STEP,
        "cost": {"per_side_bps": COST_MODEL.per_side_bps, "funding_bps_per_8h": COST_MODEL.funding_bps_per_8h},
        "data_range": [str(close_d.index[0]), str(close_d.index[-1])],
        "segments": {},
    }
    th = reg["decision_thresholds"]
    for name, (start, end) in reg["split"].items():
        seg = frame[(frame.index >= pd.Timestamp(start, tz="UTC")) & (frame.index <= pd.Timestamp(end, tz="UTC"))]
        s = stats(seg["net"])
        if s:
            s["avg_turnover"] = round(float(seg["turnover"].mean()), 3)
            s["fee_ann"] = round(float(seg["fee"].mean()) * 365.0 / STEP, 4)
            s["funding_ann"] = round(float(seg["funding"].mean()) * 365.0 / STEP, 4)
        out["segments"][name] = s

    conf = out["segments"].get("confirmation") or {}
    if conf:
        conds = {
            "cagr_positive": conf["cagr"] > th["cagr_min"],
            "sharpe_ge": conf["sharpe"] >= th["sharpe_min"],
            "mdd_within": conf["max_drawdown"] >= th["max_drawdown_min"],
        }
        out["conditions"] = conds
        out["verdict"] = "PASS" if all(conds.values()) else "FAIL"

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
