from __future__ import annotations

import html
import logging
import re
from io import BytesIO

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import Config
from bot.services.transmission import STATUS_LABELS, TransmissionService, format_bytes

logger = logging.getLogger(__name__)
router = Router()

MAGNET_RE = re.compile(r"(magnet:\?xt=urn:btih:[^\s]+)", re.IGNORECASE)


def _is_admin(user_id: int, config: Config) -> bool:
    return config.admin_id is not None and user_id == config.admin_id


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
        return f"🧲 <b>Transmission</b>{free_str}\n\nЗакачек нет. Пришлите magnet-ссылку или .torrent файл.", kb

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

        speed_part = f" · ↓ {format_bytes(dl)}/s" if dl > 0 else ""
        eta_part = f" · ETA {eta}" if eta and pct < 1.0 else ""
        lines.append(
            f"<b>#{tid}</b> {name}\n"
            f"  {_progress_bar(pct)} {pct * 100:.0f}% · {size} · {status_lbl}{speed_part}{eta_part}"
        )
        if t.get("errorString"):
            lines.append(f"  ⚠️ <code>{html.escape(str(t['errorString'])[:80])}</code>")

        is_paused = status_code == 0
        toggle_action = "start" if is_paused else "stop"
        toggle_label = f"▶️ #{tid}" if is_paused else f"⏸ #{tid}"
        buttons.append([
            InlineKeyboardButton(text=toggle_label, callback_data=f"tr:ctl:{tid}:{toggle_action}"),
            InlineKeyboardButton(text=f"🗑 Убрать #{tid}", callback_data=f"tr:ctl:{tid}:remove"),
        ])

    buttons.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="tr:refresh")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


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
            await _handle_magnet_add(message, transmission, m.group(1))
            return

    try:
        text, kb = await _render_torrents(transmission)
        await message.answer(text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        logger.exception("Transmission list error")
        await message.answer(f"Ошибка Transmission: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")


async def _handle_magnet_add(
    message: Message, transmission: TransmissionService, magnet: str,
) -> None:
    try:
        res = await transmission.add_magnet(magnet)
    except Exception as exc:
        logger.exception("Failed to add magnet")
        await message.answer(f"Ошибка добавления magnet: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")
        return

    name = html.escape(str(res.get("name") or "Торрент"))
    note = " (уже в списке)" if res.get("duplicate") else ""
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📊 Статус закачек", callback_data="tr:refresh"),
    ]])
    await message.answer(
        f"🧲 <b>Добавлено в Transmission{note}:</b>\n<code>{name}</code>\n"
        "Пришлю уведомление, когда скачается.",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(F.text & F.text.regexp(MAGNET_RE))
async def handle_magnet_message(
    message: Message, config: Config, transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(message.from_user.id, config) or transmission is None:
        return
    m = MAGNET_RE.search(message.text or "")
    if not m:
        return
    await _handle_magnet_add(message, transmission, m.group(1))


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
        res = await transmission.add_torrent_bytes(buf.getvalue())
    except Exception as exc:
        logger.exception("Failed to add .torrent file")
        await message.answer(f"Ошибка добавления .torrent: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")
        return

    name = html.escape(str(res.get("name") or doc.file_name or "Торрент"))
    note = " (уже в списке)" if res.get("duplicate") else ""
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📊 Статус закачек", callback_data="tr:refresh"),
    ]])
    await message.answer(
        f"🧲 <b>Торрент добавлен{note}:</b>\n<code>{name}</code>\n"
        "Пришлю уведомление, когда скачается.",
        parse_mode="HTML",
        reply_markup=kb,
    )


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
