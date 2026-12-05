"""test_macro_features.py — FRED 事件层的点时间与诚实性（agents.md §5.1 / §5.10）。

核心断言：
1. 可用时点取版本生效日的 23:59:59.999 UTC（日期级只能保守推迟，不能提前）。
2. 缺失观测（"."）不入事件；forecast 恒为 NaN，不拿上一期数值冒充预期。
3. 与飞书事件 concat 后仍按收线时刻归属，意外值列对本源恒为 NaN。
4. raw 层按 (期次, 版本起始) 幂等 upsert；重复 sync 不产生重复行。
5. 缺 key、缺 raw 层都显式报错，不静默跳过。
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from src import macro, news
from tests.conftest import BASE_MS, make_raw_klines

H = 3_600_000


def make_bars(n: int = 100) -> pd.DataFrame:
    raw = make_raw_klines(n=n, freq="1h")
    out = raw.set_index(pd.to_datetime(raw["open_time"], unit="ms", utc=True))
    return out.drop(columns="open_time")


def observation_payload(rows: list[tuple[str, str, str]]) -> dict[str, object]:
    return {
        "observations": [
            {"date": date, "realtime_start": rt, "realtime_end": rt, "value": value}
            for date, rt, value in rows
        ]
    }


class TestAvailabilityPointInTime:
    def test_vintage_day_is_end_of_day_utc(self) -> None:
        """FRED 只有日期级 realtime：取该日 23:59:59.999 UTC，只会推迟不会提前。"""
        expected = int(pd.Timestamp("2024-06-07T23:59:59.999Z").timestamp() * 1000)
        assert macro.availability_ms("2024-06-07") == expected
        # 同一天任何输入都归一到日末
        assert macro.availability_ms("2024-06-07T08:30:00Z") == expected

    def test_availability_is_later_than_vintage_day_start(self) -> None:
        day_start = int(pd.Timestamp("2024-06-07T00:00:00Z").timestamp() * 1000)
        assert macro.availability_ms("2024-06-07") > day_start


class TestParseObservations:
    def test_missing_value_becomes_none(self) -> None:
        rows = macro.parse_observations(
            observation_payload([("2024-05-01", "2024-06-07", "272000"), ("2024-06-01", "2024-07-05", ".")])
        )
        assert rows[0].value == pytest.approx(272000.0)
        assert rows[1].value is None

    def test_row_without_realtime_is_dropped(self) -> None:
        payload = {"observations": [{"date": "2024-05-01", "realtime_start": "", "value": "1"}]}
        assert macro.parse_observations(payload) == []

    def test_revisions_on_same_day_collapse_to_one_event(self) -> None:
        """年度基准修订会一次改写上百期：同一版本日只算一次发布，不放大计数。"""
        rows = macro.parse_observations(
            observation_payload([
                ("2024-04-01", "2025-02-07", "271000"),
                ("2024-05-01", "2025-02-07", "272000"),
                ("2024-05-01", "2025-03-07", "274000"),
            ])
        )
        events = macro.events_from_vintages(macro.SERIES_BY_ID["PAYEMS"], rows)
        assert [e.event_id for e in events] == [
            "fred:PAYEMS:2025-02-07",
            "fred:PAYEMS:2025-03-07",
        ]
        # 同日取最新期次的值，并记账修订了多少期
        assert events[0].actual == pytest.approx(272000.0)
        assert "同日修订 1 个历史期次" in events[0].text
        # 修订晚于首发可用，不回填首发时刻
        assert events[0].available_at_ms < events[1].available_at_ms


class TestEventHonesty:
    def test_schema_matches_news_events(self) -> None:
        """两个来源必须同 schema，否则 concat 会静默产生 NaN 列。"""
        vintages = macro.parse_observations(
            observation_payload([("2024-05-01", "2024-06-07", "272000")])
        )
        frame = news.events_frame(
            macro.events_from_vintages(macro.SERIES_BY_ID["PAYEMS"], vintages)
        )
        assert list(frame.columns) == list(news.events_frame([]).columns)
        row = frame.iloc[0]
        assert row["kind"] == "macro_release"
        assert row["metric"] == "非农"
        assert row["unit"] == "千人"

    def test_forecast_is_nan_not_previous_value(self) -> None:
        vintages = macro.parse_observations(
            observation_payload([("2024-05-01", "2024-06-07", "272000")])
        )
        event = macro.events_from_vintages(macro.SERIES_BY_ID["PAYEMS"], vintages)[0]
        assert np.isnan(event.forecast)
        assert np.isnan(event.previous)
        assert event.actual == pytest.approx(272000.0)

    def test_missing_value_yields_no_event(self) -> None:
        vintages = macro.parse_observations(
            observation_payload([("2024-05-01", "2024-06-07", ".")])
        )
        assert macro.events_from_vintages(macro.SERIES_BY_ID["PAYEMS"], vintages) == []


class TestRawLayerIdempotency:
    def test_sync_upserts_by_vintage_key(self, tmp_path) -> None:
        calls = {"n": 0}

        def fake_fetch(series_id: str, api_key: str, observation_start: str) -> list[macro.Vintage]:
            calls["n"] += 1
            return macro.parse_observations(
                observation_payload([("2024-05-01", "2024-06-07", "272000")])
            )

        first = macro.sync(["PAYEMS"], tmp_path, "dummy", fetch=fake_fetch)
        second = macro.sync(["PAYEMS"], tmp_path, "dummy", fetch=fake_fetch)
        assert first["series"]["PAYEMS"]["rows_after"] == 1
        assert second["series"]["PAYEMS"]["rows_before"] == 1
        assert second["series"]["PAYEMS"]["rows_after"] == 1
        lines = macro.raw_path(tmp_path, "PAYEMS").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        assert calls["n"] == 2

    def test_unregistered_series_rejected(self, tmp_path) -> None:
        with pytest.raises(macro.FredError):
            macro.sync(["NOT_A_SERIES"], tmp_path, "dummy",
                       fetch=lambda *args: [])

    def test_missing_raw_layer_raises(self, tmp_path) -> None:
        with pytest.raises(macro.FredError, match="sync"):
            macro.build_events(["PAYEMS"], tmp_path / "raw", tmp_path / "processed", tmp_path / "meta")


class TestApiKey:
    def test_missing_key_raises_with_hint(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        monkeypatch.setattr(macro, "ROOT", tmp_path)  # 隔离仓库根的 .env
        with pytest.raises(macro.FredError, match="FRED_API_KEY"):
            macro.load_api_key()

    def test_key_read_from_env(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("FRED_API_KEY", "abc123")
        monkeypatch.setattr(macro, "ROOT", tmp_path)
        assert macro.load_api_key() == "abc123"


class TestYoyTransform:
    """指数类转同比：口径与 PIT 基数（基数不能被事后修订回填）。"""

    def _cpi_vintages(self) -> list[macro.Vintage]:
        return macro.parse_observations(observation_payload([
            ("2023-01-01", "2023-02-14", "290.0"),   # 基数首发
            ("2024-01-01", "2024-02-13", "310.0"),   # 当期首发
            ("2023-01-01", "2025-02-07", "300.0"),   # 年度基准修订，抬高基数
            ("2024-01-01", "2025-02-07", "312.0"),   # 当期同步修订
        ]))

    def test_first_release_uses_base_known_at_that_time(self) -> None:
        events = macro.events_from_vintages(macro.SERIES_BY_ID["CPIAUCSL"], self._cpi_vintages())
        assert events[0].event_id == "fred:CPIAUCSL:2024-02-13"
        # 310 / 290 - 1，而不是 310 / 300 - 1
        assert events[0].actual == pytest.approx((310.0 / 290.0 - 1) * 100, rel=1e-9)

    def test_revision_uses_base_known_at_revision_day(self) -> None:
        events = macro.events_from_vintages(macro.SERIES_BY_ID["CPIAUCSL"], self._cpi_vintages())
        assert events[1].event_id == "fred:CPIAUCSL:2025-02-07"
        # 312 / 300 - 1：基数用修订后已公布的 300
        assert events[1].actual == pytest.approx((312.0 / 300.0 - 1) * 100, rel=1e-9)

    def test_unit_becomes_percent_and_text_says_yoy(self) -> None:
        events = macro.events_from_vintages(macro.SERIES_BY_ID["CPIAUCSL"], self._cpi_vintages())
        assert events[0].unit == "%"
        assert "同比" in events[0].text

    def test_level_series_untouched(self) -> None:
        vintages = macro.parse_observations(observation_payload([
            ("2024-05-01", "2024-06-07", "272000"),
        ]))
        event = macro.events_from_vintages(macro.SERIES_BY_ID["PAYEMS"], vintages)[0]
        assert event.unit == "千人"
        assert "公布值" in event.text
        assert event.actual == pytest.approx(272000.0)

    def test_missing_base_yields_no_event(self) -> None:
        """观测起点前 12 个月没有基数：不入事件，也不补 0。"""
        vintages = macro.parse_observations(observation_payload([
            ("2024-01-01", "2024-02-13", "310.0"),
        ]))
        assert macro.events_from_vintages(macro.SERIES_BY_ID["CPIAUCSL"], vintages) == []


class TestFeatureAlignment:
    def _macro_event(self, vintage_date: str) -> news.NewsEvent:
        vintages = macro.parse_observations(
            observation_payload([("2024-05-01", vintage_date, "272000")])
        )
        return macro.events_from_vintages(macro.SERIES_BY_ID["PAYEMS"], vintages)[0]

    def test_event_belongs_to_bar_containing_its_end_of_day(self) -> None:
        bars = make_bars(100)
        event = self._macro_event(
            pd.Timestamp(BASE_MS + 40 * H, unit="ms", tz="UTC").strftime("%Y-%m-%d")
        )
        owner = int((event.available_at_ms - BASE_MS) // H)
        assert 40 <= owner < 100
        df = news.add_news_features(bars, news.events_frame([event]))
        assert df["feat_news_macro_cnt_24h"].iloc[owner] == 1
        assert df["feat_news_macro_cnt_24h"].iloc[owner - 1] == 0

    def test_surprise_stays_nan_for_fred(self) -> None:
        bars = make_bars(60)
        event = self._macro_event(
            pd.Timestamp(BASE_MS + 30 * H, unit="ms", tz="UTC").strftime("%Y-%m-%d")
        )
        df = news.add_news_features(bars, news.events_frame([event]))
        assert df["feat_news_surprise_last"].isna().all()
        # 距上条新闻仍然有效，说明事件确实进了层
        assert df["feat_news_minutes_since_last"].notna().any()

    def test_merged_sources_keep_point_in_time(self) -> None:
        """飞书事件与 FRED 事件 concat 后：早于收线时刻的才算，未来事件不影响历史行。"""
        bars = make_bars(80)
        feishu = news.NewsEvent(
            event_id="om_test:0", message_id="om_test",
            available_at_ms=BASE_MS + 5 * H + 1, kind="headline", metric="",
            forecast=float("nan"), actual=float("nan"), previous=float("nan"),
            unit="", text="[新闻] 某标题",
        )
        future = self._macro_event(
            pd.Timestamp(BASE_MS + 70 * H, unit="ms", tz="UTC").strftime("%Y-%m-%d")
        )
        merged = pd.concat(
            [news.events_frame([feishu]), news.events_frame([future])], ignore_index=True
        )
        full = news.add_news_features(bars, merged)
        truncated = news.add_news_features(
            bars, merged[merged["available_at_ms"] <= BASE_MS + 60 * H]
        )
        cols = [c for c in full.columns if c.startswith("feat_news_")]
        pd.testing.assert_frame_equal(full[cols].iloc[:56], truncated[cols].iloc[:56])


class TestLoadEvents:
    def test_merges_both_sources(self, tmp_path) -> None:
        processed = tmp_path / "processed"
        (processed / "news").mkdir(parents=True)
        news.events_frame([
            news.NewsEvent(
                event_id="om_a:0", message_id="om_a", available_at_ms=BASE_MS + H,
                kind="headline", metric="", forecast=float("nan"), actual=float("nan"),
                previous=float("nan"), unit="", text="b",
            )
        ]).to_parquet(processed / "news" / "events.parquet", index=False)
        macro_event = news.NewsEvent(
            event_id="fred:PAYEMS:2024-05-01:2024-06-07", message_id="fred:PAYEMS",
            available_at_ms=BASE_MS + 2 * H, kind="macro_release", metric="非农",
            forecast=float("nan"), actual=272000.0, previous=float("nan"),
            unit="千人", text="a",
        )
        news.events_frame([macro_event]).to_parquet(
            processed / "news" / "macro_events.parquet", index=False
        )

        merged = news.load_events(processed)
        assert len(merged) == 2
        assert list(merged["available_at_ms"]) == sorted(merged["available_at_ms"])
        assert macro_event.event_id in set(merged["event_id"])

    def test_one_source_absent_is_tolerated(self, tmp_path) -> None:
        processed = tmp_path / "processed"
        (processed / "news").mkdir(parents=True)
        news.events_frame([
            news.NewsEvent(
                event_id="fred:UNRATE:2024-05-01:2024-06-07", message_id="fred:UNRATE",
                available_at_ms=BASE_MS, kind="macro_release", metric="失业率",
                forecast=float("nan"), actual=4.0, previous=float("nan"),
                unit="%", text="only macro",
            )
        ]).to_parquet(processed / "news" / "macro_events.parquet", index=False)
        assert len(news.load_events(processed)) == 1

    def test_both_absent_raises(self, tmp_path) -> None:
        with pytest.raises(FileNotFoundError):
            news.load_events(tmp_path)

    def test_report_written_by_build_events(self, tmp_path) -> None:
        raw_dir, processed, meta = tmp_path / "raw", tmp_path / "processed", tmp_path / "meta"
        path = macro.raw_path(raw_dir, "PAYEMS")
        macro.dump_raw(path, {
            "2024-05-01|2024-06-07": macro.Vintage("2024-05-01", "2024-06-07", 272000.0),
        })
        frame = macro.build_events(["PAYEMS"], raw_dir, processed, meta)
        assert len(frame) == 1
        assert (processed / "news" / "macro_events.parquet").exists()
        report = json.loads((meta / "macro_events.json").read_text(encoding="utf-8"))
        assert report["n_with_forecast"] == 0
        assert report["n_events"] == 1
        assert report["n_raw_vintages"] == 1
