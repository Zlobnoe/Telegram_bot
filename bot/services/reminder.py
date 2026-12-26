from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot

from bot.database.repository import Repository

logger = logging.getLogger(__name__)


class ReminderService:
    """Background scheduler that checks and sends due reminders."""

    def __init__(self, bot: Bot, repo: Repository) -> None:
        self._bot = bot
        self._repo = repo
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info("Reminder scheduler started")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                reminders = await self._repo.get_pending_reminders()
                for r in reminders:
                    try:
                        # mark sent first so a failed send_message doesn't cause double-delivery
                        await self._repo.mark_reminder_sent(r["id"])
                        await self._bot.send_message(
                            r["chat_id"],
                            f"🔔 Напоминание:\n{r['text']}",
                        )
                        logger.info("Sent reminder #%d to user %d", r["id"], r["user_id"])
                    except Exception:
                        logger.exception("Failed to send reminder #%d", r["id"])
            except Exception:
                logger.exception("Reminder loop error")

            await asyncio.sleep(15)  # check every 15 seconds


def parse_remind_time(text: str) -> tuple[datetime, str] | None:
    """Parse natural language reminder time.

    Supports:
    - 'через 5 минут купить молоко'
    - 'через 2 часа позвонить'
    - 'через 1 день проверить'
    - 'in 30 minutes do something'
    - 'in 2 hours check email'
    """
    import re

    text = text.strip()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    max_delta = timedelta(days=3650)

    def _build_delta(amount: int, kind: str) -> timedelta | None:
        if amount <= 0:
            return None
        try:
            if kind == "sec":
                d = timedelta(seconds=amount)
            elif kind == "min":
                d = timedelta(minutes=amount)
            elif kind == "hour":
                d = timedelta(hours=amount)
            elif kind == "day":
                d = timedelta(days=amount)
            else:
                return None
        except OverflowError:
            return None
        return d if d <= max_delta else None

    # Russian: "через X минут/часов/дней ..."
    m = re.match(
        r"(?:через\s+)?(\d+)\s*(мин(?:ут[аыу]?)?|час(?:а|ов)?|дн(?:ей|я)?|день|сек(?:унд[аыу]?)?)\s+(.+)",
        text, re.IGNORECASE,
    )
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        reminder_text = m.group(3)

        if unit.startswith("сек"):
            delta = _build_delta(amount, "sec")
        elif unit.startswith("мин"):
            delta = _build_delta(amount, "min")
        elif unit.startswith("час"):
            delta = _build_delta(amount, "hour")
        elif unit.startswith("дн") or unit == "день":
            delta = _build_delta(amount, "day")
        else:
            return None

        if delta is None:
            return None
        return now + delta, reminder_text

    # English: "in X minutes/hours/days ..."
    m = re.match(
        r"(?:in\s+)?(\d+)\s*(sec(?:ond)?s?|min(?:ute)?s?|hours?|days?)\s+(.+)",
        text, re.IGNORECASE,
    )
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        reminder_text = m.group(3)

        if unit.startswith("sec"):
            delta = _build_delta(amount, "sec")
        elif unit.startswith("min"):
            delta = _build_delta(amount, "min")
        elif unit.startswith("hour"):
            delta = _build_delta(amount, "hour")
        elif unit.startswith("day"):
            delta = _build_delta(amount, "day")
        else:
            return None

        if delta is None:
            return None
        return now + delta, reminder_text

    return None
