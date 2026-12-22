from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from bot.handlers.gcal import _handle_del, _show_events
from bot.services.gcal import event_sort_key, format_event_html
from bot.services.gcal_digest import GCalDigestService


class TestGCalFormattingAndSorting(unittest.TestCase):
    def test_sort_all_day_before_timed_and_timezone_conversion(self) -> None:
        events = [
            {
                "id": "evt_late",
                "summary": "Вечерний звонок",
                "start": {"dateTime": "2026-12-22T14:00:00Z"},  # 19:00 +05:00
                "_cal_name": "Работа",
            },
            {
                "id": "evt_morning",
                "summary": "Утренний стендап",
                "start": {"dateTime": "2026-12-22T09:30:00+05:00"},
                "_cal_name": "Личный",
            },
            {
                "id": "evt_allday",
                "summary": "День рождения",
                "start": {"date": "2026-12-22"},
                "_cal_name": "Семья",
            },
        ]
        events.sort(key=lambda e: event_sort_key(e, "Asia/Yekaterinburg"))
        self.assertEqual([e["id"] for e in events], ["evt_allday", "evt_morning", "evt_late"])

        formatted_single = format_event_html(events[1], "Asia/Yekaterinburg", show_cal=False)
        self.assertIn("09:30 — Утренний стендап", formatted_single)
        self.assertNotIn("[Личный]", formatted_single)
        self.assertIn("<code>evt_morn</code>", formatted_single)

        formatted_multi_week = format_event_html(
            events[2], "Asia/Yekaterinburg", show_date=True, show_cal=True, show_id=True,
        )
        self.assertIn("22.12 19:00 — Вечерний звонок <i>[Работа]</i>", formatted_multi_week)

        formatted_allday = format_event_html(
            events[0], "Asia/Yekaterinburg", show_date=False, show_cal=True, show_id=False,
        )
        self.assertEqual(formatted_allday, "  весь день — День рождения <i>[Семья]</i>")

    def test_html_escaping_in_summary_and_cal_name(self) -> None:
        ev = {
            "id": "id<12345678",
            "summary": "Q&A <sync>",
            "start": {"dateTime": "2026-12-22T10:00:00+05:00"},
            "_cal_name": "A&B <Cal>",
        }
        line = format_event_html(ev, "Asia/Yekaterinburg", show_cal=True, show_id=True)
        self.assertIn("Q&amp;A &lt;sync&gt;", line)
        self.assertIn("<i>[A&amp;B &lt;Cal&gt;]</i>", line)
        self.assertIn("<code>id&lt;12345</code>", line)


