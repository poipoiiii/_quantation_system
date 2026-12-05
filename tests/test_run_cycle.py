"""test_run_cycle.py — 编排器的边界与判定测试。

覆盖需求文档 §4 的 7 条：缺预登记、字段缺失、判定三态、符号背离仍归档、
强制披露齐全、归档拒绝覆盖、loop 不自动推进。
所有用例都用临时 root，不碰真实 data/ 与 experiments/。
"""

from __future__ import annotations

import builtins
import hashlib
import json
from pathlib import Path

import pytest

from src import run_cycle
from src.run_cycle import FIXED_DISCLOSURE, Paths, main, mandatory_disclosure

FACTOR = "feat_test"


def make_prereg(root: Path, **overrides: object) -> dict:
    payload = {
        "factor": FACTOR,
        "direction": "positive",
        "direction_rationale": "测试用：先验给定方向",
        "window": "1h",
        "ic_freq": "1D",
        "min_symbols": 5,
        "start": "2022-01-01",
        "end": "2026-11-30",
        "universe_rule": "config/config.yaml",
        "registered_at": "2026-12-04",
        "registered_by": "human",
    }
    payload.update(overrides)
    meta = root / "data" / "meta"
    meta.mkdir(parents=True, exist_ok=True)
    factor = str(payload["factor"])
    (meta / f"pre_registration_{factor}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return payload


def segment_of(start: str, end: str) -> str:
    if start.startswith("2025"):
        return "holdout"
    return "dev" if end.endswith("2024-12-31") else "full"


def install_runner(monkeypatch: pytest.MonkeyPatch, triples: dict[str, tuple[float, float, float]]):
    """把 research 子进程替换成按区段返回固定指标；返回调用记录。"""
    calls: list[str] = []

    def fake(paths, prereg, start, end, out_path):
        calls.append(segment_of(start, end))
        ic, ir, pos = triples[segment_of(start, end)]
        return [{
            "feature": prereg["factor"],
            "ic_mean": ic,
            "ic_ir": ir,
            "ic_positive_ratio": pos,
            "n_symbols": 20,
        }]

    monkeypatch.setattr(run_cycle, "research_segment", fake)
    return calls


class TestPreregistration:
    def test_missing_prereg_exits_2_without_computing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called: list[int] = []

        def boom(*args, **kwargs):
            called.append(1)
            raise AssertionError("缺预登记时不得执行任何计算")

        monkeypatch.setattr(run_cycle, "research_segment", boom)
        assert main(["--factor", FACTOR, "--root", str(tmp_path)]) == 2
        assert called == []
        assert not (tmp_path / "experiments").exists()

    def test_missing_field_exits_2(self, tmp_path: Path) -> None:
        payload = make_prereg(tmp_path)
        payload.pop("direction")
        (tmp_path / "data/meta" / f"pre_registration_{FACTOR}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        assert main(["--factor", FACTOR, "--root", str(tmp_path)]) == 2

    def test_registered_by_must_be_human(self, tmp_path: Path) -> None:
        make_prereg(tmp_path, registered_by="ai")
        assert main(["--factor", FACTOR, "--root", str(tmp_path)]) == 2


class TestJudgement:
    @pytest.mark.parametrize(
        "triple,expected",
        [
            ((0.080, 0.600, 0.700), "PASS"),
            ((0.080, 0.470, 0.700), "MONITOR"),
            ((0.010, 0.100, 0.500), "REJECT"),
        ],
    )
    def test_three_states(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        triple: tuple[float, float, float], expected: str,
    ) -> None:
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": triple, "dev": triple, "holdout": triple})
        assert main(["--factor", FACTOR, "--root", str(tmp_path)]) == 0
        summary = json.loads(
            (tmp_path / "data/meta" / f"summary_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert summary["status"] == expected
        if expected == "MONITOR":
            assert any("NEAR_THRESHOLD" in w for w in summary["warnings"])

    def test_negative_direction_uses_inverted_pos_ratio(self) -> None:
        """预登记为负向时，正占比 0.30 等价于正向的 0.70，应当可以 PASS。"""
        status, _ = run_cycle.judge({"ic": -0.08, "ir": -0.6, "pos_ratio": 0.30}, "negative")
        assert status == "PASS"

    def test_sign_conflict_warns_redline_13_and_still_archives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_prereg(tmp_path, direction="positive")
        # IC 全为负，与预登记 positive 相反
        install_runner(monkeypatch, {"full": (-0.08, -0.6, 0.30),
                                     "dev": (-0.08, -0.6, 0.30),
                                     "holdout": (-0.08, -0.6, 0.30)})
        code = main(["--factor", FACTOR, "--root", str(tmp_path),
                     "--stage", "archive", "--status", "REJECT"])
        assert code == 0
        summary = json.loads(
            (tmp_path / "data/meta" / f"summary_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert any("REDLINE_13" in w for w in summary["warnings"])
        archived = json.loads(
            (tmp_path / "data/meta" / f"archived_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert archived["status"] == "rejected_no_cross_sectional_information"


class TestSummary:
    def test_mandatory_disclosure_complete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.05, 0.6, 0.6), "dev": (0.05, 0.6, 0.6),
                                     "holdout": (0.05, 0.6, 0.6)})
        main(["--factor", FACTOR, "--root", str(tmp_path)])
        summary = json.loads(
            (tmp_path / "data/meta" / f"summary_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert set(summary["mandatory_disclosure"]) == set(FIXED_DISCLOSURE) | {"effective_breadth"}
        assert all(summary["mandatory_disclosure"].values())
        assert (tmp_path / "data/meta" / f"summary_{FACTOR}.md").exists()
        log = (tmp_path / "data/meta" / "run_cycle.log").read_text(encoding="utf-8").strip().splitlines()
        assert json.loads(log[-1])["factor"] == FACTOR

    def test_effective_breadth_follows_actual_symbol_count(self) -> None:
        """小池轮次不得沿用 92 标的的宽度数字，否则等于低估门槛。"""
        small = mandatory_disclosure(20)["effective_breadth"]
        full = mandatory_disclosure(92)["effective_breadth"]
        assert "92" in small and "20" in small          # 小池明确写出本轮标的数
        assert "20" not in full                          # 全池不再出现 20 这种噪声
        assert small != full
        assert set(mandatory_disclosure(None)) == set(FIXED_DISCLOSURE) | {"effective_breadth"}

    def test_qualifier_banner_precedes_metrics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """限定语必须出现在 Markdown 最上方，且归档同时带 status_qualifier。"""
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.05, 0.6, 0.7), "dev": (0.05, 0.6, 0.7),
                                     "holdout": (0.05, 0.6, 0.7)})
        meta = tmp_path / "data" / "meta"
        (meta / "status_qualifiers.json").write_text(json.dumps({
            "qualifiers": {FACTOR: {
                "status_qualifier": "passed_but_semi_blind_and_overlapping",
                "warning": "不可直接配置权重",
                "reason": "半盲 + 数据段重叠",
                "related_hypotheses": [{"factor": "feat_other", "relation": "同族 1h 口径"}],
            }},
        }, ensure_ascii=False), encoding="utf-8")

        main(["--factor", FACTOR, "--root", str(tmp_path), "--stage", "archive"])
        md = (meta / f"summary_{FACTOR}.md").read_text(encoding="utf-8")
        banner_at = md.index("不可直接配置权重")
        assert banner_at < md.index("判定：") < md.index("| 区段 |")
        assert "feat_other" in md

        archived = json.loads((meta / f"archived_{FACTOR}.json").read_text(encoding="utf-8"))
        assert archived["status_qualifier"] == "passed_but_semi_blind_and_overlapping"
        assert archived["related_hypotheses"][0]["factor"] == "feat_other"
        assert archived["status"] == "passed_pending_simulation"
        roles = [link["role"] for link in archived["evidence_chain"]]
        assert "status_qualifiers" in roles

    def test_no_qualifier_keeps_markdown_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.05, 0.6, 0.7), "dev": (0.05, 0.6, 0.7),
                                     "holdout": (0.05, 0.6, 0.7)})
        main(["--factor", FACTOR, "--root", str(tmp_path)])
        md = (tmp_path / "data/meta" / f"summary_{FACTOR}.md").read_text(encoding="utf-8")
        assert "不可直接配置权重" not in md
        summary = json.loads(
            (tmp_path / "data/meta" / f"summary_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert summary["status_qualifier"] is None and summary["related_hypotheses"] == []

    def test_delta_vs_previous_on_second_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.05, 0.6, 0.6), "dev": (0.05, 0.6, 0.6),
                                     "holdout": (0.05, 0.6, 0.6)})
        main(["--factor", FACTOR, "--root", str(tmp_path)])
        first = json.loads(
            (tmp_path / "data/meta" / f"summary_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert first["delta_vs_previous"] is None

        install_runner(monkeypatch, {"full": (0.05, 0.6, 0.6), "dev": (0.05, 0.6, 0.6),
                                     "holdout": (-0.03, 0.2, 0.4)})
        main(["--factor", FACTOR, "--root", str(tmp_path)])
        second = json.loads(
            (tmp_path / "data/meta" / f"summary_{FACTOR}.json").read_text(encoding="utf-8")
        )
        delta = second["delta_vs_previous"]
        assert delta["segment"] == "holdout"
        assert delta["ic_delta"] == pytest.approx(-0.08, abs=1e-6)
        assert delta["sign_flipped"] is True


class TestArchive:
    def test_refuses_overwrite_without_force(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.01, 0.1, 0.5), "dev": (0.01, 0.1, 0.5),
                                     "holdout": (0.01, 0.1, 0.5)})
        args = ["--factor", FACTOR, "--root", str(tmp_path), "--stage", "archive"]
        assert main(args) == 0
        assert main(args) == 4  # 第二次拒绝覆盖
        assert main(args + ["--force"]) == 0

    def test_archive_schema(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.02, 0.2, 0.55), "dev": (0.02, 0.2, 0.55),
                                     "holdout": (0.02, 0.2, 0.55)})
        main(["--factor", FACTOR, "--root", str(tmp_path), "--stage", "archive"])
        archived = json.loads(
            (tmp_path / "data/meta" / f"archived_{FACTOR}.json").read_text(encoding="utf-8")
        )
        assert archived["frozen"] == "禁止再改符号/窗口/聚合频率/标的池重试"
        assert archived["prereg"]["factor"] == FACTOR
        assert set(archived["final_metrics"]) == {"full", "dev", "holdout"}
        assert archived["status"] == "rejected_no_cross_sectional_information"

    def test_force_overwrite_is_written_to_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FR-5：--force 覆盖归档必须在 run_cycle.log 里留痕。"""
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.01, 0.1, 0.5), "dev": (0.01, 0.1, 0.5),
                                     "holdout": (0.01, 0.1, 0.5)})
        args = ["--factor", FACTOR, "--root", str(tmp_path), "--stage", "archive"]
        assert main(args) == 0
        assert main(args + ["--force"]) == 0
        lines = (tmp_path / "data/meta" / "run_cycle.log").read_text(encoding="utf-8").strip().splitlines()
        assert any("FORCED_OVERWRITE" in w for w in json.loads(lines[-1])["warnings"])

    def test_evidence_chain_is_hashed_and_ordered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """证据链必须按「预登记→三段产物→摘要→判定」排序并带哈希。"""
        make_prereg(tmp_path)
        install_runner(monkeypatch, {"full": (0.01, 0.1, 0.5), "dev": (0.01, 0.1, 0.5),
                                     "holdout": (0.01, 0.1, 0.5)})
        main(["--factor", FACTOR, "--root", str(tmp_path), "--stage", "archive"])
        archived = json.loads(
            (tmp_path / "data/meta" / f"archived_{FACTOR}.json").read_text(encoding="utf-8")
        )
        chain = archived["evidence_chain"]
        assert [link["role"] for link in chain] == [
            "pre_registration", "research_full", "research_dev",
            "research_holdout", "summary", "judgement",
        ]
        prereg_file = tmp_path / chain[0]["path"]
        assert chain[0]["sha256"] == hashlib.sha256(prereg_file.read_bytes()).hexdigest()
        assert chain[-1]["path"] is None and chain[-1]["sha256"] is None
        assert "门槛" in chain[-1]["note"]


class TestCandidatesAndLoop:
    def test_list_candidates_prints_without_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        called: list[int] = []
        monkeypatch.setattr(run_cycle, "research_segment", lambda *a, **k: called.append(1))
        meta = tmp_path / "data" / "meta"
        meta.mkdir(parents=True)
        (meta / "candidates.json").write_text(json.dumps({
            "updated_at": "2026-12-04",
            "candidates": [{"id": "x", "description": "示例", "estimated_cost": "1 分钟",
                            "requires_prereg": True}],
        }, ensure_ascii=False), encoding="utf-8")
        assert main(["--list-candidates", "--root", str(tmp_path)]) == 0
        assert called == []
        assert "示例" in capsys.readouterr().out

    def test_loop_does_not_advance_without_input(self, tmp_path: Path) -> None:
        """无人工输入（EOF）时必须停下，不得自动挑下一个因子继续跑。"""
        paths = Paths(root=tmp_path)
        answers = iter([])

        def reader(_: str) -> str:
            raise EOFError

        assert run_cycle.loop(paths, stage="run", force=False, reader=reader) == 0
        assert not (tmp_path / "data" / "meta" / "run_cycle.log").exists()
        assert list(answers) == []

    def test_loop_waits_on_blank_then_exits(self, tmp_path: Path) -> None:
        paths = Paths(root=tmp_path)
        seq = iter(["", "  ", "exit"])

        def reader(_: str) -> str:
            return next(seq)

        assert run_cycle.loop(paths, stage="run", force=False, reader=reader) == 0
