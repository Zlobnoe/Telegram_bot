from __future__ import annotations

import html
import logging
import secrets

import httpx
from aiogram import F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import Config
from bot.database.repository import Repository
from bot.handlers.chat import _send_response, make_stream_editor
from bot.handlers.torrents import MAGNET_RE
from bot.services.llm import LLMService
from bot.services.search import resolve_and_check_url
from bot.services.vikunja import VikunjaService

logger = logging.getLogger(__name__)
router = Router()

_PENDING_FWD: dict[str, str] = {}
_MAX_PENDING_FWD = 100


def _is_admin(user_id: int, config: Config) -> bool:
    admin_id = getattr(config, "admin_id", None)
    return admin_id is not None and user_id == admin_id


async def _resolve_vikunja(user_id: int, repo: Repository, config: Config) -> dict:
    saved = await repo.get_vikunja_settings(user_id)
    admin_id = getattr(config, "admin_id", None)
    allow_global = admin_id is None or user_id == admin_id

    saved_url = (saved["base_url"] if saved and saved.get("base_url") else "").rstrip("/")
    saved_token = saved["api_token"] if saved and saved.get("api_token") else ""
    global_url = (getattr(config, "vikunja_url", None) or "").rstrip("/")
    global_token = getattr(config, "vikunja_api_token", None) or ""

    base_url = saved_url or (global_url if allow_global else "")
    # Never pair the global admin API token with a custom/different URL (prevents token exfiltration)
    if saved_token:
        api_token = saved_token
    elif allow_global and global_token and (not saved_url or saved_url == global_url):
        api_token = global_token
    else:
        api_token = ""

    proj_id = int(saved["default_project_id"]) if saved else 0
    proj_name = (saved["default_project"] or "") if saved else ""
    return {
        "base_url": base_url,
        "api_token": api_token,
        "default_project_id": proj_id,
        "default_project": proj_name,
    }


class VikunjaConfiguredFilter(BaseFilter):
    """Matches only when the user has both Vikunja URL and API token configured."""

    async def __call__(self, message: Message, repo: Repository, config: Config) -> bool:
        if not message.from_user:
            return False
        cfg = await _resolve_vikunja(message.from_user.id, repo, config)
        return bool(cfg["base_url"] and cfg["api_token"])


def _vikunja_err_text(exc: Exception, base_url: str) -> str:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return (
            f"🔴 Vikunja недоступна по адресу <code>{html.escape(base_url)}</code>.\n"
            "Если контейнер остановлен, запустить можно командой:\n"
            "<code>/vps exec raspi docker start vikunja-vikunja-1</code>"
        )
    return f"Ошибка Vikunja: <code>{html.escape(str(exc)[:200])}</code>"


def _setup_hint(base_url: str) -> str:
    url_info = f"\nАдрес уже задан: <code>{html.escape(base_url)}</code>" if base_url else "\nСначала задайте адрес: <code>/task url http://192.168.88.111:3456</code>"
    return (
        "📋 <b>Vikunja ещё не подключена.</b>"
        f"{url_info}\n\n"
        "Создайте API-токен в Vikunja (Настройки → API Tokens) и отправьте:\n"
        "<code>/task token ваш_токен</code>\n"
        "(сообщение с токеном бот сразу удалит из чата)"
    )


async def _ensure_project(
    user_id: int, cfg: dict, repo: Repository, vikunja: VikunjaService,
) -> tuple[int, str]:
    if cfg["default_project_id"] > 0:
        return cfg["default_project_id"], cfg["default_project"]
    projects = await vikunja.list_projects(cfg["base_url"], cfg["api_token"])
    if not projects:
        raise RuntimeError("В Vikunja нет доступных проектов")
    proj = projects[0]
    pid = int(proj["id"])
    pname = str(proj.get("title") or f"#{pid}")
    await repo.upsert_vikunja_settings(user_id, cfg["base_url"], cfg["api_token"], pid, pname)
    return pid, pname


