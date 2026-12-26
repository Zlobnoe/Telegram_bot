from __future__ import annotations

import csv
import logging
import math
from datetime import datetime, timezone
from io import StringIO
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import Config
from bot.database.repository import Repository
from bot.services.charts import _to_local_dt, create_week_chart, create_year_chart
from bot.utils import safe_reply

logger = logging.getLogger(__name__)
router = Router()


class ExpState(StatesGroup):
    adding = State()


# ── helpers ──────────────────────────────────────────────

def _parse_amount(text: str) -> float | None:
    """Parse a finite number from user input (supports comma as decimal separator)."""
    text = text.strip().replace(",", ".")
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


async def _ensure_settings(repo: Repository, user_id: int) -> dict:
    """Return finance_settings for user, creating defaults if needed."""
    settings = await repo.get_finance_settings(user_id)
    if settings is None:
        await repo.upsert_finance_settings(user_id, 0, 1, datetime.now().year)
        settings = await repo.get_finance_settings(user_id)
    return settings


def _fmt(val: float) -> str:
    """Format number with thousands separator."""
    if val == int(val):
        return f"{int(val):,}".replace(",", " ")
    return f"{val:,.2f}".replace(",", " ")


# ── /exp — enter expense mode ────────────────────────────

@router.message(Command("exp"))
async def cmd_exp(message: Message, state: FSMContext, repo: Repository) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)
    week = settings["current_week"]
    year = settings["current_year"]
    budget = settings["weekly_budget"]

    records = await repo.get_week_expenses(user_id, week, year)
    total = sum(r["amount"] for r in records)

    lines = [
        f"**Режим добавления расходов**",
        f"Неделя {week}, {year} год",
        f"Записей: {len(records)}, потрачено: {_fmt(total)} руб.",
    ]
    if budget > 0:
        remaining = budget - total
        lines.append(f"Бюджет: {_fmt(budget)}, осталось: {_fmt(remaining)} руб.")
    lines.append("\nОтправляйте числа — каждое станет расходом.")
    lines.append("Для выхода: /cancel")

    await state.set_state(ExpState.adding)
    await safe_reply(message, "\n".join(lines))


@router.message(Command("cancel"), StateFilter(ExpState.adding))
async def cmd_cancel_exp(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Режим расходов отключён.")


@router.message(ExpState.adding, F.text)
async def handle_expense_input(message: Message, repo: Repository, state: FSMContext) -> None:
    amount = _parse_amount(message.text)
    if amount is None:
        await message.answer("Это не число. Введите сумму расхода или /cancel для выхода.")
        return
    if amount <= 0 or amount > 1_000_000_000:
        await message.answer("Сумма должна быть положительным числом (до 1 000 000 000).")
        return

    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)
    week = settings["current_week"]
    year = settings["current_year"]
    budget = settings["weekly_budget"]

    await repo.add_expense(user_id, amount, week, year)

    records = await repo.get_week_expenses(user_id, week, year)
    total = sum(r["amount"] for r in records)

    lines = [f"+ {_fmt(amount)} руб. (неделя {week})"]

    if budget > 0:
        remaining = budget - total
        lines.append(f"Итого: {_fmt(total)} / {_fmt(budget)} — осталось {_fmt(remaining)} руб.")
        if remaining < 0:
            lines.append("\n**Бюджет превышен!**")
        elif remaining < budget * 0.2:
            lines.append("\nОсталось менее 20% бюджета!")

    await safe_reply(message, "\n".join(lines))


# ── /week [N] ────────────────────────────────────────────

@router.message(Command("week"))
async def cmd_week(message: Message, repo: Repository, config: Config) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)

    parts = message.text.split()
    if len(parts) >= 3:
        try:
            week = int(parts[1])
            year = int(parts[2])
        except ValueError:
            await message.answer("Использование: /week [номер] [год]")
            return
    elif len(parts) == 2:
        try:
            week = int(parts[1])
        except ValueError:
            await message.answer("Использование: /week [номер] [год]")
            return
        year = settings["current_year"]
    else:
        week = settings["current_week"]
        year = settings["current_year"]
    records = await repo.get_week_expenses(user_id, week, year)

    if not records:
        await message.answer(f"Нет записей за неделю {week} ({year} г.)")
        return

    total = sum(r["amount"] for r in records)
    budget = await repo.get_budget_for_week(user_id, week, year)

    lines = [
        f"**Неделя {week}** ({year} г.)",
        f"Записей: {len(records)}",
        f"Итого: {_fmt(total)} руб.",
    ]
    if budget > 0:
        remaining = budget - total
        pct = (total / budget) * 100
        status = "exceeded" if remaining < 0 else "ok"
        icon = "🔴" if status == "exceeded" else "🟢"
        lines.append(f"{icon} Бюджет: {_fmt(budget)} | {pct:.0f}% | остаток: {_fmt(remaining)}")

    await safe_reply(message, "\n".join(lines))

    # send chart
    chart = create_week_chart(records, week, budget, tz_name=config.timezone)
    photo = BufferedInputFile(chart.read(), filename=f"week_{week}.png")
    await message.answer_photo(photo)


