"""排名缓冲带：中线附近不产生新判断，避免来回翻仓。"""
from src.web.app import _priced_row, _signal_cfg, signal_targets


def _signal(n: int) -> dict:
    rows = [
        {"symbol": f"S{i:02d}", "rank": i, "factor": 10.0 - i, "atr_pct": 0.01, "tradable": True}
        for i in range(1, n + 1)
    ]
    return {"rows": rows}


def _sides(targets: list[dict]) -> tuple[list[str], list[str]]:
    return (
        [t["symbol"] for t in targets if t["side"] == "BUY"],
        [t["symbol"] for t in targets if t["side"] == "SELL"],
    )


def test_buffer_blocks_new_entry_but_keeps_holding():
    longs, shorts = _sides(signal_targets(_signal(10), {"S05": "BUY"}))
    assert longs == ["S01", "S02", "S03", "S04", "S05"]  # 缓冲区里的老仓维持
    assert shorts == ["S07", "S08", "S09", "S10"]
    assert "S06" not in longs + shorts  # 空仓 + 缓冲区 → 不进场


def test_buffer_keeps_short_holding():
    longs, shorts = _sides(signal_targets(_signal(10), {"S06": "SELL"}))
    assert "S06" in shorts
    assert "S05" not in longs + shorts


def test_buffer_side_flip_recomputes_levels():
    cfg = _signal_cfg()
    targets = signal_targets(_signal(10), {"S05": "BUY"})
    row = next(t for t in targets if t["symbol"] == "S05")
    # S05 排名 5/10 = 50%，基础方向是 BUY，沿用持有多头口径
    assert row["side"] == "BUY"
    assert row["sl_pct"] < 0 < row["tp_pct"]

    flipped = {**_signal(10)["rows"][4], **_priced_row(_signal(10)["rows"][4], "SELL", cfg)}
    assert flipped["side"] == "SELL"
    assert flipped["sl_pct"] > 0 > flipped["tp_pct"]


def test_per_side_cap_still_applies():
    targets = signal_targets(_signal(40), {})
    longs, shorts = _sides(targets)
    # 40 个标的：前 40%（R1–R16）做多、后 40%（R25–R40）做空，各截到 6 个
    assert longs == ["S01", "S02", "S03", "S04", "S05", "S06"]
    assert shorts == ["S25", "S26", "S27", "S28", "S29", "S30"]