async def _render_tasks(
    cfg: dict, vikunja: VikunjaService,
) -> tuple[str, InlineKeyboardMarkup]:
    tasks = await vikunja.list_open_tasks(
        cfg["base_url"], cfg["api_token"], project_id=cfg["default_project_id"], limit=12,
    )
    proj_label = f" · <i>{html.escape(cfg['default_project'])}</i>" if cfg["default_project"] else ""
    if not tasks:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="vk:refresh"),
            InlineKeyboardButton(text="📁 Проект", callback_data="vk:projects"),
        ]])
        return f"📋 <b>Задачи Vikunja</b>{proj_label}\n\nОткрытых задач нет! Добавить: <code>/task текст</code>", kb

    lines = [f"📋 <b>Задачи Vikunja</b>{proj_label}\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for t in tasks:
        tid = int(t["id"])
        title = html.escape(str(t.get("title") or f"#{tid}"))
        lines.append(f"• <code>#{tid}</code> {title}")
        row.append(InlineKeyboardButton(text=f"✅ #{tid}", callback_data=f"vk:done:{tid}"))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        InlineKeyboardButton(text="🔄 Обновить", callback_data="vk:refresh"),
        InlineKeyboardButton(text="📁 Проект", callback_data="vk:projects"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(Command("tasks"))
async def cmd_tasks(
    message: Message, repo: Repository, config: Config, vikunja: VikunjaService,
) -> None:
    cfg = await _resolve_vikunja(message.from_user.id, repo, config)
    if not cfg["base_url"] or not cfg["api_token"]:
        await message.answer(_setup_hint(cfg["base_url"]), parse_mode="HTML")
        return
    try:
        text, kb = await _render_tasks(cfg, vikunja)
        await message.answer(text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        logger.exception("Vikunja /tasks error")
        await message.answer(_vikunja_err_text(exc, cfg["base_url"]), parse_mode="HTML")


@router.message(Command("task"))
async def cmd_task(
    message: Message, repo: Repository, config: Config, vikunja: VikunjaService,
) -> None:
    user_id = message.from_user.id
    cfg = await _resolve_vikunja(user_id, repo, config)
    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""

    # /task url <http://...>
    if arg.lower().startswith("url "):
        new_url = arg[4:].strip().rstrip("/")
        if not new_url.startswith(("http://", "https://")):
            await message.answer("URL должен начинаться с http:// или https://")
            return
        if not _is_admin(user_id, config) and not await resolve_and_check_url(new_url):
            await message.answer("Недопустимый URL сервера Vikunja (внутренние адреса запрещены).")
            return
        saved = await repo.get_vikunja_settings(user_id)
        prev_url = (saved["base_url"] if saved and saved.get("base_url") else "").rstrip("/")
        # Reset stored token if switching to a different host to prevent token leakage
        kept_token = saved["api_token"] if (saved and prev_url == new_url) else ""
        await repo.upsert_vikunja_settings(
            user_id,
            new_url,
            kept_token,
            cfg["default_project_id"] if prev_url == new_url else 0,
            cfg["default_project"] if prev_url == new_url else "",
        )
        await message.answer(f"✅ Адрес Vikunja сохранён: <code>{html.escape(new_url)}</code>", parse_mode="HTML")
        return

    # /task token <api_token>
    if arg.lower().startswith("token "):
        token = arg[6:].strip()
        try:
            await message.delete()
        except Exception:
            pass
        if not cfg["base_url"]:
            await message.answer("Сначала задайте адрес: <code>/task url http://192.168.88.111:3456</code>", parse_mode="HTML")
            return
        try:
            projects = await vikunja.list_projects(cfg["base_url"], token)
        except Exception as exc:
            await message.answer(
                f"Не удалось подключиться с этим токеном.\n{_vikunja_err_text(exc, cfg['base_url'])}",
                parse_mode="HTML",
            )
            return
        pid = int(projects[0]["id"]) if projects else 0
        pname = str(projects[0].get("title") or "") if projects else ""
        await repo.upsert_vikunja_settings(user_id, cfg["base_url"], token, pid, pname)
        buttons = [
            [InlineKeyboardButton(text=f"📁 {p['title']}", callback_data=f"vk:setproj:{p['id']}")]
            for p in projects[:10]
        ]
        await message.answer(
            f"✅ Vikunja подключена! Проект по умолчанию: <b>{html.escape(pname or '—')}</b>\n"
            "Выберите другой проект при необходимости:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        )
        return

    if not cfg["base_url"] or not cfg["api_token"]:
        await message.answer(_setup_hint(cfg["base_url"]), parse_mode="HTML")
        return

    # /task projects
    if arg.lower() == "projects":
        await _send_projects_picker(message, cfg, vikunja)
        return

    # /task (as a reply to another message)
    if not arg and message.reply_to_message:
        replied = message.reply_to_message
        arg = (replied.text or replied.caption or "").strip()

    if not arg:
        await message.answer(
            "Использование:\n"
            "• <code>/task купить батарейки</code> — создать задачу\n"
            "• Ответьте <code>/task</code> на любое сообщение — создать задачу из него\n"
            "• /tasks — список открытых задач\n"
            "• <code>/task projects</code> — выбрать проект по умолчанию",
            parse_mode="HTML",
        )
        return

    await _create_and_confirm_task(message, user_id, cfg, repo, vikunja, arg)


async def _send_projects_picker(
    target_message: Message, cfg: dict, vikunja: VikunjaService,
) -> None:
    try:
        projects = await vikunja.list_projects(cfg["base_url"], cfg["api_token"])
    except Exception as exc:
        await target_message.answer(_vikunja_err_text(exc, cfg["base_url"]), parse_mode="HTML")
        return
    if not projects:
        await target_message.answer("В Vikunja нет проектов.")
        return
    buttons = []
    for p in projects[:12]:
        mark = " ✅" if int(p["id"]) == cfg["default_project_id"] else ""
        buttons.append([
            InlineKeyboardButton(
                text=f"📁 {p['title']}{mark}",
                callback_data=f"vk:setproj:{p['id']}",
            )
        ])
    await target_message.answer(
        "Выберите проект Vikunja по умолчанию:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


async def _create_and_confirm_task(
    target_message: Message,
    user_id: int,
    cfg: dict,
    repo: Repository,
    vikunja: VikunjaService,
    raw_text: str,
) -> None:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    title = lines[0][:140]
    description = "\n".join(lines[1:])[:2000] if len(lines) > 1 else ""
    try:
        pid, pname = await _ensure_project(user_id, cfg, repo, vikunja)
        task = await vikunja.create_task(cfg["base_url"], cfg["api_token"], pid, title, description)
    except Exception as exc:
        logger.exception("Failed to create Vikunja task")
        await target_message.answer(_vikunja_err_text(exc, cfg["base_url"]), parse_mode="HTML")
        return

    tid = int(task["id"])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Выполнено", callback_data=f"vk:done:{tid}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"vk:del:{tid}"),
    ]])
    await target_message.answer(
        f"📌 <b>Задача #{tid} создана</b> (<i>{html.escape(pname)}</i>):\n{html.escape(title)}",
        parse_mode="HTML",
        reply_markup=kb,
    )


# ── Forwarded message → 1-tap Vikunja task or AI chat ────

@router.message(
    F.forward_origin & F.text & ~F.text.startswith("/") & ~F.text.regexp(MAGNET_RE),
    VikunjaConfiguredFilter(),
)
async def handle_forwarded_for_vikunja(message: Message) -> None:
    while len(_PENDING_FWD) >= _MAX_PENDING_FWD:
        _PENDING_FWD.pop(next(iter(_PENDING_FWD)), None)
    tok = secrets.token_hex(4)
    _PENDING_FWD[tok] = (message.text or "").strip()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📌 В задачи Vikunja", callback_data=f"vk:fwd:{tok}"),
        InlineKeyboardButton(text="🤖 Разобрать с ИИ", callback_data=f"vk:ai:{tok}"),
    ]])
    await message.answer("Что сделать с пересланным сообщением?", reply_markup=kb)