# ── /year [YYYY] ─────────────────────────────────────────

@router.message(Command("year"))
async def cmd_year(message: Message, repo: Repository, config: Config) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)

    parts = message.text.split()
    if len(parts) >= 2:
        try:
            year = int(parts[1])
        except ValueError:
            await message.answer("Использование: /year [YYYY]")
            return
    else:
        year = settings["current_year"]

    records = await repo.get_year_expenses(user_id, year)
    if not records:
        await message.answer(f"Нет записей за {year} год.")
        return

    total = sum(r["amount"] for r in records)
    budget = await repo.get_budget_for_week(user_id, 1, year)

    # group by week
    weekly: dict[int, float] = {}
    for r in records:
        weekly[r["custom_week"]] = weekly.get(r["custom_week"], 0) + r["amount"]

    avg_week = total / len(weekly) if weekly else 0

    # group by month (in user's local timezone)
    monthly: dict[int, float] = {}
    for r in records:
        dt = _to_local_dt(r["created_at"], config.timezone)
        monthly[dt.month] = monthly.get(dt.month, 0) + r["amount"]

    avg_month = total / len(monthly) if monthly else 0

    lines = [
        f"**Статистика за {year} год**",
        f"Записей: {len(records)}",
        f"Итого: {_fmt(total)} руб.",
        f"Недель: {len(weekly)}, в среднем: {_fmt(avg_week)} руб./нед.",
        f"Месяцев: {len(monthly)}, в среднем: {_fmt(avg_month)} руб./мес.",
    ]

    await safe_reply(message, "\n".join(lines))

    chart = create_year_chart(records, year, budget, tz_name=config.timezone)
    photo = BufferedInputFile(chart.read(), filename=f"year_{year}.png")
    await message.answer_photo(photo)


# ── /budget [AMOUNT | list] ──────────────────────────────

@router.message(Command("budget"))
async def cmd_budget(message: Message, repo: Repository) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)
    parts = message.text.split()

    # /budget list
    if len(parts) >= 2 and parts[1].lower() == "list":
        history = await repo.get_budget_history(user_id)
        if not history:
            await message.answer("История бюджета пуста.")
            return
        lines = ["**История бюджета:**"]
        for h in history:
            lines.append(f"  {_fmt(h['amount'])} руб. — с недели {h['week_from']} ({h['year_from']} г.)")
        lines.append(f"\nТекущий: {_fmt(settings['weekly_budget'])} руб.")
        await safe_reply(message, "\n".join(lines))
        return

    # /budget AMOUNT
    if len(parts) >= 2:
        amount = _parse_amount(parts[1])
        if amount is None or amount < 0 or amount > 1_000_000_000:
            await message.answer("Укажите корректную сумму: /budget 25000")
            return
        old_budget = settings["weekly_budget"]
        existing_history = await repo.get_budget_history(user_id)
        if old_budget > 0 and not existing_history:
            # Preserve prior budget for weeks before this change
            await repo.add_budget_history(user_id, old_budget, 1, settings["current_year"])
        await repo.add_budget_history(
            user_id, amount, settings["current_week"], settings["current_year"]
        )
        await repo.upsert_finance_settings(
            user_id, amount, settings["current_week"], settings["current_year"]
        )
        await message.answer(
            f"Бюджет обновлён: {_fmt(old_budget)} → {_fmt(amount)} руб."
        )
        return

    # /budget (no args) — show current
    await message.answer(f"Текущий недельный бюджет: {_fmt(settings['weekly_budget'])} руб.")


