"""test_web_optimize.py — 递归寻优的搜索域、门槛与数据准入（不触网，不跑真实训练轮）。

执行由 poi大王 本人负责（agents.md §6.0）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.web.optimize import (
    Candidate,
    OptimizationManager,
    Thresholds,
    build_space,
    load_dataset,
)

CONFIG = {"universe": {"symbols": ["BTCUSDT"], "freqs": ["1h"]}}


def test_round_one_searches_coarse_grid() -> None:
    space = build_space({"horizon": 24, "ic_window": 720, "alpha": 1.0}, 1)
    assert len(space) == 27
    assert {c.horizon for c in space} == {12, 24, 36}
    assert {c.ic_window for c in space} == {360, 720, 1440}
    assert {c.alpha for c in space} == {0.1, 1.0, 10.0}


def test_later_rounds_narrow_around_center() -> None:
    center = {"horizon": 24, "ic_window": 720, "alpha": 1.0}
    space = build_space(center, 2)
    assert {c.horizon for c in space} == {18, 24, 30}
    windows = {c.ic_window for c in space}
    assert min(windows) >= 360 and max(windows) <= 960
    alphas = {c.alpha for c in space}
    assert alphas == {0.5, 1.0, 2.0}


def test_thresholds_require_all_three_gates() -> None:
    thresholds = Thresholds()
    assert thresholds.evaluate({"ic": 0.04, "ir": 0.6, "ic_positive_ratio": 0.6})[0] is True

    passed, fails = thresholds.evaluate({"ic": 0.01, "ir": 0.2, "ic_positive_ratio": 0.4})
    assert passed is False
    assert len(fails) == 3


def test_load_dataset_rejects_missing_features(tmp_path) -> None:
    df = pd.DataFrame({"close": [1.0, 2.0]}, index=pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"))
    path = tmp_path / "BTCUSDT.parquet"
    df.to_parquet(path)
    with pytest.raises(KeyError, match="feat_"):
        load_dataset(path)


def test_blocker_clears_when_dataset_exists(tmp_path) -> None:
    manager = OptimizationManager(tmp_path)
    status = manager.status(CONFIG)
    assert status["blocker"]["code"] == "NO_DATA"

    target = tmp_path / "data" / "processed" / "1h" / "BTCUSDT.parquet"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"")
    assert manager.status(CONFIG)["blocker"] is None


def test_start_without_data_raises(tmp_path) -> None:
    manager = OptimizationManager(tmp_path)
    with pytest.raises(FileNotFoundError):
        manager.start("BTCUSDT", "1h", 3, CONFIG)


def test_candidate_evaluation_is_time_split_and_returns_metrics(tmp_path) -> None:
    rng = np.random.default_rng(7)
    n = 1_200
    index = pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, size=n)))
    df = pd.DataFrame(
        {
            "close": close,
            "feat_log_ret_1": pd.Series(close).pct_change().fillna(0.0).to_numpy(),
            "feat_zscore_20": rng.normal(size=n),
        },
        index=index,
    )
    manager = OptimizationManager(tmp_path)
    out = manager._evaluate_candidate(
        df,
        ["feat_log_ret_1", "feat_zscore_20"],
        Candidate(horizon=4, ic_window=30, alpha=1.0),
        Thresholds(),
    )
    assert out["params"]["horizon"] == 4
    assert out["metrics"] is not None
    assert {"ic", "ir", "ic_positive_ratio"} <= set(out["metrics"])
    assert out["metrics"]["n_ic"] >= 10
