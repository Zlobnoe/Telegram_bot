from __future__ import annotations

import html
import logging
import re
import secrets
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import Config
from bot.services.transmission import (
    DOWNLOAD_CATEGORIES,
    STATUS_LABELS,
    TransmissionService,
    category_label_for_dir,
    format_bytes,
)

logger = logging.getLogger(__name__)
router = Router()

MAGNET_RE = re.compile(r"(magnet:\?xt=urn:btih:[^\s]+)", re.IGNORECASE)

_PENDING_TORRENTS: dict[str, dict] = {}
_MAX_PENDING_TORRENTS = 30


def _is_admin(user_id: int, config: Config) -> bool:
    return config.admin_id is not None and user_id == config.admin_id


def _extract_magnet_name(magnet: str) -> str:
    try:
        qs = parse_qs(urlsplit(magnet).query)
        dn = qs.get("dn", [])
        if dn and dn[0].strip():
            return dn[0].strip()[:80]
    except Exception:
        pass
    return "Magnet-ссылка"


def _store_pending(kind: str, data: str | bytes, label: str) -> str:
    while len(_PENDING_TORRENTS) >= _MAX_PENDING_TORRENTS:
        _PENDING_TORRENTS.pop(next(iter(_PENDING_TORRENTS)), None)
    tok = secrets.token_hex(4)
    _PENDING_TORRENTS[tok] = {"kind": kind, "data": data, "label": label}
    return tok