@router.callback_query(F.data.startswith("vk:"))
async def cb_vikunja(
    callback: CallbackQuery,
    repo: Repository,
    config: Config,
    vikunja: VikunjaService,
    llm: LLMService,
) -> None:
    user_id = callback.from_user.id
    cfg = await _resolve_vikunja(user_id, repo, config)
    parts = callback.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if action == "refresh":
        try:
            text, kb = await _render_tasks(cfg, vikunja)
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            await callback.answer("Обновлено")
        except Exception as exc:
            await callback.answer(str(exc)[:100], show_alert=True)
        return

    if action == "projects":
        await callback.answer()
        await _send_projects_picker(callback.message, cfg, vikunja)
        return

    if action == "setproj" and arg.isdigit():
        pid = int(arg)
        try:
            projects = await vikunja.list_projects(cfg["base_url"], cfg["api_token"])
            pname = next((str(p["title"]) for p in projects if int(p["id"]) == pid), f"#{pid}")
            await repo.upsert_vikunja_settings(user_id, cfg["base_url"], cfg["api_token"], pid, pname)
            await callback.message.edit_text(f"✅ Проект Vikunja по умолчанию: <b>{html.escape(pname)}</b>", parse_mode="HTML")
            await callback.answer("Сохранено")
        except Exception as exc:
            await callback.answer(str(exc)[:100], show_alert=True)
        return

    if action == "done" and arg.isdigit():
        tid = int(arg)
        try:
            await vikunja.set_task_done(cfg["base_url"], cfg["api_token"], tid, done=True)
            await callback.answer(f"✅ Задача #{tid} выполнена")
            text, kb = await _render_tasks(cfg, vikunja)
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception as exc:
            await callback.answer(str(exc)[:100], show_alert=True)
        return

    if action == "del" and arg.isdigit():
        tid = int(arg)
        try:
            await vikunja.delete_task(cfg["base_url"], cfg["api_token"], tid)
            await callback.message.edit_text(f"🗑 Задача #{tid} удалена.")
            await callback.answer()
        except Exception as exc:
            await callback.answer(str(exc)[:100], show_alert=True)
        return

    if action == "fwd":
        text_val = _PENDING_FWD.pop(arg, None)
        if not text_val:
            await callback.answer("Сообщение устарело", show_alert=True)
            return
        await callback.answer("Создаю задачу…")
        await callback.message.delete()
        await _create_and_confirm_task(callback.message, user_id, cfg, repo, vikunja, text_val)
        return

    if action == "ai":
        limit_msg = await llm.check_limits(user_id)
        if limit_msg:
            await callback.answer(limit_msg[:200], show_alert=True)
            return
        text_val = _PENDING_FWD.pop(arg, None)
        if not text_val:
            await callback.answer("Сообщение устарело", show_alert=True)
            return
        await callback.answer("Обрабатываю…")
        typing = await callback.message.edit_text("⏳")
        on_chunk = make_stream_editor(typing)
        try:
            response = await llm.chat_stream(user_id, text_val, on_chunk)
            await _send_response(typing, callback.message, response)
        except Exception:
            logger.exception("Forwarded AI chat error")
            await typing.edit_text("Не удалось обработать сообщение.")
