from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot.database.repository import Repository
from bot.handlers.admin import cb_model
from bot.handlers.commands import _section_text
from bot.handlers.expenses import _parse_amount
from bot.handlers.tasks import _resolve_vikunja
from bot.handlers.torrents import _WATCH_HELP_HTML
from bot.middleware.auth import AuthMiddleware
from bot.services.reminder import parse_remind_time
from bot.services.rutracker import (
    RuTrackerWatchService,
    compute_delta_plan,
    extract_rutracker_topic_id,
    extract_topic_id_from_torrent_bytes,
    parse_rutracker_atom,
)
from bot.services.search import is_safe_resolved_ip, is_safe_url
from bot.services.transmission import TransmissionService
from bot.utils import md_to_html


SAMPLE_ATOM_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>RuTracker.org</title>
  <updated>2026-12-26T10:00:00+00:00</updated>
  <entry>
    <title>[Обновлено] Гарри Поттер / Harry Potter / Сезон: 1 / Серии: 1-5 из 8 [2026, WEB-DL 1080p]</title>
    <link href="https://rutracker.org/forum/viewtopic.php?t=6957537"/>
    <link rel="enclosure" href="magnet:?xt=urn:btih:2222222222222222222222222222222222222222&amp;tr=http%3A%2F%2Fbt3.t-ru.org%2Fann%3Fmagnet" type="application/x-bittorrent"/>
    <id>tag:rto.feed,2026-12-26:/t/6957537</id>
    <updated>2026-12-26T09:45:00+00:00</updated>
    <category term="f-189" label="Зарубежные сериалы"/>
  </entry>