class TestMultiCalendarHandlersAndDigest(unittest.IsolatedAsyncioTestCase):
    async def test_show_events_merges_and_handles_partial_failure(self) -> None:
        svc1 = MagicMock()
        svc1.timezone = "Asia/Yekaterinburg"
        svc1.get_events = AsyncMock(return_value=[
            {"id": "aaa11111", "summary": "Позже", "start": {"dateTime": "2026-12-22T15:00:00+05:00"}},
        ])

        svc2 = MagicMock()
        svc2.timezone = "Asia/Yekaterinburg"
        svc2.get_events = AsyncMock(return_value=[
            {"id": "bbb22222", "summary": "Раньше", "start": {"dateTime": "2026-12-22T10:00:00+05:00"}},
        ])

        svc_bad = MagicMock()
        svc_bad.timezone = "Asia/Yekaterinburg"
        svc_bad.get_events = AsyncMock(side_effect=RuntimeError("403 Forbidden"))

        msg = MagicMock()
        msg.answer = AsyncMock()

        gcals = [
            ({"id": 1, "name": "tgbot"}, svc1),
            ({"id": 2, "name": "Работа"}, svc2),
            ({"id": 3, "name": "Сломанный"}, svc_bad),
        ]
        await _show_events(msg, gcals, "today")

        msg.answer.assert_awaited_once()
        sent_text = msg.answer.call_args.args[0]
        self.assertLess(sent_text.index("10:00 — Раньше"), sent_text.index("15:00 — Позже"))
        self.assertIn("<i>[Работа]</i>", sent_text)
        self.assertIn("<i>[tgbot]</i>", sent_text)
        self.assertIn("Не удалось загрузить: «Сломанный»", sent_text)

    async def test_handle_del_finds_event_in_secondary_calendar(self) -> None:
        svc1 = MagicMock()
        svc1.timezone = "Asia/Yekaterinburg"
        svc1.get_events = AsyncMock(return_value=[])
        svc1.delete_event = AsyncMock(return_value=True)

        svc2 = MagicMock()
        svc2.timezone = "Asia/Yekaterinburg"
        svc2.get_events = AsyncMock(return_value=[
            {"id": "target999999", "summary": "Удалить"},
        ])
        svc2.delete_event = AsyncMock(return_value=True)

        msg = MagicMock()
        msg.answer = AsyncMock()

        gcals = [
            ({"id": 1, "name": "tgbot"}, svc1),
            ({"id": 2, "name": "Работа"}, svc2),
        ]
        await _handle_del(msg, gcals, "target99")

        svc1.delete_event.assert_not_awaited()
        svc2.delete_event.assert_awaited_once_with("target999999")
        sent_text = msg.answer.call_args.args[0]
        self.assertIn("удалено из «Работа»", sent_text)

    async def test_digest_merges_user_calendars_and_falls_back_when_empty(self) -> None:
        svc1 = MagicMock()
        svc1.get_events = AsyncMock(return_value=[
            {"id": "1", "summary": "Второе", "start": {"dateTime": "2026-12-22T12:00:00+05:00"}},
        ])
        svc2 = MagicMock()
        svc2.get_events = AsyncMock(return_value=[
            {"id": "2", "summary": "Первое", "start": {"dateTime": "2026-12-22T08:00:00+05:00"}},
        ])
        registry = MagicMock()
        registry.get_service = MagicMock(side_effect=lambda cid: svc1 if cid == "c1" else svc2)

        repo = MagicMock()
        repo.list_user_calendars = AsyncMock(return_value=[
            {"id": 1, "calendar_id": "c1", "name": "tgbot", "is_active": 1},
            {"id": 2, "calendar_id": "c2", "name": "Личный", "is_active": 0},
        ])

        config = SimpleNamespace(admin_id=123, timezone="Asia/Yekaterinburg", gcal_daily_hour=8)
        digest = GCalDigestService(
            bot=MagicMock(),
            config=config,
            gcal=None,
            weather=MagicMock(),
            repo=repo,
            gcal_registry=registry,
        )

        today = datetime(2026, 12, 22, 0, 0, tzinfo=ZoneInfo("Asia/Yekaterinburg"))
        block = await digest._build_calendar_block(today)
        self.assertIn("Сегодня 22.12.2026", block)
        self.assertLess(block.index("08:00 — Первое"), block.index("12:00 — Второе"))
        self.assertIn("<i>[Личный]</i>", block)
        self.assertIn("<i>[tgbot]</i>", block)

        # Fallback to single self._gcal when user_calendars is empty
        repo.list_user_calendars = AsyncMock(return_value=[])
        fallback_svc = MagicMock()
        fallback_svc.get_events = AsyncMock(return_value=[
            {"id": "f1", "summary": "Фоллбэк", "start": {"dateTime": "2026-12-22T11:00:00+05:00"}},
        ])
        digest_fallback = GCalDigestService(
            bot=MagicMock(),
            config=config,
            gcal=fallback_svc,
            weather=MagicMock(),
            repo=repo,
            gcal_registry=registry,
        )
        block_fb = await digest_fallback._build_calendar_block(today)
        self.assertIn("11:00 — Фоллбэк", block_fb)
        self.assertNotIn("[", block_fb)


if __name__ == "__main__":
    unittest.main()
