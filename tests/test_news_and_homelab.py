from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot.database.repository import Repository
from bot.handlers.tasks import VikunjaConfiguredFilter
from bot.handlers.torrents import _PENDING_TORRENTS, _extract_magnet_name, _store_pending, cb_tr_pick_folder
from bot.services.news import (
    _parse_telegram_channel_html,
    build_ai_news_digest,
    get_news_for_user,
    resolve_news_source,
)
from bot.services.transmission import TransmissionService, category_label_for_dir
from bot.services.vikunja import VikunjaService


class TestNewsAndHomelab(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.repo = Repository(":memory:", timezone="Asia/Yekaterinburg")
        await self.repo.connect()
        await self.repo.upsert_user(100, "tester", "Tester")

    async def asyncTearDown(self) -> None:
        await self.repo.close()

    async def test_resolve_news_sources(self) -> None:
        self.assertEqual(
            await resolve_news_source("@durov"),
            ("https://t.me/s/durov", "@durov"),
        )
        self.assertEqual(
            await resolve_news_source("https://t.me/habr_com"),
            ("https://t.me/s/habr_com", "@habr_com"),
        )
        self.assertEqual(
            await resolve_news_source("r/selfhosted"),
            ("https://www.reddit.com/r/selfhosted/.rss", "r/selfhosted"),
        )
        self.assertEqual(
            await resolve_news_source("https://www.youtube.com/channel/UC123456"),
            ("https://www.youtube.com/feeds/videos.xml?channel_id=UC123456", "YouTube"),
        )

        fake_yt_html = '<html><head><title>Tech Channel - YouTube</title></head><body>"externalId":"UCabc999"</body></html>'
        with patch("bot.services.news._fetch_url_text", new=AsyncMock(return_value=fake_yt_html)):
            url, name = await resolve_news_source("https://www.youtube.com/@techchan")
        self.assertEqual(url, "https://www.youtube.com/feeds/videos.xml?channel_id=UCabc999")
        self.assertEqual(name, "Tech Channel")

    async def test_parse_telegram_channel_html(self) -> None:
        now = datetime.now(timezone.utc)
        recent_iso = (now - timedelta(hours=2)).isoformat()
        old_iso = (now - timedelta(hours=40)).isoformat()
        sample_html = f"""
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_text">Заголовок поста<br/>Подробности о релизе Python 3.14 и новом JIT.</div>
            <a class="tgme_widget_message_date" href="https://t.me/testchan/42">
              <time datetime="{recent_iso}"></time>
            </a>
          </div>
        </div>
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_text">Старая новость которой уже больше суток</div>
            <a class="tgme_widget_message_date" href="https://t.me/testchan/10">
              <time datetime="{old_iso}"></time>
            </a>
          </div>
        </div>
        """
        items = _parse_telegram_channel_html(
            sample_html, "https://t.me/s/testchan", cutoff=now - timedelta(hours=24),
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://t.me/testchan/42")
        self.assertIn("Заголовок поста", items[0]["title"])
        self.assertIn("Python 3.14", items[0]["summary"])

    async def test_news_mutes_ranking_and_ai_digest(self) -> None:
        await self.repo.add_news_source(100, "https://example.com/rss", "Habr")
        await self.repo.add_news_mute(100, "крипто")

        # Seed 1 dislike on Habr (must NOT ban Habr!) and 1 like on Python topic
        id_old_dis = await self.repo.add_news_item(100, "Скучная реклама банков", "https://example.com/old1", "Habr")
        await self.repo.set_news_feedback(id_old_dis, 100, liked=0)
        id_old_like = await self.repo.add_news_item(100, "Оптимизация Python и Docker", "https://example.com/old2", "Habr")
        await self.repo.set_news_feedback(id_old_like, 100, liked=1)

        now = datetime.now(timezone.utc)
        mock_articles = [
            {"title": "Крипто биржа взлетела", "url": "https://example.com/a1", "published": now, "summary": "btc"},
            {"title": "Обычная заметка про дизайн", "url": "https://example.com/a2", "published": now, "summary": "design"},
            {"title": "Новый релиз Docker для Python", "url": "https://example.com/a3", "published": now - timedelta(hours=1), "summary": "docker python"},
        ]

        with patch("bot.services.news.fetch_feed", new=AsyncMock(return_value=mock_articles)):
            picked = await get_news_for_user(100, self.repo, max_items=5, mark_shown=True)

        # Muted crypto item is filtered out; Python/Docker item ranks #1 despite being 1h older
        self.assertEqual([p["url"] for p in picked], ["https://example.com/a3", "https://example.com/a2"])
        self.assertTrue(all(p.get("item_id") for p in picked))

        # AI digest formats safe HTML from JSON response
        fake_llm = MagicMock()
        fake_llm.generate_ephemeral = AsyncMock(return_value=json.dumps({
            "items": [
                {"index": 1, "tldr": "Вышел Docker <v28> & ускорил Python-сборки."},
                {"index": 2, "tldr": "Короткий разбор трендов UI."},
            ]
        }))
        digest = await build_ai_news_digest(picked, fake_llm, 100)
        self.assertIn("Docker &lt;v28&gt; &amp; ускорил", digest)
        self.assertIn('href="https://example.com/a3"', digest)

        # Fallback when LLM fails
        fake_llm.generate_ephemeral = AsyncMock(side_effect=RuntimeError("quota"))
        digest_fb = await build_ai_news_digest(picked, fake_llm, 100)
        self.assertIn("Новый релиз Docker для Python", digest_fb)

    async def test_transmission_409_handshake_and_completion_notification(self) -> None:
        tr = TransmissionService("http://192.168.88.111:9091/transmission/rpc")

        resp_409 = MagicMock()
        resp_409.status_code = 409
        resp_409.headers = {"X-Transmission-Session-Id": "sess-123"}

        resp_ok = MagicMock()
        resp_ok.status_code = 200
        resp_ok.raise_for_status = MagicMock()
        resp_ok.json = MagicMock(return_value={
            "result": "success",
            "arguments": {"torrent-added": {"id": 7, "name": "Linux ISO"}},
        })

        fake_client = MagicMock()
        fake_client.post = AsyncMock(side_effect=[resp_409, resp_ok])

        with patch("bot.services.transmission.get_http_client", return_value=fake_client):
            added = await tr.add_magnet("magnet:?xt=urn:btih:abcdef123456&dn=Ubuntu+ISO", download_dir="/downloads/film")

        self.assertEqual(added["id"], 7)
        self.assertEqual(added["name"], "Linux ISO")
        self.assertEqual(tr._session_id, "sess-123")
        # Verify download-dir was passed in the RPC payload
        last_payload = fake_client.post.call_args.kwargs["json"]
        self.assertEqual(last_payload["arguments"]["download-dir"], "/downloads/film")

        # Verify move_torrent calls torrent-set-location with move=True
        tr._rpc = AsyncMock(return_value={})
        await tr.move_torrent(7, "/downloads/series")
        tr._rpc.assert_awaited_once_with(
            "torrent-set-location",
            {"ids": [7], "location": "/downloads/series", "move": True},
        )
        self.assertEqual(category_label_for_dir("/downloads/mult/series/"), "🧸 Мультсериалы")
        self.assertEqual(_extract_magnet_name("magnet:?xt=urn:btih:abc&dn=Dune%202024"), "Dune 2024")

        # Verify folder picker callback passes chosen download_dir
        _PENDING_TORRENTS.clear()
        tok = _store_pending("magnet", "magnet:?xt=urn:btih:abc&dn=Dune", "Dune")
        tr.add_magnet = AsyncMock(return_value={"id": 8, "name": "Dune", "duplicate": False})
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=100)
        cb.data = f"tr:pick:{tok}:anime_series"
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        cfg = SimpleNamespace(admin_id=100)
        await cb_tr_pick_folder(cb, cfg, tr)
        tr.add_magnet.assert_awaited_once_with("magnet:?xt=urn:btih:abc&dn=Dune", download_dir="/downloads/anime/series")
        self.assertIn("/downloads/anime/series", cb.message.edit_text.call_args.args[0])

        # Poll 1 (initial seed): already-done #1 must NOT alert; #2 is downloading
        tr.list_torrents = AsyncMock(side_effect=[
            [
                {"id": 1, "name": "Old Movie", "totalSize": 1000, "leftUntilDone": 0, "percentDone": 1.0},
                {"id": 2, "name": "New Movie", "totalSize": 2000, "leftUntilDone": 500, "percentDone": 0.75},
            ],
            [
                {"id": 1, "name": "Old Movie", "totalSize": 1000, "leftUntilDone": 0, "percentDone": 1.0},
                {"id": 2, "name": "New Movie", "totalSize": 2000, "leftUntilDone": 0, "percentDone": 1.0},
            ],
        ])
        first = await tr.check_completions_once()
        self.assertEqual(first, [])
        second = await tr.check_completions_once()
        self.assertEqual([t["name"] for t in second], ["New Movie"])

    async def test_vikunja_service_and_filter(self) -> None:
        vk = VikunjaService()
        fake_client = MagicMock()

        put_resp = MagicMock()
        put_resp.raise_for_status = MagicMock()
        put_resp.json = MagicMock(return_value={"id": 42, "title": "Купить кофе"})
        fake_client.put = AsyncMock(return_value=put_resp)

        get_resp = MagicMock()
        get_resp.raise_for_status = MagicMock()
        get_resp.json = MagicMock(return_value={"id": 42, "title": "Купить кофе", "done": False})
        fake_client.get = AsyncMock(return_value=get_resp)

        post_resp = MagicMock()
        post_resp.raise_for_status = MagicMock()
        post_resp.json = MagicMock(return_value={"id": 42, "title": "Купить кофе", "done": True})
        fake_client.post = AsyncMock(return_value=post_resp)

        with patch("bot.services.vikunja.get_http_client", return_value=fake_client):
            created = await vk.create_task("http://192.168.88.111:3456", "tok", 1, "Купить кофе")
            self.assertEqual(created["id"], 42)
            done = await vk.set_task_done("http://192.168.88.111:3456", "tok", 42, done=True)
            self.assertTrue(done["done"])

        # Filter returns False when token not configured, True once saved
        flt = VikunjaConfiguredFilter()
        msg = SimpleNamespace(from_user=SimpleNamespace(id=100))
        cfg = SimpleNamespace(vikunja_url="http://192.168.88.111:3456", vikunja_api_token=None)
        self.assertFalse(await flt(msg, self.repo, cfg))
        await self.repo.upsert_vikunja_settings(100, "http://192.168.88.111:3456", "tk_secret", 1, "Inbox")
        self.assertTrue(await flt(msg, self.repo, cfg))


if __name__ == "__main__":
    unittest.main()