</feed>
"""


class TestRuTrackerParsingAndDelta(unittest.TestCase):
    def test_extract_topic_ids(self) -> None:
        self.assertEqual(
            extract_rutracker_topic_id("https://rutracker.org/forum/viewtopic.php?t=6957537"),
            6957537,
        )
        self.assertEqual(
            extract_rutracker_topic_id("https://rutracker.nl/forum/viewtopic.php?p=999&t=123456"),
            123456,
        )
        self.assertEqual(extract_rutracker_topic_id("t=654321"), 654321)
        self.assertEqual(extract_rutracker_topic_id("6957537"), 6957537)
        self.assertIsNone(extract_rutracker_topic_id("https://rutracker.org/forum/viewtopic.php?p=999"))

        raw = b"d7:comment47:https://rutracker.org/forum/viewtopic.php?t=777888e"
        self.assertEqual(extract_topic_id_from_torrent_bytes(raw), 777888)
        self.assertIsNone(extract_topic_id_from_torrent_bytes(b"d4:infod4:name4:teste"))

    def test_parse_rutracker_atom(self) -> None:
        entries = parse_rutracker_atom(SAMPLE_ATOM_XML)
        self.assertIn(6957537, entries)
        e = entries[6957537]
        self.assertEqual(e["info_hash"], "2" * 40)
        self.assertEqual(e["forum_id"], 189)
        self.assertTrue(e["magnet"].startswith("magnet:?xt=urn:btih:2222"))
        self.assertFalse(e["clean_title"].startswith("[Обновлено]"))

    def test_compute_delta_plan_same_folder_and_renamed_folder(self) -> None:
        prev = [
            {"name": "Harry.Potter.S01/S01E01.mkv", "length": 1500},
            {"name": "Harry.Potter.S01/S01E02.mkv", "length": 1600},
        ]
        # Case 1: same root folder — Transmission reuses E01 & E02 on disk via hash check
        new_same = [
            {"name": "Harry.Potter.S01/S01E01.mkv", "length": 1500},
            {"name": "Harry.Potter.S01/S01E02.mkv", "length": 1600},
            {"name": "Harry.Potter.S01/S01E03.mkv", "length": 1700},
        ]
        added, unwanted = compute_delta_plan(prev, new_same)
        self.assertEqual([f["name"] for f in added], ["S01E03.mkv"])
        self.assertEqual(unwanted, [])

        # Case 2: uploader renamed root folder — mark E01 & E02 unwanted so only E03 downloads
        new_renamed = [
            {"name": "Harry.Potter.S01.E01-03/S01E01.mkv", "length": 1500},
            {"name": "Harry.Potter.S01.E01-03/S01E02.mkv", "length": 1600},
            {"name": "Harry.Potter.S01.E01-03/S01E03.mkv", "length": 1700},
        ]
        added2, unwanted2 = compute_delta_plan(prev, new_renamed)
        self.assertEqual([f["name"] for f in added2], ["S01E03.mkv"])
        self.assertEqual(unwanted2, [0, 1])

    def test_homelab_help_includes_rutracker_watch_guide(self) -> None:
        homelab_html = _section_text("homelab")
        self.assertIn("/watch", homelab_html)
        self.assertIn("RuTracker", homelab_html)
        self.assertIn(".torrent", homelab_html)
        self.assertIn("Plex", homelab_html)
        self.assertIn("viewtopic.php?t=", _WATCH_HELP_HTML)


class TestSecurityFixes(unittest.TestCase):
    def test_ssrf_url_and_resolved_ip(self) -> None:
        self.assertFalse(is_safe_url("http://192.168.88.111.nip.io:9091/"))
        self.assertFalse(is_safe_url("http://127.0.0.1.sslip.io/"))
        self.assertFalse(is_safe_url("http://192.168.88.1/"))
        self.assertFalse(is_safe_url("http://[::ffff:192.168.88.1]/"))
        self.assertTrue(is_safe_url("https://feed.rutracker.cc/atom/f/0.atom"))

        self.assertFalse(is_safe_resolved_ip("192.168.88.111"))
        self.assertFalse(is_safe_resolved_ip("127.0.0.1"))
        self.assertFalse(is_safe_resolved_ip("169.254.169.254"))
        self.assertFalse(is_safe_resolved_ip("::ffff:192.168.1.1"))
        # VPN FakeIP (198.18.0.0/15) and public IPs must remain allowed
        self.assertTrue(is_safe_resolved_ip("198.18.0.42"))
        self.assertTrue(is_safe_resolved_ip("93.184.216.34"))

    def test_expenses_nan_inf_rejected(self) -> None:
        self.assertIsNone(_parse_amount("nan"))
        self.assertIsNone(_parse_amount("inf"))
        self.assertIsNone(_parse_amount("-inf"))
        self.assertEqual(_parse_amount("-5"), -5.0)
        self.assertEqual(_parse_amount("120.5"), 120.5)

    def test_md_to_html_safe_links(self) -> None:
        self.assertEqual(md_to_html('say "hi"'), 'say "hi"')
        self.assertEqual(md_to_html("[click](javascript:alert(1))"), "click")
        self.assertEqual(
            md_to_html('[x](https://evil.example/" onclick="x)'),
            '<a href="https://evil.example/&quot; onclick=&quot;x">x</a>',
        )

    def test_reminder_overflow_returns_none(self) -> None:
        self.assertIsNone(parse_remind_time("через 999999999999999 дней тест"))
        self.assertIsNone(parse_remind_time("через 0 минут тест"))


class TestRuTrackerWatchAndSecurityAsync(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.repo = Repository(":memory:", timezone="Asia/Yekaterinburg")
        await self.repo.connect()
        await self.repo.upsert_user(100, "admin", "Admin")
        await self.repo.upsert_user(200, "guest", "Guest")

    async def asyncTearDown(self) -> None:
        await self.repo.close()

    async def test_watch_full_episode_update_delta_and_notification(self) -> None:
        old_hash = "1" * 40
        new_hash = "2" * 40
        prev_files = [
            {"name": "HP.S01.E01-04/S01E01.mkv", "length": 1000},
            {"name": "HP.S01.E01-04/S01E02.mkv", "length": 1000},
        ]
        await self.repo.upsert_torrent_watch(
            100,
            6957537,
            title="Гарри Поттер",
            download_dir="/downloads/series",
            last_info_hash=old_hash,
            torrent_id=10,
            known_files_json=json.dumps(prev_files),
        )

        tr = TransmissionService("http://127.0.0.1:9091/transmission/rpc")
        tr.get_torrent_details = AsyncMock(side_effect=[
            # 1) Old torrent lookup during _apply_topic_update
            {
                "id": 10,
                "name": "HP.S01.E01-04",
                "hashString": old_hash.lower(),
                "downloadDir": "/downloads/series",
                "percentDone": 1.0,
                "files": prev_files,
                "fileStats": [{"bytesCompleted": 1000}, {"bytesCompleted": 1000}],
            },
            # 2) Pending download check: metadata arrived & downloading E05
            {
                "id": 11,
                "name": "HP.S01.E01-05",
                "hashString": new_hash.lower(),
                "downloadDir": "/downloads/series",
                "status": 4,
                "totalSize": 3200,
                "sizeWhenDone": 1200,
                "leftUntilDone": 500,
                "percentDone": 0.6,
                "files": [
                    {"name": "HP.S01.E01-05/S01E01.mkv", "length": 1000},
                    {"name": "HP.S01.E01-05/S01E02.mkv", "length": 1000},
                    {"name": "HP.S01.E01-05/S01E05.mkv", "length": 1200},
                ],
                "fileStats": [],
            },
            # 3) Pending download check: E05 finished!
            {
                "id": 11,
                "name": "HP.S01.E01-05",
                "hashString": new_hash.lower(),
                "downloadDir": "/downloads/series",
                "status": 6,
                "totalSize": 3200,
                "sizeWhenDone": 1200,
                "leftUntilDone": 0,
                "percentDone": 1.0,
                "files": [
                    {"name": "HP.S01.E01-05/S01E01.mkv", "length": 1000},
                    {"name": "HP.S01.E01-05/S01E02.mkv", "length": 1000},
                    {"name": "HP.S01.E01-05/S01E05.mkv", "length": 1200},
                ],
                "fileStats": [
                    {"bytesCompleted": 0},
                    {"bytesCompleted": 0},
                    {"bytesCompleted": 1200},
                ],
            },
        ])
        tr.remove_torrent_keep_data = AsyncMock()
        tr.add_magnet = AsyncMock(return_value={"id": 11, "name": "HP.S01.E01-05", "duplicate": False})
        tr.set_files_unwanted = AsyncMock()

        bot = MagicMock()
        bot.send_message = AsyncMock()

        svc = RuTrackerWatchService(self.repo, tr, bot=bot, admin_id=100)
        with patch("bot.services.rutracker.safe_fetch_text", new=AsyncMock(return_value=SAMPLE_ATOM_XML)):
            triggered = await svc.check_feeds_once()

        self.assertEqual(len(triggered), 1)
        tr.remove_torrent_keep_data.assert_awaited_once_with(10)
        tr.add_magnet.assert_awaited_once()
        self.assertEqual(tr.add_magnet.call_args.kwargs["download_dir"], "/downloads/series")

        # Pending poll 1: marks E01 & E02 unwanted because root folder was renamed, does not notify yet
        fin1 = await svc.check_pending_downloads_once()
        self.assertEqual(fin1, [])
        tr.set_files_unwanted.assert_awaited_once_with(11, [0, 1])
        bot.send_message.assert_not_awaited()

        # Pending poll 2: finished! Sends rich ready-to-watch notification
        fin2 = await svc.check_pending_downloads_once()
        self.assertEqual(len(fin2), 1)
        bot.send_message.assert_awaited_once()
        sent_text = bot.send_message.call_args.args[1]
        self.assertIn("Вышла и уже скачалась новая серия", sent_text)
        self.assertIn("S01E05.mkv", sent_text)
        self.assertIn("Plex", sent_text)

        # Watch state cleared pending_hash and learned forum_id=189
        w = await self.repo.get_torrent_watch_by_topic(6957537)
        self.assertIsNone(w["pending_hash"])
        self.assertEqual(w["forum_id"], 189)
        self.assertEqual(w["last_info_hash"], new_hash)

    async def test_auth_middleware_escapes_html_in_user_name(self) -> None:
        config = SimpleNamespace(admin_id=100, allowed_users=[])
        mw = AuthMiddleware(config)
        handler = AsyncMock()
        bot = MagicMock()
        bot.send_message = AsyncMock()
        event = MagicMock()
        event.bot = bot
        event.answer = AsyncMock()
        event.from_user = SimpleNamespace(
            id=999,
            username="evil<user>",
            first_name='<a href="https://evil">Click</a>',
            last_name="<broken",
        )

        await mw(handler, event, {"repo": self.repo})
        handler.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        msg_text = bot.send_message.call_args.args[1]
        self.assertIn("&lt;a href=&quot;https://evil&quot;&gt;Click&lt;/a&gt;", msg_text)
        self.assertIn("&lt;broken", msg_text)

    async def test_non_admin_model_allowlist_and_vikunja_token_isolation(self) -> None:
        cfg = SimpleNamespace(
            admin_id=100,
            available_models=["gpt-4o-mini"],
            vikunja_url="http://192.168.88.111:3456",
            vikunja_api_token="super-secret-admin-token",
        )
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=200)
        cb.data = "model:o1-pro"
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()

        await cb_model(cb, self.repo, cfg)
        cb.answer.assert_awaited_once()
        self.assertIn("недоступна", cb.answer.call_args.args[0])
        cb.message.edit_text.assert_not_awaited()

        # Non-admin must NOT inherit admin's global vikunja_url or vikunja_api_token
        guest_vk = await _resolve_vikunja(200, self.repo, cfg)
        self.assertEqual(guest_vk["base_url"], "")
        self.assertEqual(guest_vk["api_token"], "")

        # Even if admin switches to another URL, global token must NOT be sent to that new URL
        await self.repo.upsert_vikunja_settings(100, "https://other.example", "", 0, "")
        admin_other = await _resolve_vikunja(100, self.repo, cfg)
        self.assertEqual(admin_other["base_url"], "https://other.example")
        self.assertEqual(admin_other["api_token"], "")


if __name__ == "__main__":
    unittest.main()