@router.message(Command("budget_list"))
async def cmd_budget_list(message: Message, repo: Repository) -> None:
    user_id = message.from_user.id
    history = await repo.get_budget_history(user_id)
    if not history:
        await message.answer("История бюджета пуста.")
        return
    settings = await _ensure_settings(repo, user_id)
    lines = ["**История бюджета:**"]
    for h in history:
        lines.append(f"  {_fmt(h['amount'])} руб. — с недели {h['week_from']} ({h['year_from']} г.)")
    lines.append(f"\nТекущий: {_fmt(settings['weekly_budget'])} руб.")
    await safe_reply(message, "\n".join(lines))


# ── /delexp <id> ─────────────────────────────────────────

@router.message(Command("delexp"))
async def cmd_delexp(message: Message, repo: Repository) -> None:
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /delexp <id>\nID можно узнать через /exp_latest")
        return
    expense_id = int(parts[1])
    deleted = await repo.delete_expense(expense_id, message.from_user.id)
    if deleted:
        await message.answer(f"Запись #{expense_id} удалена.")
    else:
        await message.answer(f"Запись #{expense_id} не найдена или принадлежит другому пользователю.")


# ── /exp_latest ──────────────────────────────────────────

@router.message(Command("exp_latest"))
async def cmd_exp_latest(message: Message, repo: Repository, config: Config) -> None:
    user_id = message.from_user.id
    records = await repo.get_latest_expenses(user_id, limit=10)
    if not records:
        await message.answer("Расходов пока нет.")
        return

    tz = ZoneInfo(config.timezone)
    lines = ["**Последние 10 записей:**\n"]
    for r in records:
        dt = r["created_at"]
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt).replace(tzinfo=timezone.utc).astimezone(tz)
        lines.append(
            f"`#{r['id']}` {dt.strftime('%d.%m %H:%M')} — "
            f"**{_fmt(r['amount'])}** руб. (нед. {r['custom_week']})"
        )
    await safe_reply(message, "\n".join(lines))


# ── /newweek & /setweek ──────────────────────────────────

async def _advance_week(user_id: int, settings: dict, repo: Repository) -> str:
    week = settings["current_week"] + 1
    year = settings["current_year"]

    if week > 52:
        week = 1
        year += 1
        text = f"С новым {year} финансовым годом! Неделя 1."
    else:
        text = f"Начата неделя {week} ({year} г.)"

    await repo.upsert_finance_settings(user_id, settings["weekly_budget"], week, year)
    return text


@router.message(Command("newweek"))
async def cmd_newweek(message: Message, repo: Repository) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)
    parts = (message.text or "").split()
    force = len(parts) >= 2 and parts[1].lower() == "force"

    if not force:
        records = await repo.get_week_expenses(
            user_id, settings["current_week"], settings["current_year"]
        )
        if not records:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Переключить", callback_data="newweek:force"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="newweek:cancel"),
            ]])
            await message.answer(
                f"⚠️ В текущей неделе {settings['current_week']} ({settings['current_year']} г.) пока 0 записей.\n"
                "Точно переключить на следующую неделю, оставив эту пустой?",
                reply_markup=kb,
            )
            return

    text = await _advance_week(user_id, settings, repo)
    await message.answer(text)


@router.callback_query(F.data == "newweek:force")
async def cb_newweek_force(callback: CallbackQuery, repo: Repository) -> None:
    user_id = callback.from_user.id
    settings = await _ensure_settings(repo, user_id)
    text = await _advance_week(user_id, settings, repo)
    await callback.message.edit_text(text)
    await callback.answer()


@router.callback_query(F.data == "newweek:cancel")
async def cb_newweek_cancel(callback: CallbackQuery) -> None:
    await callback.message.edit_text("Отменено. Текущая неделя не изменена.")
    await callback.answer()


@router.message(Command("setweek"))
async def cmd_setweek(message: Message, repo: Repository) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: /setweek <неделя> [год]\n"
            f"Сейчас: неделя {settings['current_week']}, {settings['current_year']} г."
        )
        return

    try:
        week = int(parts[1])
        year = int(parts[2]) if len(parts) >= 3 else settings["current_year"]
    except ValueError:
        await message.answer("Использование: /setweek <неделя> [год]")
        return

    if not (1 <= week <= 53) or not (2020 <= year <= 2100):
        await message.answer("Неделя должна быть от 1 до 53, год — от 2020 до 2100.")
        return

    await repo.upsert_finance_settings(user_id, settings["weekly_budget"], week, year)
    records = await repo.get_week_expenses(user_id, week, year)
    total = sum(r["amount"] for r in records)
    await message.answer(
        f"✅ Установлена неделя {week} ({year} г.).\n"
        f"Записей в ней: {len(records)}, итого: {_fmt(total)} руб."
    )


