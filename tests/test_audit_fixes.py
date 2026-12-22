from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot.database.repository import Repository
from bot.handlers.expenses import cb_newweek_force, cmd_budget, cmd_newweek, cmd_setweek
from bot.handlers.vps import _PENDING_EXEC, _cmd_vps_exec, _run_exec, cb_vpsexec
from bot.middleware.auth import AuthMiddleware
from bot.services.gemini import should_extract_facts
from bot.services.llm import LLMService, might_need_web_search
from bot.services.vps_monitor import VpsMonitorService, _parse_metrics


class TestAuditHeuristicsAndParsing(unittest.TestCase):
    def test_might_need_web_search(self) -> None:
        self.assertFalse(might_need_web_search("привет"))
        self.assertFalse(might_need_web_search("напиши функцию сортировки на python"))
        self.assertFalse(might_need_web_search("```python\nprint('news today')\n```"))
        self.assertTrue(might_need_web_search("какой сегодня курс доллара?"))
        self.assertTrue(might_need_web_search("последние новости про python"))
        self.assertTrue(might_need_web_search("what is the latest price of bitcoin"))

    def test_should_extract_facts(self) -> None:
        self.assertFalse(should_extract_facts("ок"))
        self.assertFalse(should_extract_facts("переведи этот текст на английский"))
        self.assertTrue(should_extract_facts("я живу в Челябинске и люблю кофе"))
        self.assertTrue(should_extract_facts("My cat is named Barsik"))

    def test_parse_metrics(self) -> None:
        raw = (
            "12.5\n"
            "45.0 2048 4096\n"
            "33 10.5000 32.0000\n"
            "86400\n"
            "0.15 0.20 0.25 1/200 1234\n"
            "bot|Up 2 hours|ghcr.io/zlobnoe/telegram_bot:latest\n"
        )
        m = _parse_metrics(raw)
        self.assertEqual(m["cpu_pct"], 12.5)
        self.assertEqual(m["mem_pct"], 45.0)
        self.assertEqual(m["disk_pct"], 33.0)
        self.assertEqual(m["uptime_sec"], 86400)
        containers = json.loads(m["containers_json"])
        self.assertEqual(containers[0]["name"], "bot")


