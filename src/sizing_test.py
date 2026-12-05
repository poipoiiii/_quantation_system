"""src/sizing_test.py — 逆波动率定权 vs 等权（预登记见 data/meta/pre_registration_sizing_invvol.json）。

只做组合构造对比，不引入新因子：两条腿的排序、方向、换手节奏完全相同，
唯一差异是每边内部按 1/sigma 还是等权分配，所以两者之差可以归因到权重。

纪律：
- agents.md §5.1 无未来函数：权重用的 sigma 与信号来自同一根已收盘 bar，收益取其后的
  下一个同日 bar；
- §5.7 时间切分：development / confirmation 由预登记文件给出，不随机切；
- §5.9 计入成本：按 turnover × (taker + slippage) 扣减。

运行：python -m src.sizing_test
输出：experiments/sizing_invvol_equal.json
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PRE_REG = ROOT / "data" / "meta" / "pre_registration_sizing_invvol.json"
PROCESSED = ROOT / "data" / "processed" / "1h"
OUT = ROOT / "experiments" / "sizing_invvol_equal.json"

from src.backtest import CostModel

COST_MODEL = CostModel()
COST_RATE = COST_MODEL.per_side_bps / 10_000.0
# 资金费率统一口径：每天 3 次结算，两侧都按恒付计（保守）
FUNDING_PER_DAY = COST_MODEL.funding_bps_per_8h * 3 / 10_000.0
ANN = 365.0
LEGS = 4


def load_panels(symbols: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """取每日 00:00 UTC 那根 bar 的收盘价与 20 期波动率。"""
    closes: dict[str, pd.Series] = {}
    folds: dict[str, pd.Series] = {}
    for symbol in symbols:
        path = PROCESSED / f"{symbol}.parquet"
        if not path.exists():
            continue
        df = pd.read_parquet(path, columns=["close", "feat_vol_20"])
        df.index = df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")
        daily = df[df.index.hour == 0]
        closes[symbol] = daily["close"]
        folds[symbol] = daily["feat_vol_20"]
    return pd.DataFrame(closes).sort_index(), pd.DataFrame(folds).sort_index()


def weights_for(vol: pd.Series, close: pd.Series, mode: str) -> tuple[pd.Series, pd.Series]:
    """返回 (多头权重, 空头权重)，每边名义 0.5。"""
    ordered = vol.sort_values()  # 波动率升序 = lowvol 降序
    longs = ordered.index[:LEGS]
    shorts = ordered.index[-LEGS:][::-1]
    empty = pd.Series(dtype="float64")
    if mode == "equal":
        wl = pd.Series(0.5 / LEGS, index=longs)
        ws = pd.Series(-0.5 / LEGS, index=shorts)
        return wl, ws
    if mode == "invvol":
        il = 1.0 / vol[longs]
        ish = 1.0 / vol[shorts]
        wl = 0.5 * il / il.sum()
        ws = -0.5 * ish / ish.sum()
        return wl, ws
    return empty, empty


def run_variant(close_d: pd.DataFrame, vol_d: pd.DataFrame, mode: str) -> pd.DataFrame:
    rows = []
    prev = pd.Series(dtype="float64")
    index = close_d.index
    for i in range(len(index) - 1):
        t, nxt = index[i], index[i + 1]
        vol = vol_d.loc[t].dropna()
        c0 = close_d.loc[t]
        c1 = close_d.loc[nxt]
        usable = [s for s in vol.index if np.isfinite(c0.get(s, np.nan)) and np.isfinite(c1.get(s, np.nan))]
        vol = vol[usable]
        if len(vol) < LEGS * 2:
            continue
        wl, ws = weights_for(vol, c0, mode)
        w = pd.concat([wl, ws])
        rets = (c1[usable] / c0[usable] - 1.0).reindex(w.index)
        gross = float((w * rets.fillna(0.0)).sum())
        union = w.index.union(prev.index)
        turnover = float((w.reindex(union, fill_value=0.0) - prev.reindex(union, fill_value=0.0)).abs().sum())
        cost = turnover * COST_RATE
        funding = float(w.abs().sum()) * FUNDING_PER_DAY
        rows.append({
            "ts": t, "next": nxt, "gross": gross, "turnover": turnover,
            "cost": cost, "funding": funding,
            "net": gross - cost, "net_all": gross - cost - funding,
        })
        prev = w
    return pd.DataFrame(rows).set_index("ts")


def stats(net: pd.Series, gross: pd.Series, turnover: pd.Series) -> dict:
    if net.empty:
        return {}
    equity = (1.0 + net).cumprod()
    vol = float(net.std() * np.sqrt(ANN))
    sharpe = float(net.mean() / net.std() * np.sqrt(ANN)) if net.std() > 0 else 0.0
    years = len(net) / ANN
    cagr = float(equity.iloc[-1] ** (1.0 / years) - 1.0) if years > 0 else 0.0
    peak = equity.cummax()
    mdd = float((equity / peak - 1.0).min())
    return {
        "days": int(len(net)),
        "cagr": round(cagr, 4),
        "vol": round(vol, 4),
        "sharpe": round(sharpe, 3),
        "max_drawdown": round(mdd, 4),
        "total_return": round(float(equity.iloc[-1] - 1.0), 4),
        "gross_ann": round(float(gross.mean() * ANN), 4),
        "cost_ann": round(float((gross - net).mean() * ANN), 4),
        "avg_turnover": round(float(turnover.mean()), 3),
    }


def main() -> int:
    reg = json.loads(PRE_REG.read_text(encoding="utf-8"))
    symbols = reg["symbols"]
    close_d, vol_d = load_panels(symbols)
    if close_d.empty or vol_d.empty:
        print("没有可用数据")
        return 1

    out: dict = {
        "experiment": reg["experiment"],
        "registered_at": reg["registered_at"],
        "data_range": [str(close_d.index[0]), str(close_d.index[-1])],
        "symbols": list(close_d.columns),
        "legs": LEGS,
        "cost_per_side_bps": COST_MODEL.per_side_bps,
        "segments": {},
    }

    for name, (start, end) in reg["split"].items():
        seg: dict = {}
        for mode in ("equal", "invvol"):
            frame = run_variant(close_d, vol_d, mode)
            frame = frame[(frame.index >= pd.Timestamp(start, tz="UTC")) & (frame.index <= pd.Timestamp(end, tz="UTC"))]
            seg[mode] = stats(frame["net"], frame["gross"], frame["turnover"])
            seg[mode + "_fund"] = stats(frame["net_all"], frame["gross"], frame["turnover"])
        out["segments"][name] = seg

    def judge(seg: dict, suffix: str) -> tuple[str, dict]:
        a, b = seg.get("equal" + suffix, {}), seg.get("invvol" + suffix, {})
        if not a or not b:
            return "NO_DATA", {}
        delta = {
            "sharpe": round(b["sharpe"] - a["sharpe"], 3),
            "max_drawdown": round(b["max_drawdown"] - a["max_drawdown"], 4),
            "cagr": round(b["cagr"] - a["cagr"], 4),
        }
        conds = {
            "sharpe_gain_ge_0.15": delta["sharpe"] >= 0.15,
            "mdd_worse_le_2pp": delta["max_drawdown"] >= -0.02,
            "cagr_not_lower": b["cagr"] >= a["cagr"],
        }
        return ("PASS" if all(conds.values()) else "FAIL"), {"delta": delta, "conditions": conds}

    for name, seg in out["segments"].items():
        for suffix, key in (("", "verdict"), ("_fund", "verdict_with_funding")):
            verdict, detail = judge(seg, suffix)
            if detail:
                seg[f"delta{suffix}"] = detail["delta"]
                seg[f"conditions{suffix}"] = detail["conditions"]
                seg[key] = verdict

    conf = out["segments"].get("confirmation", {})
    out["verdict"] = conf.get("verdict", "NO_DATA")
    out["verdict_with_funding"] = conf.get("verdict_with_funding", "NO_DATA")
    out["cost_note"] = (
        "verdict 用预登记口径（手续费+滑点 7bp/边）；verdict_with_funding 另外按 "
        f"CostModel.funding_bps_per_8h={COST_MODEL.funding_bps_per_8h}bp 计每日 3 次结算，"
        "两侧均计（保守）。"
    )

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
