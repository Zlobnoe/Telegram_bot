from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.database.repository import Repository
from bot.services.llm import LLMService
from bot.services.news import (
    NEWS_PRESETS,
    build_ai_news_digest,
    get_news_for_user,
    resolve_news_source,
    summarize_news_item,
)
from bot.services.search import resolve_and_check_url

logger = logging.getLogger(__name__)
router = Router()

# Store item_ids for the active digest message so the user can toggle rating buttons in place
_DIGEST_ITEMS: dict[int, list[int]] = {}


def _item_feedback_kb(item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👍 Интересно", callback_data=f"news_like:{item_id}"),
        InlineKeyboardButton(text="👎 Мимо", callback_data=f"news_dislike:{item_id}"),
    ]])


def _digest_kb(item_ids: list[int], rate_mode: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if not rate_mode:
        # 1-tap TL;DR buttons in rows of 4
        row: list[InlineKeyboardButton] = []
        for idx, iid in enumerate(item_ids, 1):
            row.append(InlineKeyboardButton(text=f"📝 {idx}", callback_data=f"news_sum:{iid}"))
            if len(row) == 4:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([
            InlineKeyboardButton(text="👍/👎 Оценить", callback_data="news_rate:on"),
            InlineKeyboardButton(text="📚 Пресеты", callback_data="news_presets_menu"),
        ])
    else:
        for idx, iid in enumerate(item_ids, 1):
            rows.append([
                InlineKeyboardButton(text=f"👍 {idx}", callback_data=f"news_like:{iid}"),
                InlineKeyboardButton(text=f"👎 {idx}", callback_data=f"news_dislike:{iid}"),
            ])
        rows.append([
            InlineKeyboardButton(text="◀️ К пересказу", callback_data="news_rate:off"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _presets_kb() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for key, (name, _) in NEWS_PRESETS.items():
        row.append(InlineKeyboardButton(text=f"➕ {name}", callback_data=f"news_preset:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ── /news_add <source> [name] ─────────────────────────────

@router.message(Command("news_add"))
async def cmd_news_add(message: Message, repo: Repository) -> None:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        await message.answer(
            "Использование: /news_add &lt;источник&gt; [название]\n\n"
            "Поддерживаются:\n"
            "• RSS-ссылка: <code>/news_add https://habr.com/ru/rss/best/daily/?fl=ru Habr</code>\n"
            "• Telegram-канал: <code>/news_add @durov</code> или <code>t.me/channel</code>\n"
            "• Reddit: <code>/news_add r/selfhosted</code>\n"
            "• YouTube: <code>/news_add https://www.youtube.com/@handle</code>\n\n"
            "Готовые подборки: /news_presets",
            parse_mode="HTML",
        )
        return

    raw_src = parts[1].strip()
    custom_name = parts[2].strip() if len(parts) > 2 else ""

    url, auto_name = await resolve_news_source(raw_src)
    name = custom_name or auto_name

    if not url.startswith(("http://", "https://")):
        await message.answer(
            "Не удалось распознать источник. Укажите http(s):// URL, @telegram_канал, r/subreddit или YouTube-канал."
        )
        return

    if not await resolve_and_check_url(url):
        await message.answer("Этот URL недоступен или указывает на внутренний/непубличный адрес.")
        return

    row_id = await repo.add_news_source(message.from_user.id, url, name)
    if row_id is None:
        await message.answer("Этот источник уже добавлен.")
        return

    display = html.escape(name or url)
    await message.answer(
        f"✅ Источник добавлен: <b>{display}</b>\n<code>{html.escape(url)}</code>",
        parse_mode="HTML",
    )


# ── /news_presets ─────────────────────────────────────────

@router.message(Command("news_presets"))
async def cmd_news_presets(message: Message) -> None:
    await message.answer(
        "📚 <b>Популярные источники</b> (нажмите, чтобы добавить):",
        parse_mode="HTML",
        reply_markup=_presets_kb(),
    )


@router.callback_query(F.data == "news_presets_menu")
async def cb_news_presets_menu(callback: CallbackQuery) -> None:
    await callback.message.answer(
        "📚 <b>Популярные источники</b> (нажмите, чтобы добавить):",
        parse_mode="HTML",
        reply_markup=_presets_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("news_preset:"))
async def cb_news_preset_add(callback: CallbackQuery, repo: Repository) -> None:
    key = callback.data.split(":", 1)[1]
    preset = NEWS_PRESETS.get(key)
    if not preset:
        await callback.answer("Неизвестный пресет", show_alert=True)
        return
    name, url = preset
    row_id = await repo.add_news_source(callback.from_user.id, url, name)
    if row_id is None:
        await callback.answer(f"«{name}» уже добавлен")
    else:
        await callback.answer(f"✅ Добавлен: {name}")


# ── /news_sources & /news_remove ──────────────────────────

@router.message(Command("news_sources"))
async def cmd_news_sources(message: Message, repo: Repository) -> None:
    sources = await repo.list_news_sources(message.from_user.id)
    if not sources:
        await message.answer(
            "У вас нет добавленных источников.\n"
            "Добавьте: /news_add &lt;url / @канал / r/sub&gt; [название]\n"
            "Или выберите готовые: /news_presets",
            parse_mode="HTML",
            reply_markup=_presets_kb(),
        )
        return

    lines = ["<b>Ваши источники новостей:</b>\n"]
    for s in sources:
        name = html.escape(s["name"] or s["url"])
        url = html.escape(s["url"])
        lines.append(f"  <code>#{s['id']}</code> <b>{name}</b>\n  {url}")
    lines.append("\n/news_remove &lt;id&gt; — удалить источник")
    lines.append("/news_presets — добавить из каталога")
    lines.append("/news_mute — стоп-слова и скрытые темы")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("news_remove"))
async def cmd_news_remove(message: Message, repo: Repository) -> None:
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /news_remove &lt;id&gt;", parse_mode="HTML")
        return

    source_id = int(parts[1])
    deleted = await repo.delete_news_source(source_id, message.from_user.id)
    if deleted:
        await message.answer(f"Источник #{source_id} удалён.")
    else:
        await message.answer(f"Источник #{source_id} не найден.")


# ── /news_mute & /news_unmute ─────────────────────────────

@router.message(Command("news_mute"))
async def cmd_news_mute(message: Message, repo: Repository) -> None:
    user_id = message.from_user.id
    parts = (message.text or "").split(maxsplit=1)

    if len(parts) >= 2:
        raw_kws = [k.strip() for k in parts[1].split(",") if k.strip()]
        added = []
        for kw in raw_kws:
            if await repo.add_news_mute(user_id, kw):
                added.append(kw.lower())
        if added:
            await message.answer(
                f"🔇 Скрыты темы: <code>{html.escape(', '.join(added))}</code>",
                parse_mode="HTML",
            )
        else:
            await message.answer("Эти стоп-слова уже добавлены.")
        return

    mutes = await repo.list_news_mutes(user_id)
    if not mutes:
        await message.answer(
            "Список стоп-слов пуст.\n"
            "Добавить: <code>/news_mute крипто, реклама, казино</code>",
            parse_mode="HTML",
        )
        return

    lines = ["🔇 <b>Скрытые темы (стоп-слова):</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for m in mutes:
        lines.append(f"  <code>#{m['id']}</code> {html.escape(m['keyword'])}")
        row.append(InlineKeyboardButton(
            text=f"✖ {m['keyword'][:20]}",
            callback_data=f"news_unmute:{m['id']}",
        ))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    lines.append("\nДобавить ещё: <code>/news_mute слово1, слово2</code>")
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.message(Command("news_unmute"))
async def cmd_news_unmute(message: Message, repo: Repository) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /news_unmute &lt;слово или id&gt;", parse_mode="HTML")
        return
    deleted = await repo.delete_news_mute(message.from_user.id, parts[1])
    if deleted:
        await message.answer("🔊 Стоп-слово удалено.")
    else:
        await message.answer("Стоп-слово не найдено.")


@router.callback_query(F.data.startswith("news_unmute:"))
async def cb_news_unmute(callback: CallbackQuery, repo: Repository) -> None:
    mute_id = callback.data.split(":", 1)[1]
    ok = await repo.delete_news_mute(callback.from_user.id, mute_id)
    await callback.answer("🔊 Удалено" if ok else "Уже удалено")
    if ok:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass


# ── /news [hours] ─────────────────────────────────────────

@router.message(Command("news"))
async def cmd_news(message: Message, repo: Repository, llm: LLMService) -> None:
    user_id = message.from_user.id
    limit_msg = await llm.check_limits(user_id)
    if limit_msg:
        await message.answer(limit_msg)
        return

    sources = await repo.list_news_sources(user_id)
    if not sources:
        await message.answer(
            "Нет источников. Добавьте через /news_add или выберите из каталога:",
            reply_markup=_presets_kb(),
        )
        return

    parts = (message.text or "").split()
    hours = 24
    if len(parts) >= 2 and parts[1].isdigit():
        hours = max(1, min(168, int(parts[1])))

    wait_msg = await message.answer("🔄 Собираю новости и готовлю ИИ-дайджест…")

    articles = await get_news_for_user(user_id, repo, max_items=8, hours=hours, mark_shown=True)
    if not articles:
        await wait_msg.edit_text(
            f"Нет новых статей за последние {hours} ч.\n"
            "Попробуйте <code>/news 48</code> или добавьте источники в /news_presets.",
            parse_mode="HTML",
        )
        return

    digest_html = await build_ai_news_digest(articles, llm, user_id)
    item_ids = [a["item_id"] for a in articles if a.get("item_id")]

    sent = await wait_msg.edit_text(
        digest_html,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=_digest_kb(item_ids, rate_mode=False) if item_ids else None,
    )
    if item_ids:
        if len(_DIGEST_ITEMS) > 50:
            _DIGEST_ITEMS.pop(next(iter(_DIGEST_ITEMS)), None)
        _DIGEST_ITEMS[sent.message_id] = item_ids


# ── 1-tap TL;DR & feedback callbacks ─────────────────────

@router.callback_query(F.data.startswith("news_sum:"))
async def cb_news_summarize(callback: CallbackQuery, repo: Repository, llm: LLMService) -> None:
    try:
        item_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный ID", show_alert=True)
        return

    item = await repo.get_news_item(item_id, callback.from_user.id)
    if not item:
        await callback.answer("Новость не найдена", show_alert=True)
        return

    limit_msg = await llm.check_limits(callback.from_user.id)
    if limit_msg:
        await callback.answer(limit_msg[:200], show_alert=True)
        return

    await callback.answer("📝 Готовлю пересказ…")
    wait = await callback.message.answer("📝 Читаю статью и делаю выжимку…")
    try:
        summary_html = await summarize_news_item(item, llm, callback.from_user.id)
        await wait.edit_text(
            summary_html,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=_item_feedback_kb(item_id),
        )
    except Exception:
        logger.exception("Failed to summarize news item #%d", item_id)
        await wait.edit_text("Не удалось подготовить пересказ статьи.")


@router.callback_query(F.data.startswith("news_rate:"))
async def cb_news_rate_toggle(callback: CallbackQuery) -> None:
    mode = callback.data.split(":", 1)[1]
    item_ids = _DIGEST_ITEMS.get(callback.message.message_id)
    if not item_ids:
        await callback.answer("Откройте свежий /news для оценки")
        return
    await callback.message.edit_reply_markup(
        reply_markup=_digest_kb(item_ids, rate_mode=(mode == "on"))
    )
    await callback.answer()


@router.callback_query(F.data.startswith("news_like:"))
async def cb_news_like(callback: CallbackQuery, repo: Repository) -> None:
    item_id = int(callback.data.split(":")[1])
    await repo.set_news_feedback(item_id, callback.from_user.id, liked=1)
    if callback.message.message_id not in _DIGEST_ITEMS:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    await callback.answer("👍 Учтено — похожие темы будут выше")


@router.callback_query(F.data.startswith("news_dislike:"))
async def cb_news_dislike(callback: CallbackQuery, repo: Repository) -> None:
    item_id = int(callback.data.split(":")[1])
    await repo.set_news_feedback(item_id, callback.from_user.id, liked=0)
    if callback.message.message_id not in _DIGEST_ITEMS:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    await callback.answer("👎 Учтено — похожие темы будут понижены")