def _category_picker_kb(prefix: str, cancel_cb: str, cancel_text: str = "❌ Отмена") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for key, (label, _) in DOWNLOAD_CATEGORIES.items():
        row.append(InlineKeyboardButton(text=label, callback_data=f"{prefix}:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=cancel_text, callback_data=cancel_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _progress_bar(pct: float, width: int = 8) -> str:
    filled = max(0, min(width, round(pct * width)))
    return "▓" * filled + "░" * (width - filled)


def _fmt_eta(eta: int) -> str:
    if eta is None or eta < 0:
        return ""
    if eta < 60:
        return f"{eta}с"
    if eta < 3600:
        return f"{eta // 60}м"
    return f"{eta // 3600}ч {(eta % 3600) // 60}м"


async def _render_torrents(tr: TransmissionService) -> tuple[str, InlineKeyboardMarkup]:
    torrents = await tr.list_torrents()
    free = await tr.get_free_space()
    free_str = f" · Свободно: {format_bytes(free)}" if free is not None else ""

    if not torrents:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="tr:refresh"),
        ]])
        return (
            f"🧲 <b>Transmission</b>{free_str}\n\n"
            "Закачек нет. Пришлите magnet-ссылку или .torrent файл.",
            kb,
        )

    lines = [f"🧲 <b>Transmission</b> ({len(torrents)}){free_str}\n"]
    buttons: list[list[InlineKeyboardButton]] = []

    for t in torrents[:10]:
        tid = t["id"]
        name = html.escape(str(t.get("name") or f"#{tid}")[:55])
        pct = float(t.get("percentDone") or 0.0)
        status_code = int(t.get("status") or 0)
        status_lbl = STATUS_LABELS.get(status_code, str(status_code))
        size = format_bytes(t.get("totalSize", 0))
        dl = int(t.get("rateDownload") or 0)
        eta = _fmt_eta(t.get("eta", -1))
        folder = category_label_for_dir(t.get("downloadDir"))

        speed_part = f" · ↓ {format_bytes(dl)}/s" if dl > 0 else ""
        eta_part = f" · ETA {eta}" if eta and pct < 1.0 else ""
        folder_part = f" · {html.escape(folder)}" if folder else ""
        lines.append(
            f"<b>#{tid}</b> {name}\n"
            f"  {_progress_bar(pct)} {pct * 100:.0f}% · {size} · {status_lbl}{speed_part}{eta_part}{folder_part}"
        )
        if t.get("errorString"):
            lines.append(f"  ⚠️ <code>{html.escape(str(t['errorString'])[:80])}</code>")

        is_paused = status_code == 0
        toggle_action = "start" if is_paused else "stop"
        toggle_label = f"▶️ #{tid}" if is_paused else f"⏸ #{tid}"
        buttons.append([
            InlineKeyboardButton(text=toggle_label, callback_data=f"tr:ctl:{tid}:{toggle_action}"),
            InlineKeyboardButton(text=f"📁 #{tid}", callback_data=f"tr:mvmenu:{tid}"),
            InlineKeyboardButton(text=f"🗑 #{tid}", callback_data=f"tr:ctl:{tid}:remove"),
        ])

    buttons.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="tr:refresh")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _prompt_folder_picker(message: Message, kind: str, data: str | bytes, label: str) -> None:
    tok = _store_pending(kind, data, label)
    kb = _category_picker_kb(f"tr:pick:{tok}", f"tr:pickcancel:{tok}")
    await message.answer(
        f"🧲 <b>Куда скачать?</b>\n<code>{html.escape(label)}</code>",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(Command("torrents", "tr"))
async def cmd_torrents(
    message: Message, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(message.from_user.id, config):
        return
    if transmission is None:
        await message.answer("Transmission не настроен (укажите TRANSMISSION_RPC_URL в .env).")
        return

    parts = (message.text or "").split(maxsplit=2)
    if len(parts) >= 3 and parts[1].lower() == "add":
        m = MAGNET_RE.search(parts[2])
        if m:
            magnet = m.group(1)
            await _prompt_folder_picker(message, "magnet", magnet, _extract_magnet_name(magnet))
            return

    try:
        text, kb = await _render_torrents(transmission)
        await message.answer(text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        logger.exception("Transmission list error")
        await message.answer(f"Ошибка Transmission: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")


@router.message(F.text & F.text.regexp(MAGNET_RE))
async def handle_magnet_message(
    message: Message, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(message.from_user.id, config) or transmission is None:
        return
    m = MAGNET_RE.search(message.text or "")
    if not m:
        return
    magnet = m.group(1)
    await _prompt_folder_picker(message, "magnet", magnet, _extract_magnet_name(magnet))


@router.message(F.document)
async def handle_torrent_document(
    message: Message, config: Config, transmission: TransmissionService | None = None,
) -> None:
    doc = message.document
    fname = (doc.file_name or "").lower()
    mime = (doc.mime_type or "").lower()
    if not (fname.endswith(".torrent") or mime == "application/x-bittorrent"):
        return
    if not _is_admin(message.from_user.id, config) or transmission is None:
        return

    try:
        buf = BytesIO()
        await message.bot.download(doc, destination=buf)
        raw_bytes = buf.getvalue()
    except Exception as exc:
        logger.exception("Failed to download .torrent file")
        await message.answer(f"Ошибка загрузки .torrent: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")
        return

    label = (doc.file_name or "Торрент")[:80]
    await _prompt_folder_picker(message, "bytes", raw_bytes, label)


@router.callback_query(F.data.startswith("tr:pickcancel:"))
async def cb_tr_pick_cancel(callback: CallbackQuery, config: Config) -> None:
    if not _is_admin(callback.from_user.id, config):
        await callback.answer("Недоступно", show_alert=True)
        return
    tok = callback.data.split(":", 2)[2]
    _PENDING_TORRENTS.pop(tok, None)
    await callback.message.edit_text("❌ Добавление торрента отменено.")
    await callback.answer()


@router.callback_query(F.data.startswith("tr:pick:"))
async def cb_tr_pick_folder(
    callback: CallbackQuery, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    parts = callback.data.split(":", 3)
    if len(parts) != 4:
        await callback.answer("Неверный запрос", show_alert=True)
        return
    _, _, tok, cat_key = parts
    cat = DOWNLOAD_CATEGORIES.get(cat_key)
    if cat is None:
        await callback.answer("Неизвестная папка", show_alert=True)
        return

    pending = _PENDING_TORRENTS.pop(tok, None)
    if pending is None:
        await callback.message.edit_text("⏳ Запрос устарел, отправьте торрент ещё раз.")
        await callback.answer()
        return

    cat_label, target_dir = cat
    try:
        if pending["kind"] == "magnet":
            res = await transmission.add_magnet(pending["data"], download_dir=target_dir)
        else:
            res = await transmission.add_torrent_bytes(pending["data"], download_dir=target_dir)
    except Exception as exc:
        logger.exception("Failed to add torrent to %s", target_dir)
        await callback.message.edit_text(
            f"Ошибка добавления в Transmission: <code>{html.escape(str(exc))}</code>",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    name = html.escape(str(res.get("name") or pending["label"] or "Торрент"))
    note = " (уже в списке)" if res.get("duplicate") else ""
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📊 Статус закачек", callback_data="tr:refresh"),
    ]])
    await callback.message.edit_text(
        f"🧲 <b>Добавлено в Transmission{note}:</b>\n"
        f"<code>{name}</code>\n"
        f"Папка: <b>{html.escape(cat_label)}</b> (<code>{html.escape(target_dir)}</code>)\n"
        "Пришлю уведомление, когда скачается.",
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer(f"Добавлено в {cat_label}")


@router.callback_query(F.data == "tr:refresh")
async def cb_tr_refresh(
    callback: CallbackQuery, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    try:
        text, kb = await _render_torrents(transmission)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("Обновлено")
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)


@router.callback_query(F.data.startswith("tr:mvmenu:"))
async def cb_tr_move_menu(
    callback: CallbackQuery, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    tid_str = callback.data.split(":", 2)[2]
    if not tid_str.isdigit():
        await callback.answer("Неверный ID", show_alert=True)
        return
    kb = _category_picker_kb(f"tr:mv:{tid_str}", "tr:refresh", cancel_text="◀️ Назад")
    await callback.message.edit_text(
        f"📁 <b>В какую папку перенести торрент #{tid_str}?</b>\n"
        "(файлы будут перемещены Transmission автоматически)",
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tr:mv:"))
async def cb_tr_move_exec(
    callback: CallbackQuery, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    parts = callback.data.split(":", 3)
    if len(parts) != 4 or not parts[2].isdigit():
        await callback.answer("Неверный запрос", show_alert=True)
        return
    tid = int(parts[2])
    cat = DOWNLOAD_CATEGORIES.get(parts[3])
    if cat is None:
        await callback.answer("Неизвестная папка", show_alert=True)
        return
    cat_label, target_dir = cat
    try:
        await transmission.move_torrent(tid, target_dir)
        text, kb = await _render_torrents(transmission)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer(f"📁 Перенесено в {cat_label}")
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)


@router.callback_query(F.data.startswith("tr:ctl:"))
async def cb_tr_control(
    callback: CallbackQuery, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await callback.answer("Неверная команда", show_alert=True)
        return
    tid = int(parts[2])
    action = parts[3]
    try:
        await transmission.control_torrent(tid, action)
        text, kb = await _render_torrents(transmission)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        labels = {"start": "▶️ Запущено", "stop": "⏸ На паузе", "remove": "🗑 Убрано из списка"}
        await callback.answer(labels.get(action, "Готово"))
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)
