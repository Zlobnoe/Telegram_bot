from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiosqlite

from bot.database.models import SCHEMA


class Repository:
    def __init__(self, db_path: str, timezone: str = "UTC") -> None:
        self._db_path = db_path
        self._timezone = timezone
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._db = await aiosqlite.connect(self._db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA busy_timeout=5000")
        await self._db.executescript(SCHEMA)
        # migrations for existing databases
        cursor = await self._db.execute("PRAGMA table_info(users)")
        user_cols = {row["name"] for row in await cursor.fetchall()}
        if "is_approved" not in user_cols:
            await self._db.execute("ALTER TABLE users ADD COLUMN is_approved BOOLEAN DEFAULT 0")
        if "is_pending" not in user_cols:
            await self._db.execute("ALTER TABLE users ADD COLUMN is_pending BOOLEAN DEFAULT 0")
        cursor = await self._db.execute("PRAGMA table_info(messages)")
        msg_cols = {row["name"] for row in await cursor.fetchall()}
        if "content_type" not in msg_cols:
            await self._db.execute("ALTER TABLE messages ADD COLUMN content_type TEXT DEFAULT 'text'")
        if "image_url" not in msg_cols:
            await self._db.execute("ALTER TABLE messages ADD COLUMN image_url TEXT")
        # migrate api_usage CHECK constraint to include vision/tts
        cursor = await self._db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='api_usage'"
        )
        row = await cursor.fetchone()
        if row and "vision" not in row["sql"]:
            await self._db.executescript("""
                ALTER TABLE api_usage RENAME TO api_usage_old;
                CREATE TABLE api_usage (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    INTEGER NOT NULL REFERENCES users(id),
                    type       TEXT NOT NULL CHECK(type IN ('chat','image','stt','vision','tts','web_search')),
                    model      TEXT,
                    tokens_used INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO api_usage SELECT * FROM api_usage_old;
                DROP TABLE api_usage_old;
                CREATE INDEX IF NOT EXISTS idx_api_usage_user ON api_usage(user_id, type);
                CREATE INDEX IF NOT EXISTS idx_api_usage_created ON api_usage(user_id, created_at);
            """)
        elif row and "web_search" not in row["sql"]:
            await self._db.executescript("""
                ALTER TABLE api_usage RENAME TO api_usage_old;
                CREATE TABLE api_usage (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    INTEGER NOT NULL REFERENCES users(id),
                    type       TEXT NOT NULL CHECK(type IN ('chat','image','stt','vision','tts','web_search')),
                    model      TEXT,
                    tokens_used INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO api_usage SELECT * FROM api_usage_old;
                DROP TABLE api_usage_old;
                CREATE INDEX IF NOT EXISTS idx_api_usage_user ON api_usage(user_id, type);
                CREATE INDEX IF NOT EXISTS idx_api_usage_created ON api_usage(user_id, created_at);
            """)
        # migration: add user_calendars table if missing
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='user_calendars'"
        )
        if not await cursor.fetchone():
            await self._db.executescript("""
                CREATE TABLE user_calendars (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id     INTEGER NOT NULL REFERENCES users(id),
                    calendar_id TEXT NOT NULL,
                    name        TEXT NOT NULL DEFAULT 'Мой календарь',
                    is_active   BOOLEAN DEFAULT 0,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, calendar_id)
                );
                CREATE INDEX IF NOT EXISTS idx_user_calendars_user ON user_calendars(user_id);
            """)
        # migration: add news tables if missing
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='news_sources'"
        )
        if not await cursor.fetchone():
            await self._db.executescript("""
                CREATE TABLE news_sources (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    INTEGER NOT NULL REFERENCES users(id),
                    url        TEXT NOT NULL,
                    name       TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, url)
                );
                CREATE TABLE news_items (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id  INTEGER NOT NULL REFERENCES users(id),
                    title    TEXT NOT NULL,
                    url      TEXT NOT NULL,
                    source   TEXT NOT NULL DEFAULT '',
                    liked    INTEGER DEFAULT NULL,
                    shown_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_news_sources_user ON news_sources(user_id);
                CREATE INDEX IF NOT EXISTS idx_news_items_user   ON news_items(user_id, shown_at);
            """)
        # migration: add vps tables if missing
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='vps_servers'"
        )
        if not await cursor.fetchone():
            await self._db.executescript("""
                CREATE TABLE vps_servers (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias    TEXT NOT NULL UNIQUE,
                    host     TEXT NOT NULL,
                    port     INTEGER NOT NULL DEFAULT 22,
                    user     TEXT NOT NULL,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE vps_metrics (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id      INTEGER NOT NULL REFERENCES vps_servers(id) ON DELETE CASCADE,
                    cpu_pct        REAL,
                    mem_pct        REAL,
                    mem_used_mb    INTEGER,
                    mem_total_mb   INTEGER,
                    disk_pct       REAL,
                    disk_used_gb   REAL,
                    disk_total_gb  REAL,
                    uptime_sec     INTEGER,
                    load_1         REAL,
                    load_5         REAL,
                    load_15        REAL,
                    containers_json TEXT,
                    recorded_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_vps_metrics ON vps_metrics(server_id, recorded_at);
            """)
        # migration: add summary column to news_items if missing
        cursor = await self._db.execute("PRAGMA table_info(news_items)")
        news_cols = {row["name"] for row in await cursor.fetchall()}
        if news_cols and "summary" not in news_cols:
            await self._db.execute(
                "ALTER TABLE news_items ADD COLUMN summary TEXT NOT NULL DEFAULT ''"
            )
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    # ── users ──────────────────────────────────────────────

    async def upsert_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        await self._db.execute(
            """INSERT INTO users (id, username, first_name)
               VALUES (?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name""",
            (user_id, username, first_name),
        )
        await self._db.commit()

    async def get_user(self, user_id: int) -> dict | None:
        cursor = await self._db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def is_user_approved(self, user_id: int) -> bool:
        cursor = await self._db.execute("SELECT is_approved FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        return bool(row and row["is_approved"])

    async def set_user_approved(self, user_id: int, approved: bool) -> None:
        await self._db.execute("UPDATE users SET is_approved = ? WHERE id = ?", (int(approved), user_id))
        await self._db.commit()

    async def is_user_pending(self, user_id: int) -> bool:
        cursor = await self._db.execute("SELECT is_pending FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        return bool(row and row["is_pending"])

    async def set_user_pending(self, user_id: int) -> None:
        await self._db.execute("UPDATE users SET is_pending = 1 WHERE id = ?", (user_id,))
        await self._db.commit()

    async def get_all_users(self) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT id, username, first_name, is_approved, created_at FROM users ORDER BY created_at DESC"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_all_users_with_stats(self) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT
                   u.id, u.username, u.first_name, u.is_approved, u.created_at,
                   COALESCE(SUM(a.tokens_used), 0) AS total_tokens,
                   COUNT(a.id) AS total_requests
               FROM users u
               LEFT JOIN api_usage a ON a.user_id = u.id
               GROUP BY u.id
               ORDER BY total_tokens DESC"""
        )
        return [dict(r) for r in await cursor.fetchall()]

    # ── conversations ──────────────────────────────────────

    async def get_active_conversation(self, user_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM conversations WHERE user_id = ? AND is_active = 1 ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_user_conversations(self, user_id: int, limit: int = 20) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT c.id, c.title, c.model, c.is_active, c.created_at,
                      COUNT(m.id) AS message_count
               FROM conversations c
               LEFT JOIN messages m ON m.conversation_id = c.id
               WHERE c.user_id = ?
               GROUP BY c.id
               ORDER BY c.created_at DESC LIMIT ?""",
            (user_id, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def switch_conversation(self, user_id: int, conv_id: int) -> bool:
        cursor = await self._db.execute(
            "SELECT id FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user_id)
        )
        if not await cursor.fetchone():
            return False
        await self._db.execute(
            "UPDATE conversations SET is_active = 0 WHERE user_id = ? AND is_active = 1", (user_id,)
        )
        await self._db.execute("UPDATE conversations SET is_active = 1 WHERE id = ?", (conv_id,))
        await self._db.commit()
        return True

    async def create_conversation(self, user_id: int, model: str, system_prompt: str = "You are a helpful assistant.") -> int:
        await self._db.execute(
            "UPDATE conversations SET is_active = 0 WHERE user_id = ? AND is_active = 1", (user_id,)
        )
        cursor = await self._db.execute(
            "INSERT INTO conversations (user_id, model, system_prompt) VALUES (?, ?, ?)",
            (user_id, model, system_prompt),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def update_conversation_model(self, conv_id: int, model: str) -> None:
        await self._db.execute("UPDATE conversations SET model = ? WHERE id = ?", (model, conv_id))
        await self._db.commit()

    async def update_conversation_system_prompt(self, conv_id: int, prompt: str) -> None:
        await self._db.execute("UPDATE conversations SET system_prompt = ? WHERE id = ?", (prompt, conv_id))
        await self._db.commit()

    async def set_conversation_title(self, conv_id: int, title: str) -> None:
        await self._db.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conv_id))
        await self._db.commit()

    # ── messages ───────────────────────────────────────────

    async def add_message(self, conversation_id: int, role: str, content: str,
                          tokens_used: int = 0, content_type: str = "text", image_url: str | None = None) -> int:
        cursor = await self._db.execute(
            "INSERT INTO messages (conversation_id, role, content, tokens_used, content_type, image_url) VALUES (?, ?, ?, ?, ?, ?)",
            (conversation_id, role, content, tokens_used, content_type, image_url),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_messages(self, conversation_id: int, limit: int = 50) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT role, content, content_type, image_url FROM messages
               WHERE conversation_id = ?
               ORDER BY created_at DESC, id DESC LIMIT ?""",
            (conversation_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in reversed(rows)]

    async def get_last_assistant_message(self, conversation_id: int) -> dict | None:
        cursor = await self._db.execute(
            """SELECT id, content FROM messages
               WHERE conversation_id = ? AND role = 'assistant'
               ORDER BY created_at DESC, id DESC LIMIT 1""",
            (conversation_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_last_user_message(self, conversation_id: int) -> None:
        """Delete the most recent user message (used for Gemini→OpenAI fallback cleanup)."""
        cursor = await self._db.execute(
            "SELECT id FROM messages WHERE conversation_id = ? AND role = 'user' ORDER BY created_at DESC, id DESC LIMIT 1",
            (conversation_id,),
        )
        row = await cursor.fetchone()
        if row:
            await self._db.execute("DELETE FROM messages WHERE id = ?", (row["id"],))
            await self._db.commit()

    async def delete_last_exchange(self, conversation_id: int) -> bool:
        """Delete the last user+assistant message pair for retry."""
        cursor = await self._db.execute(
            "SELECT id, role FROM messages WHERE conversation_id = ? ORDER BY created_at DESC, id DESC LIMIT 2",
            (conversation_id,),
        )
        rows = await cursor.fetchall()
        if not rows:
            return False
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" * len(ids))
        await self._db.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", ids)
        await self._db.commit()
        return True

    async def get_user_token_usage(self, user_id: int) -> dict:
        cursor = await self._db.execute(
            """SELECT
                   COALESCE(SUM(m.tokens_used), 0) AS total_tokens,
                   COUNT(CASE WHEN m.role = 'user' THEN 1 END) AS user_messages,
                   COUNT(CASE WHEN m.role = 'assistant' THEN 1 END) AS assistant_messages
               FROM messages m
               JOIN conversations c ON c.id = m.conversation_id
               WHERE c.user_id = ?""",
            (user_id,),
        )
        return dict(await cursor.fetchone())

    async def get_user_token_usage_by_conversation(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT c.id, c.title, c.model, c.is_active, c.created_at,
                      COALESCE(SUM(m.tokens_used), 0) AS tokens,
                      COUNT(m.id) AS message_count
               FROM conversations c
               LEFT JOIN messages m ON m.conversation_id = c.id
               WHERE c.user_id = ?
               GROUP BY c.id ORDER BY c.created_at DESC LIMIT 10""",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_all_messages_for_export(self, conversation_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT role, content, created_at FROM messages WHERE conversation_id = ? ORDER BY created_at",
            (conversation_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_last_messages_formatted(self, conversation_id: int, limit: int = 10) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT role, content, created_at FROM messages
               WHERE conversation_id = ?
               ORDER BY created_at DESC LIMIT ?""",
            (conversation_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in reversed(rows)]

    # ── api usage ──────────────────────────────────────────

    async def log_api_usage(self, user_id: int, usage_type: str, model: str, tokens_used: int = 0) -> None:
        await self._db.execute(
            "INSERT INTO api_usage (user_id, type, model, tokens_used) VALUES (?, ?, ?, ?)",
            (user_id, usage_type, model, tokens_used),
        )
        await self._db.commit()

    async def get_api_usage_summary(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT type, COUNT(*) AS count, COALESCE(SUM(tokens_used), 0) AS total_tokens
               FROM api_usage WHERE user_id = ? GROUP BY type""",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    def _local_period_starts_utc(self) -> tuple[str, str]:
        """Return (day_start_utc, month_start_utc) formatted like SQLite CURRENT_TIMESTAMP."""
        tz = ZoneInfo(self._timezone)
        now_local = datetime.now(tz)
        day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        month_start = day_start.replace(day=1)
        fmt = "%Y-%m-%d %H:%M:%S"
        return (
            day_start.astimezone(timezone.utc).strftime(fmt),
            month_start.astimezone(timezone.utc).strftime(fmt),
        )

    async def get_daily_usage_summary(self, user_id: int) -> list[dict]:
        day_start, _ = self._local_period_starts_utc()
        cursor = await self._db.execute(
            """SELECT type, COUNT(*) AS count, COALESCE(SUM(tokens_used), 0) AS total_tokens
               FROM api_usage WHERE user_id = ? AND created_at >= ? GROUP BY type""",
            (user_id, day_start),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_monthly_usage_summary(self, user_id: int) -> list[dict]:
        _, month_start = self._local_period_starts_utc()
        cursor = await self._db.execute(
            """SELECT type, COUNT(*) AS count, COALESCE(SUM(tokens_used), 0) AS total_tokens
               FROM api_usage WHERE user_id = ? AND created_at >= ? GROUP BY type""",
            (user_id, month_start),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_daily_tokens(self, user_id: int) -> int:
        day_start, _ = self._local_period_starts_utc()
        cursor = await self._db.execute(
            """SELECT COALESCE(SUM(tokens_used), 0) AS total
               FROM api_usage
               WHERE user_id = ? AND created_at >= ?""",
            (user_id, day_start),
        )
        row = await cursor.fetchone()
        return row["total"]

    async def get_monthly_tokens(self, user_id: int) -> int:
        _, month_start = self._local_period_starts_utc()
        cursor = await self._db.execute(
            """SELECT COALESCE(SUM(tokens_used), 0) AS total
               FROM api_usage
               WHERE user_id = ? AND created_at >= ?""",
            (user_id, month_start),
        )
        row = await cursor.fetchone()
        return row["total"]

    # ── reminders ─────────────────────────────────────────

    async def add_reminder(self, user_id: int, chat_id: int, text: str, remind_at: str) -> int:
        cursor = await self._db.execute(
            "INSERT INTO reminders (user_id, chat_id, text, remind_at) VALUES (?, ?, ?, ?)",
            (user_id, chat_id, text, remind_at),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_pending_reminders(self) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM reminders WHERE sent = 0 AND remind_at <= datetime('now')"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def mark_reminder_sent(self, reminder_id: int) -> None:
        await self._db.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (reminder_id,))
        await self._db.commit()

    async def get_user_reminders(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM reminders WHERE user_id = ? AND sent = 0 ORDER BY remind_at",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def delete_reminder(self, reminder_id: int, user_id: int) -> bool:
        cursor = await self._db.execute(
            "DELETE FROM reminders WHERE id = ? AND user_id = ?", (reminder_id, user_id)
        )
        await self._db.commit()
        return cursor.rowcount > 0

    # ── user memory ───────────────────────────────────────

    async def add_user_fact(self, user_id: int, fact: str) -> int:
        cursor = await self._db.execute(
            "INSERT INTO user_memory (user_id, fact) VALUES (?, ?)",
            (user_id, fact),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_user_facts(self, user_id: int, limit: int = 50) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM user_memory WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def delete_user_fact(self, fact_id: int, user_id: int) -> bool:
        cursor = await self._db.execute(
            "DELETE FROM user_memory WHERE id = ? AND user_id = ?", (fact_id, user_id)
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def clear_user_memory(self, user_id: int) -> int:
        cursor = await self._db.execute(
            "DELETE FROM user_memory WHERE user_id = ?", (user_id,)
        )
        await self._db.commit()
        return cursor.rowcount

    # ── expenses ──────────────────────────────────────────

    async def add_expense(self, user_id: int, amount: float, custom_week: int, year: int) -> int:
        cursor = await self._db.execute(
            "INSERT INTO expenses (user_id, amount, custom_week, year) VALUES (?, ?, ?, ?)",
            (user_id, amount, custom_week, year),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_week_expenses(self, user_id: int, week: int, year: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM expenses WHERE user_id = ? AND custom_week = ? AND year = ? ORDER BY created_at",
            (user_id, week, year),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_year_expenses(self, user_id: int, year: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM expenses WHERE user_id = ? AND year = ? ORDER BY created_at",
            (user_id, year),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_all_expenses(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM expenses WHERE user_id = ? ORDER BY year, custom_week, created_at",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_latest_expenses(self, user_id: int, limit: int = 10) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM expenses WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def delete_expense(self, expense_id: int, user_id: int) -> bool:
        cursor = await self._db.execute(
            "DELETE FROM expenses WHERE id = ? AND user_id = ?", (expense_id, user_id)
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def get_max_expense_week(self, user_id: int, year: int) -> int | None:
        cursor = await self._db.execute(
            "SELECT MAX(custom_week) AS max_week FROM expenses WHERE user_id = ? AND year = ?",
            (user_id, year),
        )
        row = await cursor.fetchone()
        return row["max_week"] if row and row["max_week"] is not None else None

    # ── finance settings ──────────────────────────────────

    async def get_finance_settings(self, user_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM finance_settings WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def upsert_finance_settings(self, user_id: int, weekly_budget: float,
                                       current_week: int, current_year: int) -> None:
        await self._db.execute(
            """INSERT INTO finance_settings (user_id, weekly_budget, current_week, current_year)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   weekly_budget=excluded.weekly_budget,
                   current_week=excluded.current_week,
                   current_year=excluded.current_year""",
            (user_id, weekly_budget, current_week, current_year),
        )
        await self._db.commit()

    # ── budget history ────────────────────────────────────

    async def add_budget_history(self, user_id: int, amount: float, week_from: int, year_from: int) -> int:
        cursor = await self._db.execute(
            "INSERT INTO budget_history (user_id, amount, week_from, year_from) VALUES (?, ?, ?, ?)",
            (user_id, amount, week_from, year_from),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_budget_history(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM budget_history WHERE user_id = ? ORDER BY year_from DESC, week_from DESC",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_budget_for_week(self, user_id: int, week: int, year: int) -> float:
        """Get budget that was active during a given week. Falls back to current settings."""
        cursor = await self._db.execute(
            """SELECT amount FROM budget_history
               WHERE user_id = ? AND (year_from < ? OR (year_from = ? AND week_from <= ?))
               ORDER BY year_from DESC, week_from DESC, id DESC LIMIT 1""",
            (user_id, year, year, week),
        )
        row = await cursor.fetchone()
        if row:
            return row["amount"]
        settings = await self.get_finance_settings(user_id)
        return settings["weekly_budget"] if settings else 0

    # ── user calendars ─────────────────────────────────────

    async def add_user_calendar(self, user_id: int, calendar_id: str, name: str) -> int | None:
        """Add a calendar for the user. Returns new row id, or None if already exists."""
        try:
            cursor = await self._db.execute(
                "INSERT INTO user_calendars (user_id, calendar_id, name) VALUES (?, ?, ?)",
                (user_id, calendar_id, name),
            )
            await self._db.commit()
            return cursor.lastrowid
        except Exception:
            return None

    async def list_user_calendars(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM user_calendars WHERE user_id = ? ORDER BY created_at",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_active_user_calendar(self, user_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM user_calendars WHERE user_id = ? AND is_active = 1 LIMIT 1",
            (user_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def set_active_user_calendar(self, user_id: int, cal_id: int) -> bool:
        cursor = await self._db.execute(
            "SELECT id FROM user_calendars WHERE id = ? AND user_id = ?", (cal_id, user_id)
        )
        if not await cursor.fetchone():
            return False
        await self._db.execute(
            "UPDATE user_calendars SET is_active = 0 WHERE user_id = ?", (user_id,)
        )
        await self._db.execute(
            "UPDATE user_calendars SET is_active = 1 WHERE id = ?", (cal_id,)
        )
        await self._db.commit()
        return True

    async def delete_user_calendar(self, cal_id: int, user_id: int) -> bool:
        cursor = await self._db.execute(
            "DELETE FROM user_calendars WHERE id = ? AND user_id = ?", (cal_id, user_id)
        )
        await self._db.commit()
        return cursor.rowcount > 0

    # ── news sources ──────────────────────────────────────

    async def add_news_source(self, user_id: int, url: str, name: str) -> int | None:
        """Add RSS source. Returns new id or None if duplicate."""
        try:
            cursor = await self._db.execute(
                "INSERT INTO news_sources (user_id, url, name) VALUES (?, ?, ?)",
                (user_id, url, name),
            )
            await self._db.commit()
            return cursor.lastrowid
        except Exception:
            return None

    async def list_news_sources(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM news_sources WHERE user_id = ? ORDER BY created_at",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def delete_news_source(self, source_id: int, user_id: int) -> bool:
        cursor = await self._db.execute(
            "DELETE FROM news_sources WHERE id = ? AND user_id = ?", (source_id, user_id)
        )
        await self._db.commit()
        return cursor.rowcount > 0

    # ── news items ────────────────────────────────────────

    async def add_news_item(
        self, user_id: int, title: str, url: str, source: str, summary: str = "",
    ) -> int:
        cursor = await self._db.execute(
            "INSERT INTO news_items (user_id, title, url, source, summary) VALUES (?, ?, ?, ?, ?)",
            (user_id, title, url, source, summary),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_news_item(self, item_id: int, user_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM news_items WHERE id = ? AND user_id = ?",
            (item_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def set_news_feedback(self, item_id: int, user_id: int, liked: int) -> bool:
        """Set liked=1 or liked=0 for a news item."""
        cursor = await self._db.execute(
            "UPDATE news_items SET liked = ? WHERE id = ? AND user_id = ?",
            (liked, item_id, user_id),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def get_disliked_sources(self, user_id: int, limit: int = 50) -> list[str]:
        """Return source names the user has disliked at least once (legacy)."""
        cursor = await self._db.execute(
            """SELECT DISTINCT source FROM news_items
               WHERE user_id = ? AND liked = 0 AND source != ''
               ORDER BY shown_at DESC LIMIT ?""",
            (user_id, limit),
        )
        return [r["source"] for r in await cursor.fetchall()]

    async def get_news_source_scores(self, user_id: int, days: int = 60) -> dict[str, int]:
        """Return net feedback score (+1 per like, -1 per dislike) per news source."""
        cursor = await self._db.execute(
            """SELECT source,
                      SUM(CASE WHEN liked = 1 THEN 1 WHEN liked = 0 THEN -1 ELSE 0 END) AS score
               FROM news_items
               WHERE user_id = ? AND liked IS NOT NULL AND source != ''
                 AND shown_at >= datetime('now', ?)
               GROUP BY source""",
            (user_id, f"-{days} days"),
        )
        return {r["source"]: int(r["score"] or 0) for r in await cursor.fetchall()}

    async def get_recent_rated_news(self, user_id: int, liked: int, limit: int = 30) -> list[str]:
        """Return titles of recent liked (1) or disliked (0) news items."""
        cursor = await self._db.execute(
            """SELECT title FROM news_items
               WHERE user_id = ? AND liked = ?
               ORDER BY shown_at DESC, id DESC LIMIT ?""",
            (user_id, liked, limit),
        )
        return [r["title"] for r in await cursor.fetchall()]

    async def get_shown_urls_last_24h(self, user_id: int) -> set[str]:
        """Return URLs already shown to the user in the last 24 hours."""
        cursor = await self._db.execute(
            """SELECT url FROM news_items
               WHERE user_id = ? AND shown_at >= datetime('now', '-24 hours')""",
            (user_id,),
        )
        return {r["url"] for r in await cursor.fetchall()}

    # ── news mutes ────────────────────────────────────────

    async def add_news_mute(self, user_id: int, keyword: str) -> bool:
        kw = keyword.strip().lower()
        if not kw:
            return False
        cursor = await self._db.execute(
            "INSERT OR IGNORE INTO news_mutes (user_id, keyword) VALUES (?, ?)",
            (user_id, kw),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def list_news_mutes(self, user_id: int) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM news_mutes WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def delete_news_mute(self, user_id: int, id_or_kw: str) -> bool:
        val = id_or_kw.strip()
        if val.isdigit():
            cursor = await self._db.execute(
                "DELETE FROM news_mutes WHERE id = ? AND user_id = ?",
                (int(val), user_id),
            )
        else:
            cursor = await self._db.execute(
                "DELETE FROM news_mutes WHERE keyword = ? AND user_id = ?",
                (val.lower(), user_id),
            )
        await self._db.commit()
        return cursor.rowcount > 0

    # ── vikunja settings ──────────────────────────────────

    async def get_vikunja_settings(self, user_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM vikunja_settings WHERE user_id = ?", (user_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def upsert_vikunja_settings(
        self,
        user_id: int,
        base_url: str,
        api_token: str,
        default_project_id: int = 0,
        default_project: str = "",
    ) -> None:
        await self._db.execute(
            """INSERT INTO vikunja_settings
                   (user_id, base_url, api_token, default_project_id, default_project)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   base_url=excluded.base_url,
                   api_token=excluded.api_token,
                   default_project_id=excluded.default_project_id,
                   default_project=excluded.default_project""",
            (user_id, base_url, api_token, default_project_id, default_project),
        )
        await self._db.commit()

    # ── vps servers ────────────────────────────────────────

    async def add_vps_server(self, alias: str, host: str, port: int, user: str) -> int:
        cursor = await self._db.execute(
            "INSERT INTO vps_servers (alias, host, port, user) VALUES (?, ?, ?, ?)",
            (alias, host, port, user),
        )
        await self._db.commit()
        return cursor.lastrowid

    async def get_vps_servers(self) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM vps_servers ORDER BY added_at"
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_vps_server_by_alias(self, alias: str) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM vps_servers WHERE alias = ?", (alias,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_vps_server(self, alias: str) -> bool:
        cursor = await self._db.execute(
            "DELETE FROM vps_servers WHERE alias = ?", (alias,)
        )
        await self._db.commit()
        return cursor.rowcount > 0

    # ── vps metrics ────────────────────────────────────────

    async def add_vps_metric(self, server_id: int, **metrics) -> None:
        await self._db.execute(
            """INSERT INTO vps_metrics
               (server_id, cpu_pct, mem_pct, mem_used_mb, mem_total_mb,
                disk_pct, disk_used_gb, disk_total_gb, uptime_sec,
                load_1, load_5, load_15, containers_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                server_id,
                metrics.get("cpu_pct"),
                metrics.get("mem_pct"),
                metrics.get("mem_used_mb"),
                metrics.get("mem_total_mb"),
                metrics.get("disk_pct"),
                metrics.get("disk_used_gb"),
                metrics.get("disk_total_gb"),
                metrics.get("uptime_sec"),
                metrics.get("load_1"),
                metrics.get("load_5"),
                metrics.get("load_15"),
                metrics.get("containers_json"),
            ),
        )
        await self._db.commit()

    async def get_vps_metrics(self, server_id: int, hours: int = 24) -> list[dict]:
        cursor = await self._db.execute(
            """SELECT * FROM vps_metrics
               WHERE server_id = ?
                 AND recorded_at >= datetime('now', ? || ' hours')
               ORDER BY recorded_at""",
            (server_id, f"-{hours}"),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_vps_latest_metric(self, server_id: int) -> dict | None:
        cursor = await self._db.execute(
            """SELECT * FROM vps_metrics WHERE server_id = ?
               ORDER BY recorded_at DESC, id DESC LIMIT 1""",
            (server_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def prune_old_records(self, vps_days: int = 7, news_days: int = 30) -> tuple[int, int]:
        """Delete old vps_metrics and news_items to prevent unbounded DB growth."""
        cur_vps = await self._db.execute(
            "DELETE FROM vps_metrics WHERE recorded_at < datetime('now', ?)",
            (f"-{vps_days} days",),
        )
        cur_news = await self._db.execute(
            "DELETE FROM news_items WHERE shown_at < datetime('now', ?)",
            (f"-{news_days} days",),
        )
        await self._db.commit()
        return cur_vps.rowcount, cur_news.rowcount

    # ── torrent watches (RuTracker series auto-update) ─────

    _WATCH_UPDATABLE_COLS = frozenset({
        "forum_id",
        "title",
        "download_dir",
        "last_info_hash",
        "torrent_id",
        "known_files_json",
        "pending_hash",
        "pending_new_files",
        "pending_release",
        "last_checked_at",
        "last_updated_at",
    })

    async def upsert_torrent_watch(
        self,
        user_id: int,
        topic_id: int,
        *,
        title: str = "",
        download_dir: str = "/downloads/series",
        last_info_hash: str = "",
        torrent_id: int | None = None,
        forum_id: int | None = None,
        known_files_json: str = "[]",
    ) -> int:
        await self._db.execute(
            """INSERT INTO torrent_watches
                   (user_id, topic_id, forum_id, title, download_dir,
                    last_info_hash, torrent_id, known_files_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(topic_id) DO UPDATE SET
                   user_id=excluded.user_id,
                   forum_id=COALESCE(excluded.forum_id, torrent_watches.forum_id),
                   title=CASE WHEN excluded.title != '' THEN excluded.title ELSE torrent_watches.title END,
                   download_dir=excluded.download_dir,
                   last_info_hash=CASE WHEN excluded.last_info_hash != '' THEN excluded.last_info_hash ELSE torrent_watches.last_info_hash END,
                   torrent_id=COALESCE(excluded.torrent_id, torrent_watches.torrent_id),
                   known_files_json=CASE WHEN excluded.known_files_json != '[]' THEN excluded.known_files_json ELSE torrent_watches.known_files_json END""",
            (
                user_id,
                topic_id,
                forum_id,
                title,
                download_dir,
                last_info_hash.upper(),
                torrent_id,
                known_files_json,
            ),
        )
        await self._db.commit()
        row = await self.get_torrent_watch_by_topic(topic_id)
        return int(row["id"]) if row else 0

    async def list_torrent_watches(self, user_id: int | None = None) -> list[dict]:
        if user_id is not None:
            cursor = await self._db.execute(
                "SELECT * FROM torrent_watches WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            )
        else:
            cursor = await self._db.execute(
                "SELECT * FROM torrent_watches ORDER BY created_at DESC"
            )
        return [dict(r) for r in await cursor.fetchall()]

    async def get_torrent_watch_by_topic(self, topic_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM torrent_watches WHERE topic_id = ?", (topic_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_torrent_watch(self, watch_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT * FROM torrent_watches WHERE id = ?", (watch_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_torrent_watch(self, topic_id: int, **fields) -> None:
        valid = {k: v for k, v in fields.items() if k in self._WATCH_UPDATABLE_COLS}
        if not valid:
            return
        set_clause = ", ".join(f"{col} = ?" for col in valid)
        values = list(valid.values()) + [topic_id]
        await self._db.execute(
            f"UPDATE torrent_watches SET {set_clause} WHERE topic_id = ?",
            values,
        )
        await self._db.commit()

    async def delete_torrent_watch(self, id_or_topic: int, user_id: int | None = None) -> bool:
        if user_id is not None:
            cursor = await self._db.execute(
                "DELETE FROM torrent_watches WHERE (id = ? OR topic_id = ?) AND user_id = ?",
                (id_or_topic, id_or_topic, user_id),
            )
        else:
            cursor = await self._db.execute(
                "DELETE FROM torrent_watches WHERE id = ? OR topic_id = ?",
                (id_or_topic, id_or_topic),
            )
        await self._db.commit()
        return cursor.rowcount > 0