# ── /stats_finance ───────────────────────────────────────

@router.message(Command("stats_finance"))
async def cmd_stats_finance(message: Message, repo: Repository, config: Config) -> None:
    user_id = message.from_user.id
    settings = await _ensure_settings(repo, user_id)
    current_week = settings["current_week"]
    current_year = settings["current_year"]
    budget = settings["weekly_budget"]

    # Current week
    current = await repo.get_week_expenses(user_id, current_week, current_year)
    current_total = sum(r["amount"] for r in current)

    # Previous week (with year rollover, supporting 53-week years)
    if current_week > 1:
        prev_week, prev_year = current_week - 1, current_year
    else:
        prev_year = current_year - 1
        prev_week = await repo.get_max_expense_week(user_id, prev_year) or 52
    prev = await repo.get_week_expenses(user_id, prev_week, prev_year)
    prev_total = sum(r["amount"] for r in prev)

    # Year data
    year_records = await repo.get_year_expenses(user_id, current_year)
    weekly: dict[int, float] = {}
    for r in year_records:
        weekly[r["custom_week"]] = weekly.get(r["custom_week"], 0) + r["amount"]

    year_total = sum(weekly.values())
    weeks_count = len(weekly)
    avg_week = year_total / weeks_count if weeks_count else 0

    best_week = min(weekly.items(), key=lambda x: x[1]) if weekly else None
    worst_week = max(weekly.items(), key=lambda x: x[1]) if weekly else None

    lines = [f"📊 **Финансовый дашборд**\n"]
    lines.append(f"Неделя {current_week}, {current_year} год\n")

    if budget > 0:
        pct = (current_total / budget) * 100
        icon = "🔴" if current_total > budget else "🟢"
        lines.append(f"Текущая неделя:  {_fmt(current_total)} / {_fmt(budget)} руб. ({pct:.0f}%) {icon}")
    else:
        lines.append(f"Текущая неделя:  {_fmt(current_total)} руб.")

    if prev:
        if budget > 0:
            pct = (prev_total / budget) * 100
            icon = "🔴" if prev_total > budget else "🟢"
            lines.append(f"Прошлая неделя:  {_fmt(prev_total)} / {_fmt(budget)} руб. ({pct:.0f}%) {icon}")
        else:
            lines.append(f"Прошлая неделя:  {_fmt(prev_total)} руб.")

    lines.append("")
    lines.append(f"Этот год: {_fmt(year_total)} руб.")
    if weeks_count:
        lines.append(f"Недель с расходами: {weeks_count} → средняя: {_fmt(avg_week)} руб/нед")
    if best_week:
        lines.append(f"Лучшая неделя: №{best_week[0]} — {_fmt(best_week[1])} руб.")
    if worst_week:
        lines.append(f"Худшая неделя: №{worst_week[0]} — {_fmt(worst_week[1])} руб.")

    await safe_reply(message, "\n".join(lines))

    if year_records:
        chart = create_year_chart(year_records, current_year, budget, tz_name=config.timezone)
        photo = BufferedInputFile(chart.read(), filename=f"year_{current_year}.png")
        await message.answer_photo(photo)


# ── /export (expenses CSV) ───────────────────────────────

@router.message(Command("fexport"))
async def cmd_fexport(message: Message, repo: Repository) -> None:
    user_id = message.from_user.id
    records = await repo.get_all_expenses(user_id)
    if not records:
        await message.answer("Нет записей для экспорта.")
        return

    buf = StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["Дата", "Сумма", "Неделя", "Год"])
    for r in records:
        writer.writerow([r["created_at"], r["amount"], r["custom_week"], r["year"]])

    total = sum(r["amount"] for r in records)
    writer.writerow([])
    writer.writerow(["ИТОГО", total, "", ""])

    data = buf.getvalue().encode("utf-8-sig")
    doc = BufferedInputFile(data, filename="expenses.csv")
    await message.answer_document(
        doc,
        caption=f"Записей: {len(records)}, итого: {_fmt(total)} руб.",
    )