class TestAuditAsyncFixes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.repo = Repository(":memory:", timezone="Asia/Yekaterinburg")
        await self.repo.connect()
        await self.repo.upsert_user(100, "tester", "Tester")

    async def asyncTearDown(self) -> None:
        await self.repo.close()

    async def test_vps_container_crash_alert_uses_previous_metric(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        config = SimpleNamespace(
            admin_id=100,
            vps_cpu_threshold=85.0,
            vps_mem_threshold=90.0,
            vps_disk_threshold=90.0,
            vps_poll_interval=300,
            vps_retention_days=7,
            vps_ssh_key_path="/nonexistent",
        )
        monitor = VpsMonitorService(bot, self.repo, config)
        server_id = await self.repo.add_vps_server("srv<1>", "127.0.0.1", 22, "root")
        server = {"id": server_id, "alias": "srv<1>", "host": "127.0.0.1", "port": 22, "user": "root"}

        prev_metric = {
            "cpu_pct": 10.0,
            "mem_pct": 20.0,
            "disk_pct": 30.0,
            "containers_json": json.dumps([{"name": "app&1", "status": "Up 3 hours"}]),
        }
        await self.repo.add_vps_metric(server_id, **prev_metric)
        prev = await self.repo.get_vps_latest_metric(server_id)

        new_metric = {
            "cpu_pct": 10.0,
            "mem_pct": 20.0,
            "disk_pct": 30.0,
            "containers_json": json.dumps([{"name": "app&1", "status": "Exited (1) <now>"}]),
        }
        await self.repo.add_vps_metric(server_id, **new_metric)
        await monitor._check_container_changes(server, new_metric, prev)

        bot.send_message.assert_awaited_once()
        sent = bot.send_message.call_args.args[1]
        self.assertIn("srv&lt;1&gt;", sent)
        self.assertIn("app&amp;1", sent)
        self.assertIn("Exited (1) &lt;now&gt;", sent)

    async def test_vps_exec_long_dangerous_command_callback_under_64_bytes(self) -> None:
        _PENDING_EXEC.clear()
        await self.repo.add_vps_server("rpi", "127.0.0.1", 22, "root")
        long_cmd = "rm -rf /tmp/" + ("very_long_directory_name_" * 5)
        msg = MagicMock()
        msg.text = f"/vps exec rpi {long_cmd}"
        msg.answer = AsyncMock()
        config = SimpleNamespace(admin_id=100, vps_ssh_key_path="/nonexistent")

        await _cmd_vps_exec(msg, ["/vps", "exec", "rpi", long_cmd], self.repo, config)
        msg.answer.assert_awaited_once()
        kb = msg.answer.call_args.kwargs["reply_markup"]
        confirm_cb = kb.inline_keyboard[0][0].callback_data
        cancel_cb = kb.inline_keyboard[0][1].callback_data
        self.assertLessEqual(len(confirm_cb.encode("utf-8")), 64)
        self.assertLessEqual(len(cancel_cb.encode("utf-8")), 64)

        # Cancel clears the pending command
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=100)
        cb.data = cancel_cb
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        await cb_vpsexec(cb, self.repo, config)
        self.assertEqual(len(_PENDING_EXEC), 0)

    async def test_vps_run_exec_escapes_html_output(self) -> None:
        msg = MagicMock()
        msg.answer = AsyncMock()
        config = SimpleNamespace(vps_ssh_key_path="/nonexistent")
        server = {"alias": "rpi<1>", "host": "127.0.0.1", "port": 22, "user": "root"}

        fake_conn = MagicMock()
        fake_conn.__aenter__ = AsyncMock(return_value=fake_conn)
        fake_conn.__aexit__ = AsyncMock(return_value=False)
        fake_conn.run = AsyncMock(return_value=SimpleNamespace(stdout="<tag> & ok", stderr=""))

        with patch("asyncssh.connect", return_value=fake_conn):
            await _run_exec(msg, server, "echo <tag> & ok", config)

        sent = msg.answer.call_args.args[0]
        self.assertIn("rpi&lt;1&gt;", sent)
        self.assertIn("&lt;tag&gt; &amp; ok", sent)

    async def test_budget_history_returns_new_budget_for_current_week(self) -> None:
        await self.repo.upsert_finance_settings(100, 20000.0, 10, 2026)

        msg = MagicMock()
        msg.from_user = SimpleNamespace(id=100)
        msg.text = "/budget 25000"
        msg.answer = AsyncMock()
        await cmd_budget(msg, self.repo)

        self.assertEqual(await self.repo.get_budget_for_week(100, 5, 2026), 20000.0)
        self.assertEqual(await self.repo.get_budget_for_week(100, 10, 2026), 25000.0)
        self.assertEqual(await self.repo.get_budget_for_week(100, 20, 2026), 25000.0)

    async def test_newweek_guards_empty_week_and_setweek_updates(self) -> None:
        await self.repo.upsert_finance_settings(100, 22000.0, 30, 2026)

        msg = MagicMock()
        msg.from_user = SimpleNamespace(id=100)
        msg.text = "/newweek"
        msg.answer = AsyncMock()
        await cmd_newweek(msg, self.repo)

        # Should NOT advance because week 30 has 0 expenses
        settings = await self.repo.get_finance_settings(100)
        self.assertEqual(settings["current_week"], 30)
        self.assertIn("0 записей", msg.answer.call_args.args[0])

        # Confirming via callback advances to 31
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=100)
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        await cb_newweek_force(cb, self.repo)
        settings = await self.repo.get_finance_settings(100)
        self.assertEqual(settings["current_week"], 31)

        # /setweek can correct back to 30
        msg_set = MagicMock()
        msg_set.from_user = SimpleNamespace(id=100)
        msg_set.text = "/setweek 30 2026"
        msg_set.answer = AsyncMock()
        await cmd_setweek(msg_set, self.repo)
        settings = await self.repo.get_finance_settings(100)
        self.assertEqual((settings["current_week"], settings["current_year"]), (30, 2026))

    async def test_prune_old_records(self) -> None:
        sid = await self.repo.add_vps_server("srv", "127.0.0.1", 22, "root")
        await self.repo._db.execute(
            "INSERT INTO vps_metrics (server_id, cpu_pct, recorded_at) VALUES (?, 10, datetime('now', '-10 days'))",
            (sid,),
        )
        await self.repo._db.execute(
            "INSERT INTO vps_metrics (server_id, cpu_pct, recorded_at) VALUES (?, 20, datetime('now', '-1 days'))",
            (sid,),
        )
        await self.repo._db.commit()

        vps_del, _ = await self.repo.prune_old_records(vps_days=7, news_days=30)
        self.assertEqual(vps_del, 1)
        latest = await self.repo.get_vps_latest_metric(sid)
        self.assertEqual(latest["cpu_pct"], 20.0)

    async def test_auth_middleware_respects_allowed_users(self) -> None:
        config = SimpleNamespace(admin_id=1, allowed_users=[200])
        mw = AuthMiddleware(config)
        handler = AsyncMock(return_value="ok")
        event = MagicMock()
        event.from_user = SimpleNamespace(id=200, username="u", first_name="U", last_name="")
        res = await mw(handler, event, {"repo": self.repo})
        self.assertEqual(res, "ok")
        handler.assert_awaited_once()

    async def test_openai_web_search_failure_preserves_prior_assistant_message(self) -> None:
        conv_id = await self.repo.create_conversation(100, "gpt-4o")
        await self.repo.add_message(conv_id, "user", "first question")
        await self.repo.add_message(conv_id, "assistant", "first answer")

        config = SimpleNamespace(
            openai_api_key="test",
            openai_base_url="https://api.openai.com/v1",
            default_model="gpt-4o",
            max_context_messages=50,
            max_context_tokens=8000,
            daily_token_limit=0,
            monthly_token_limit=0,
        )
        llm = LLMService(config, self.repo, gemini=None)
        llm._client = MagicMock()
        llm._client.responses = MagicMock()
        llm._client.responses.create = AsyncMock(side_effect=RuntimeError("Responses API down"))
        llm._chat_with_search_openai = AsyncMock(return_value="ddg answer")

        with patch("bot.services.search.search_and_fetch", new=AsyncMock(return_value="ddg results")):
            ans = await llm._chat_web_search_openai(100, "second question")

        self.assertEqual(ans, "ddg answer")
        msgs = await self.repo.get_messages(conv_id, limit=10)
        # Prior assistant message MUST still be intact; failed user message was removed before fallback
        self.assertEqual([(m["role"], m["content"]) for m in msgs], [
            ("user", "first question"),
            ("assistant", "first answer"),
        ])


if __name__ == "__main__":
    unittest.main()
