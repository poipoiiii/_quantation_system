"""test_news_features.py — 新闻事件层的 PIT 与幂等性（agents.md §5.1 / §5.10）。

核心断言：
1. 事件可用时点 = max(create_time, update_time)，编辑过的消息按编辑时刻生效。
2. 落在某根 K 线内的事件只影响该根，恰好等于收线时刻的事件归入下一根；
   截断未来事件后，历史行特征逐位不变。
3. 没有事件时计数为 0，「距上条新闻」为 NaN——不编造。
4. 撤回消息不产生事件；同一输入重复运行结果一致。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src import news
from tests.conftest import BASE_MS, make_raw_klines

H = 3_600_000


def make_bars(n: int = 100) -> pd.DataFrame:
    raw = make_raw_klines(n=n, freq="1h")
    out = raw.set_index(pd.to_datetime(raw["open_time"], unit="ms", utc=True))
    return out.drop(columns="open_time")


def make_event(seq: int, avail_ms: int, kind: str = "headline", metric: str = "",
               actual: float = float("nan"), forecast: float = float("nan")) -> news.NewsEvent:
    return news.NewsEvent(
        event_id=f"om_test:{seq}",
        message_id="om_test",
        available_at_ms=avail_ms,
        kind=kind,
        metric=metric,
        forecast=forecast,
        actual=actual,
        previous=float("nan"),
        unit="",
        text=f"paragraph {seq}",
    )


class TestTimeParsing:
    def test_seconds_and_milliseconds(self) -> None:
        assert news._to_ms("1700000000") == 1_700_000_000_000
        assert news._to_ms("1700000000123") == 1_700_000_000_123
        assert news._to_ms(1_700_000_000) == 1_700_000_000_000
        assert news._to_ms(None) == 0

    def test_iso8601(self) -> None:
        assert news._to_ms("2026-12-04T03:34:00Z") == int(
            pd.Timestamp("2026-12-04T03:34:00Z").timestamp() * 1000
        )


class TestAvailabilityPointInTime:
    def test_edited_message_available_at_update_time(self) -> None:
        """编辑过的消息：正文只在最后一次编辑时刻才可知，不能按首发时刻回填。"""
        raw = {
            "message_id": "om_1",
            "msg_type": "text",
            "create_time": str(BASE_MS),
            "update_time": str(BASE_MS + 90 * 60_000),
            "content": '{"text": "非农预期 9 万"}',
            "sender": {"id": "ou_bot", "name": "田所浩二"},
        }
        rec = news.normalize_message(raw, chat_id="oc_test")
        assert rec is not None
        assert rec.published_at_ms == BASE_MS
        assert rec.available_at_ms == BASE_MS + 90 * 60_000

    def test_unedited_message_available_at_publish_time(self) -> None:
        raw = {
            "message_id": "om_2",
            "msg_type": "text",
            "create_time": str(BASE_MS),
            "content": '{"text": "hi"}',
            "sender": {"id": "ou_bot", "name": "田所浩二"},
        }
        rec = news.normalize_message(raw, chat_id="oc_test")
        assert rec is not None
        assert rec.available_at_ms == rec.published_at_ms == BASE_MS

    def test_post_message_is_flattened(self) -> None:
        content = {
            "title": "OKX 模拟盘·通知",
            "content": [
                [{"tag": "text", "text": "[新闻] 今晚非农"}],
                [{"tag": "text", "text": "预期新增 "}, {"tag": "text", "text": "9 万"}],
            ],
        }
        rec = news.normalize_message(
            {"message_id": "om_3", "msg_type": "post", "create_time": str(BASE_MS),
             "content": content, "sender": {"id": "ou_bot", "name": "田所浩二"}},
            chat_id="oc_test",
        )
        assert rec is not None
        assert "OKX 模拟盘·通知" in rec.text
        assert "[新闻] 今晚非农" in rec.text
        assert "预期新增 9 万" in rec.text


class TestEventExtraction:
    def test_classification(self) -> None:
        assert news.classify_paragraph("[新闻] 今晚非农，时间与预期都确认了") == "headline"
        assert news.classify_paragraph("非农：预期新增 9 万人，失业率 4.1%") == "macro_release"
        assert news.classify_paragraph("[新闻] 非农实际 11 万，高于预期 9 万") == "macro_release"
        assert news.classify_paragraph("平仓 0.3 BTC，止损上移") == "action_signal"
        assert news.classify_paragraph("一、先说我这一轮为什么重锚") == "commentary"

    def test_macro_words_without_numbers_are_not_release(self) -> None:
        """只说「降息预期被推后」但没有数字，不是数据发布，不能计入宏观事件。"""
        assert news.classify_paragraph("就业强，降息预期被推后") == "macro_mention"
        assert news.classify_paragraph("3. 今晚 CPI 前 30 分钟起不开新仓") == "macro_mention"

    def test_numbers_extracted_from_real_style_paragraph(self) -> None:
        paragraph = "非农：北京时间今晚 21:30，预期新增 9 万人（前值 16.5 万），失业率 4.1%"
        events = news.extract_events([
            news.MessageRecord(
                message_id="om_x", chat_id="oc_test", sender_id="ou_bot",
                sender_name="田所浩二", msg_type="text",
                published_at_ms=BASE_MS, updated_at_ms=BASE_MS, available_at_ms=BASE_MS,
                deleted=False, text=paragraph,
            )
        ])
        assert len(events) == 1
        event = events[0]
        assert event.kind == "macro_release"
        assert event.metric == "非农"
        assert event.forecast == 9.0
        assert event.previous == 16.5
        assert np.isnan(event.actual)  # 未公布就不编造
        assert event.text == paragraph

    def test_deleted_message_yields_no_event(self) -> None:
        events = news.extract_events([
            news.MessageRecord(
                message_id="om_y", chat_id="oc_test", sender_id="ou_bot",
                sender_name="田所浩二", msg_type="text",
                published_at_ms=BASE_MS, updated_at_ms=BASE_MS, available_at_ms=BASE_MS,
                deleted=True, text="[新闻] 已被撤回的消息",
            )
        ])
        assert events == []


class TestFeatureAlignment:
    def test_event_belongs_to_bar_containing_it(self) -> None:
        bars = make_bars(100)
        avail = BASE_MS + 40 * H + 1  # bar 40 中间
        df = news.add_news_features(bars, news.events_frame([make_event(0, avail)]))
        assert df["feat_news_cnt_24h"].iloc[40] == 1
        assert df["feat_news_cnt_24h"].iloc[39] == 0
        assert df["feat_news_cnt_24h"].iloc[41] == 1  # 24h 窗口内继续可见

    def test_incomplete_window_is_nan_not_partial(self) -> None:
        """窗口没攒满 24 根时给 NaN，不用偏小的部分计数冒充完整窗口。"""
        bars = make_bars(100)
        df = news.add_news_features(bars, news.events_frame([make_event(0, BASE_MS + 40 * H + 1)]))
        assert df["feat_news_cnt_24h"].iloc[:23].isna().all()
        assert df["feat_news_cnt_24h"].iloc[23:].notna().all()

    def test_event_at_close_boundary_goes_to_next_bar(self) -> None:
        """恰好等于收线时刻的事件，保守归入下一根。"""
        bars = make_bars(100)
        # bar 49 的收线时刻 = BASE_MS + 50*H = bar 50 的开盘时刻
        df = news.add_news_features(bars, news.events_frame([make_event(0, BASE_MS + 50 * H)]))
        assert df["feat_news_cnt_24h"].iloc[49] == 0
        assert df["feat_news_cnt_24h"].iloc[50] == 1

    def test_features_invariant_to_future_events(self) -> None:
        """截掉 CUT 之后才可用的事件，前 CUT 行特征必须逐位一致。"""
        bars = make_bars(120)
        cut = 80
        cut_close = BASE_MS + (cut + 1) * H
        events = news.events_frame([
            make_event(0, BASE_MS + 5 * H + 1),
            make_event(1, BASE_MS + 40 * H + 1, kind="macro_release", metric="非农",
                       actual=11.0, forecast=9.0),
            make_event(2, BASE_MS + 90 * H + 1, kind="macro_release", metric="CPI",
                       actual=3.4, forecast=3.1),
        ])
        future_only = events[events["available_at_ms"] <= cut_close]
        full = news.add_news_features(bars, events)
        trunc = news.add_news_features(bars, future_only)
        cols = [c for c in full.columns if c.startswith("feat_news_")]
        pd.testing.assert_frame_equal(full[cols].iloc[: cut + 1], trunc[cols].iloc[: cut + 1])

    def test_surprise_carried_forward(self) -> None:
        bars = make_bars(60)
        events = news.events_frame([
            make_event(0, BASE_MS + 30 * H + 1, kind="macro_release", metric="非农",
                       actual=11.0, forecast=9.0),
        ])
        df = news.add_news_features(bars, events)
        assert np.isnan(df["feat_news_surprise_last"].iloc[29])  # 公布前不可知
        assert df["feat_news_surprise_last"].iloc[30] == 2.0
        assert df["feat_news_surprise_last"].iloc[59] == 2.0

    def test_close_boundary_consistent_between_counts_and_carry(self) -> None:
        """恰好等于收线时刻的事件：计数与携带列必须一致地归入下一根。"""
        bars = make_bars(60)
        close_of_40 = BASE_MS + 41 * H  # bar 40 的收线时刻
        events = news.events_frame([
            make_event(0, close_of_40, kind="macro_release", metric="CPI",
                       actual=3.4, forecast=3.1),
        ])
        df = news.add_news_features(bars, events)
        assert df["feat_news_cnt_24h"].iloc[40] == 0
        assert np.isnan(df["feat_news_surprise_last"].iloc[40])
        assert df["feat_news_cnt_24h"].iloc[41] == 1
        assert df["feat_news_surprise_last"].iloc[41] == pytest.approx(0.3)
        assert df["feat_news_minutes_since_last"].iloc[41] == pytest.approx(60.0)

    def test_event_before_first_bar_feeds_minutes_since_last(self) -> None:
        """首根 K 线之前的事件没有归属行、不计入窗口，但「距上条」必须看到它存在。"""
        bars = make_bars(30)
        df = news.add_news_features(
            bars, news.events_frame([make_event(0, BASE_MS - 10 * H)])
        )
        assert df["feat_news_cnt_24h"].fillna(0.0).eq(0).all()  # 不参与计数（窗口未满为 NaN）
        # 首根收线时刻 BASE_MS + H，距事件 11 小时 = 660 分钟，而不是 NaN
        assert df["feat_news_minutes_since_last"].iloc[0] == pytest.approx(660.0)

    def test_no_events_is_honest(self) -> None:
        """没有事件时：计数为 0，其余为 NaN，不得用 0 冒充「刚发过新闻」。"""
        bars = make_bars(30)
        df = news.add_news_features(bars, news.events_frame([]))
        assert (df["feat_news_cnt_24h"] == 0).all()
        assert df["feat_news_minutes_since_last"].isna().all()
        assert df["feat_news_surprise_last"].isna().all()

    def test_idempotent(self) -> None:
        bars = make_bars(40)
        events = news.events_frame([make_event(0, BASE_MS + 3 * H + 1)])
        first = news.add_news_features(bars, events)
        second = news.add_news_features(first, events)
        cols = [c for c in first.columns if c.startswith("feat_news_")]
        pd.testing.assert_frame_equal(first[cols], second[cols])


class TestRawLayerIdempotency:
    def test_sync_upserts_by_message_id(self, tmp_path, monkeypatch) -> None:
        """重复同步同一批消息不得产生重复行；编辑过的消息按 update_time 覆盖。"""
        base = news.MessageRecord(
            message_id="om_1", chat_id="oc_test", sender_id="ou_bot",
            sender_name="田所浩二", msg_type="text",
            published_at_ms=BASE_MS, updated_at_ms=BASE_MS, available_at_ms=BASE_MS,
            deleted=False, text="原文",
        )
        monkeypatch.setattr(news, "fetch_messages", lambda *a, **k: [base])
        first = news.sync("oc_test", tmp_path / "raw", tmp_path / "meta", senders=["田所浩二"])
        second = news.sync("oc_test", tmp_path / "raw", tmp_path / "meta", senders=["田所浩二"])
        assert first["total"] == second["total"] == 1
        assert second["added"] == 0

        edited = news.MessageRecord(
            message_id="om_1", chat_id="oc_test", sender_id="ou_bot",
            sender_name="田所浩二", msg_type="text",
            published_at_ms=BASE_MS, updated_at_ms=BASE_MS + H,
            available_at_ms=BASE_MS + H, deleted=False, text="补了新的非农数据",
        )
        monkeypatch.setattr(news, "fetch_messages", lambda *a, **k: [edited])
        third = news.sync("oc_test", tmp_path / "raw", tmp_path / "meta", senders=["田所浩二"])
        assert third["updated"] == 1
        assert third["total"] == 1
        stored = news.load_raw(tmp_path / "raw" / "oc_test.jsonl")["om_1"]
        assert stored.text == "补了新的非农数据"
        assert stored.available_at_ms == BASE_MS + H

    def test_sender_filter_drops_others(self, tmp_path, monkeypatch) -> None:
        bot = news.MessageRecord(
            message_id="om_bot", chat_id="oc_test", sender_id="ou_bot",
            sender_name="田所浩二", msg_type="text",
            published_at_ms=BASE_MS, updated_at_ms=BASE_MS, available_at_ms=BASE_MS,
            deleted=False, text="[新闻] A",
        )
        human = news.MessageRecord(
            message_id="om_human", chat_id="oc_test", sender_id="ou_human",
            sender_name="路人", msg_type="text",
            published_at_ms=BASE_MS + 1, updated_at_ms=BASE_MS + 1,
            available_at_ms=BASE_MS + 1, deleted=False, text="闲聊",
        )
        monkeypatch.setattr(news, "fetch_messages", lambda *a, **k: [bot, human])
        report = news.sync("oc_test", tmp_path / "raw", tmp_path / "meta", senders=["田所浩二"])
        assert report["fetched"] == 2
        assert report["dropped_sender_mismatch"] == 1
        assert report["total"] == 1
