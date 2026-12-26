from __future__ import annotations

import html
import json
import logging
import re
import secrets
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import Config
from bot.database.repository import Repository
from bot.services.rutracker import (
    RuTrackerWatchService,
    extract_rutracker_topic_id,
    extract_topic_id_from_torrent_bytes,
)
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
RUTRACKER_URL_RE = re.compile(
    r"https?://(?:www\.)?rutracker\.[a-z]+/forum/viewtopic\.php\?[^\s]+",
    re.IGNORECASE,
)

_PENDING_TORRENTS: dict[str, dict] = {}
_MAX_PENDING_TORRENTS = 30
_MAX_TORRENT_FILE_BYTES = 2 * 1024 * 1024
_WAITING_WATCH_TORRENT: dict[int, int] = {}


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


def _store_pending(
    kind: str, data: str | bytes, label: str, topic_id: int | None = None,
) -> str:
    while len(_PENDING_TORRENTS) >= _MAX_PENDING_TORRENTS:
        _PENDING_TORRENTS.pop(next(iter(_PENDING_TORRENTS)), None)
    tok = secrets.token_hex(4)
    _PENDING_TORRENTS[tok] = {
        "kind": kind,
        "data": data,
        "label": label,
        "topic_id": topic_id,
    }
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


async def _render_torrents(
    tr: TransmissionService,
    watches: list[dict] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    torrents = await tr.list_torrents()
    free = await tr.get_free_space()
    free_str = f" · Свободно: {format_bytes(free)}" if free is not None else ""

    watched_hashes: dict[str, int] = {}
    watched_tids: dict[int, int] = {}
    for w in (watches or []):
        h = str(w.get("last_info_hash") or "").upper()
        if h:
            watched_hashes[h] = int(w["topic_id"])
        if w.get("torrent_id") is not None:
            watched_tids[int(w["torrent_id"])] = int(w["topic_id"])

    if not torrents:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="tr:refresh"),
            InlineKeyboardButton(text="🔔 Подписки", callback_data="tr:wlist"),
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
        size = format_bytes(t.get("sizeWhenDone") or t.get("totalSize", 0))
        dl = int(t.get("rateDownload") or 0)
        eta = _fmt_eta(t.get("eta", -1))
        folder = category_label_for_dir(t.get("downloadDir"))
        thash = str(t.get("hashString") or "").upper()
        watched_topic = watched_hashes.get(thash) or watched_tids.get(int(tid))

        speed_part = f" · ↓ {format_bytes(dl)}/s" if dl > 0 else ""
        eta_part = f" · ETA {eta}" if eta and pct < 1.0 else ""
        folder_part = f" · {html.escape(folder)}" if folder else ""
        watch_badge = " 🔔" if watched_topic else ""
        lines.append(
            f"<b>#{tid}</b> {name}{watch_badge}\n"
            f"  {_progress_bar(pct)} {pct * 100:.0f}% · {size} · {status_lbl}{speed_part}{eta_part}{folder_part}"
        )
        if t.get("errorString"):
            lines.append(f"  ⚠️ <code>{html.escape(str(t['errorString'])[:80])}</code>")

        is_paused = status_code == 0
        toggle_action = "start" if is_paused else "stop"
        toggle_label = f"▶️ #{tid}" if is_paused else f"⏸ #{tid}"
        watch_btn = (
            InlineKeyboardButton(text=f"🔕 #{tid}", callback_data=f"tr:wdel:{watched_topic}")
            if watched_topic
            else InlineKeyboardButton(text=f"🔔 #{tid}", callback_data=f"tr:wask:{tid}")
        )
        buttons.append([
            InlineKeyboardButton(text=toggle_label, callback_data=f"tr:ctl:{tid}:{toggle_action}"),
            InlineKeyboardButton(text=f"📁 #{tid}", callback_data=f"tr:mvmenu:{tid}"),
            watch_btn,
            InlineKeyboardButton(text=f"🗑 #{tid}", callback_data=f"tr:ctl:{tid}:remove"),
        ])

    buttons.append([
        InlineKeyboardButton(text="🔄 Обновить", callback_data="tr:refresh"),
        InlineKeyboardButton(text="🔔 Подписки", callback_data="tr:wlist"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _prompt_folder_picker(
    message: Message, kind: str, data: str | bytes, label: str, topic_id: int | None = None,
) -> None:
    tok = _store_pending(kind, data, label, topic_id=topic_id)
    kb = _category_picker_kb(f"tr:pick:{tok}", f"tr:pickcancel:{tok}")
    await message.answer(
        f"🧲 <b>Куда скачать?</b>\n<code>{html.escape(label)}</code>",
        parse_mode="HTML",
        reply_markup=kb,
    )


_WATCH_HELP_HTML = (
    "🔔 <b>Как подключить автодокачку новых серий (RuTracker)</b>\n\n"
    "<b>1. Самый простой способ (в 2 тапа) — через .torrent-файл:</b>\n"
    "• Скачай <code>.torrent</code> с RuTracker и отправь его в этот чат.\n"
    "• Выбери папку (например, 📺 Сериалы) — начнутся скачиваться вышедшие серии.\n"
    "• Под сообщением нажми <b>«🔔 Следить за новыми сериями (RuTracker)»</b> (номер темы бот берёт из файла сам).\n\n"
    "<b>2. Через magnet или для уже скачанного сериала:</b>\n"
    "• Если сериал новый — сначала скинь <code>magnet:</code> и выбери папку.\n"
    "• Затем отправь ссылку на тему <code>https://rutracker.org/forum/viewtopic.php?t=...</code> и нажми <b>«🔗 Привязать к #ID …»</b>.\n"
    "• Либо открой /torrents, нажми <code>🔔 #ID</code> напротив сериала и пришли ссылку на тему.\n\n"
    "<b>Как это работает дальше:</b>\n"
    "• Каждые 15 минут бот проверяет официальную Atom-ленту RuTracker (без логина и кук).\n"
    "• При выходе новой серии старая раздача убирается без удаления файлов, докачивается <b>только новая серия</b>, а старые не перекачиваются.\n"
    "• Уведомление «🍿 Вышла и уже скачалась новая серия!» приходит, когда файл уже готов к просмотру в Plex.\n\n"
    "<i>Команды: /watch — список подписок и ручная проверка, <code>/unwatch &lt;topic_id&gt;</code> — отключить.</i>"
)


async def _render_watches(repo: Repository) -> tuple[str, InlineKeyboardMarkup]:
    watches = await repo.list_torrent_watches()
    if not watches:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❓ Инструкция", callback_data="tr:whelp"),
            InlineKeyboardButton(text="📊 Закачки", callback_data="tr:refresh"),
        ]])
        return (
            "🔔 <b>Отслеживание сериалов (RuTracker)</b>\n\n"
            "Подписок пока нет.\n\n"
            "Как добавить:\n"
            "• Скиньте <code>.torrent</code> с RuTracker → выберите папку → нажмите <b>«🔔 Следить»</b>\n"
            "• Нажмите <code>🔔 #ID</code> в /torrents рядом со скачанным сериалом\n"
            "• Или пришлите ссылку <code>viewtopic.php?t=...</code> прямо в чат",
            kb,
        )

    lines = [f"🔔 <b>Отслеживаемые темы RuTracker ({len(watches)})</b>\n"]
    buttons: list[list[InlineKeyboardButton]] = []
    for w in watches:
        tid = int(w["topic_id"])
        title = html.escape(str(w.get("title") or f"Тема #{tid}")[:60])
        folder = category_label_for_dir(w.get("download_dir"))
        status = "⏳ докачивается новая серия…" if w.get("pending_hash") else "✅ слежу за обновлениями"
        forum_part = f" · f-{w['forum_id']}" if w.get("forum_id") else ""
        lines.append(
            f"• <b>{title}</b>\n"
            f"  <code>t={tid}</code>{forum_part} · {html.escape(folder)} · {status}"
        )
        buttons.append([
            InlineKeyboardButton(text=f"🔕 Отключить t={tid}", callback_data=f"tr:wdel:{tid}"),
        ])

    buttons.append([
        InlineKeyboardButton(text="🔄 Проверить сейчас", callback_data="tr:wcheck"),
        InlineKeyboardButton(text="❓ Инструкция", callback_data="tr:whelp"),
    ])
    buttons.append([
        InlineKeyboardButton(text="📊 Закачки", callback_data="tr:refresh"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _bind_watch_to_torrent(
    topic_id: int,
    torrent_id: int,
    user_id: int,
    repo: Repository,
    transmission: TransmissionService,
    rutracker: RuTrackerWatchService | None = None,
) -> dict:
    det = await transmission.get_torrent_details(torrent_id)
    if det is None:
        raise RuntimeError(f"Торрент #{torrent_id} не найден в Transmission")

    files = [
        {"name": str(f.get("name") or ""), "length": int(f.get("length") or 0)}
        for f in (det.get("files") or [])
        if f.get("name")
    ]
    entry = None
    if rutracker is not None:
        try:
            entry = await rutracker.discover_topic_entry(topic_id)
        except Exception:
            entry = None

    title = str(det.get("name") or (entry["clean_title"] if entry else f"Тема #{topic_id}"))
    download_dir = str(det.get("downloadDir") or "/downloads/series")
    info_hash = str(det.get("hashString") or "").upper()
    forum_id = entry.get("forum_id") if entry else None

    await repo.upsert_torrent_watch(
        user_id,
        topic_id,
        title=title,
        download_dir=download_dir,
        last_info_hash=info_hash,
        torrent_id=int(det["id"]),
        forum_id=forum_id,
        known_files_json=json.dumps(files, ensure_ascii=False),
    )
    return {
        "topic_id": topic_id,
        "title": title,
        "download_dir": download_dir,
        "files_count": len(files),
        "forum_id": forum_id,
    }


async def _prompt_watch_bind(
    message: Message,
    topic_id: int,
    transmission: TransmissionService,
) -> None:
    try:
        torrents = await transmission.list_torrents()
    except Exception:
        torrents = []

    rows: list[list[InlineKeyboardButton]] = []
    for t in torrents[:8]:
        tid = int(t["id"])
        label = str(t.get("name") or f"#{tid}")[:34]
        rows.append([
            InlineKeyboardButton(
                text=f"🔗 Привязать к #{tid} {label}",
                callback_data=f"tr:wbind:{topic_id}:{tid}",
            )
        ])

    rows.append([
        InlineKeyboardButton(text="📺 Новая в Сериалы", callback_data=f"tr:wnew:{topic_id}:series"),
        InlineKeyboardButton(text="⛩ Аниме сериалы", callback_data=f"tr:wnew:{topic_id}:anime_series"),
    ])
    rows.append([
        InlineKeyboardButton(text="🧸 Мультсериалы", callback_data=f"tr:wnew:{topic_id}:mult_series"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="tr:wcancel"),
    ])

    await message.answer(
        f"🔔 <b>Отслеживание RuTracker</b> (<code>t={topic_id}</code>)\n\n"
        "Если сериал уже скачан в Transmission — привяжите его кнопкой ниже, "
        "тогда при выходе новой серии докачается только она. "
        "Или выберите папку для новой подписки:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.message(Command("torrents", "tr"))
async def cmd_torrents(
    message: Message,
    config: Config,
    repo: Repository,
    transmission: TransmissionService | None = None,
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
        watches = await repo.list_torrent_watches()
        text, kb = await _render_torrents(transmission, watches=watches)
        await message.answer(text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        logger.exception("Transmission list error")
        await message.answer(f"Ошибка Transmission: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")


@router.message(Command("watch", "watches"))
async def cmd_watch(
    message: Message,
    config: Config,
    repo: Repository,
    transmission: TransmissionService | None = None,
    rutracker: RuTrackerWatchService | None = None,
) -> None:
    if not _is_admin(message.from_user.id, config):
        return
    if transmission is None:
        await message.answer("Transmission не настроен (укажите TRANSMISSION_RPC_URL в .env).")
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        text, kb = await _render_watches(repo)
        await message.answer(text, parse_mode="HTML", reply_markup=kb)
        return

    if parts[1].lower() in ("help", "?", "инструкция"):
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔔 К подпискам", callback_data="tr:wlist"),
            InlineKeyboardButton(text="📊 Закачки", callback_data="tr:refresh"),
        ]])
        await message.answer(_WATCH_HELP_HTML, parse_mode="HTML", reply_markup=kb)
        return

    topic_id = extract_rutracker_topic_id(parts[1])
    if topic_id is None:
        await message.answer(
            "Укажите ссылку на тему RuTracker вида:\n"
            "<code>/watch https://rutracker.org/forum/viewtopic.php?t=1234567</code>\n"
            "или с ID уже скачанной закачки: <code>/watch &lt;ссылка&gt; 12</code>",
            parse_mode="HTML",
        )
        return

    if len(parts) >= 3:
        tid_raw = parts[2].lstrip("#")
        if tid_raw.isdigit():
            try:
                info = await _bind_watch_to_torrent(
                    topic_id, int(tid_raw), message.from_user.id, repo, transmission, rutracker,
                )
                folder = category_label_for_dir(info["download_dir"])
                await message.answer(
                    f"🔔 <b>Подписка активирована!</b>\n"
                    f"📺 <b>{html.escape(info['title'])}</b>\n"
                    f"Тема: <code>t={topic_id}</code> · Файлов уже на диске: {info['files_count']}\n"
                    f"Папка: {html.escape(folder)}\n\n"
                    "Как только выйдет новая серия — докачаю только её и напишу, когда можно смотреть.",
                    parse_mode="HTML",
                )
                return
            except Exception as exc:
                await message.answer(f"Ошибка привязки: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")
                return

    await _prompt_watch_bind(message, topic_id, transmission)


@router.message(Command("unwatch"))
async def cmd_unwatch(message: Message, config: Config, repo: Repository) -> None:
    if not _is_admin(message.from_user.id, config):
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Использование: <code>/unwatch &lt;topic_id или ссылка&gt;</code>", parse_mode="HTML")
        return
    tid = extract_rutracker_topic_id(parts[1])
    if tid is None and parts[1].isdigit():
        tid = int(parts[1])
    if tid is None:
        await message.answer("Некорректный ID темы.")
        return
    ok = await repo.delete_torrent_watch(tid)
    if ok:
        await message.answer(f"🔕 Отслеживание темы <code>t={tid}</code> отключено.", parse_mode="HTML")
    else:
        await message.answer(f"Подписка <code>{tid}</code> не найдена.", parse_mode="HTML")


@router.message(F.text & F.text.regexp(RUTRACKER_URL_RE))
async def handle_rutracker_url(
    message: Message,
    config: Config,
    repo: Repository,
    transmission: TransmissionService | None = None,
    rutracker: RuTrackerWatchService | None = None,
) -> None:
    if not _is_admin(message.from_user.id, config) or transmission is None:
        return
    topic_id = extract_rutracker_topic_id(message.text or "")
    if topic_id is None:
        await message.answer(
            "Нужна ссылка на тему RuTracker с параметром <code>t=...</code> "
            "(например, <code>https://rutracker.org/forum/viewtopic.php?t=1234567</code>).",
            parse_mode="HTML",
        )
        return

    waiting_tid = _WAITING_WATCH_TORRENT.pop(message.from_user.id, None)
    if waiting_tid is not None:
        try:
            info = await _bind_watch_to_torrent(
                topic_id, waiting_tid, message.from_user.id, repo, transmission, rutracker,
            )
            folder = category_label_for_dir(info["download_dir"])
            await message.answer(
                f"🔔 <b>Подписка активирована!</b>\n"
                f"📺 <b>{html.escape(info['title'])}</b>\n"
                f"Тема: <code>t={topic_id}</code> · Файлов уже на диске: {info['files_count']}\n"
                f"Папка: {html.escape(folder)}\n\n"
                "Как только выйдет новая серия — докачаю только её и напишу, когда будет готово в Plex.",
                parse_mode="HTML",
            )
        except Exception as exc:
            await message.answer(f"Ошибка привязки: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")
        return

    await _prompt_watch_bind(message, topic_id, transmission)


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

    if doc.file_size and doc.file_size > _MAX_TORRENT_FILE_BYTES:
        await message.answer("Файл .torrent слишком большой (макс. 2 МБ).")
        return

    try:
        buf = BytesIO()
        await message.bot.download(doc, destination=buf)
        raw_bytes = buf.getvalue()
    except Exception as exc:
        logger.exception("Failed to download .torrent file")
        await message.answer(f"Ошибка загрузки .torrent: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")
        return

    if len(raw_bytes) > _MAX_TORRENT_FILE_BYTES:
        await message.answer("Файл .torrent слишком большой (макс. 2 МБ).")
        return

    label = (doc.file_name or "Торрент")[:80]
    topic_id = extract_topic_id_from_torrent_bytes(raw_bytes)
    await _prompt_folder_picker(message, "bytes", raw_bytes, label, topic_id=topic_id)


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
    kb_rows: list[list[InlineKeyboardButton]] = []
    if pending.get("topic_id") and res.get("id"):
        kb_rows.append([
            InlineKeyboardButton(
                text="🔔 Следить за новыми сериями (RuTracker)",
                callback_data=f"tr:wbind:{pending['topic_id']}:{res['id']}",
            )
        ])
    kb_rows.append([InlineKeyboardButton(text="📊 Статус закачек", callback_data="tr:refresh")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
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
    callback: CallbackQuery,
    config: Config,
    repo: Repository | None = None,
    transmission: TransmissionService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    try:
        watches = await repo.list_torrent_watches() if repo is not None else None
        text, kb = await _render_torrents(transmission, watches=watches)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("Обновлено")
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)


@router.callback_query(F.data == "tr:wlist")
async def cb_tr_watch_list(callback: CallbackQuery, config: Config, repo: Repository) -> None:
    if not _is_admin(callback.from_user.id, config):
        await callback.answer("Недоступно", show_alert=True)
        return
    text, kb = await _render_watches(repo)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "tr:whelp")
async def cb_tr_watch_help(callback: CallbackQuery, config: Config) -> None:
    if not _is_admin(callback.from_user.id, config):
        await callback.answer("Недоступно", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="◀️ К подпискам", callback_data="tr:wlist"),
        InlineKeyboardButton(text="📊 Закачки", callback_data="tr:refresh"),
    ]])
    await callback.message.edit_text(_WATCH_HELP_HTML, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "tr:wcancel")
async def cb_tr_watch_cancel(callback: CallbackQuery, config: Config) -> None:
    if not _is_admin(callback.from_user.id, config):
        await callback.answer("Недоступно", show_alert=True)
        return
    _WAITING_WATCH_TORRENT.pop(callback.from_user.id, None)
    await callback.message.edit_text("❌ Отменено.")
    await callback.answer()


@router.callback_query(F.data == "tr:wcheck")
async def cb_tr_watch_check(
    callback: CallbackQuery,
    config: Config,
    repo: Repository,
    rutracker: RuTrackerWatchService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or rutracker is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    await callback.answer("🔄 Проверяю RuTracker…")
    triggered = await rutracker.check_feeds_once()
    finished = await rutracker.check_pending_downloads_once()
    text, kb = await _render_watches(repo)
    note = (
        f"\n\n✅ Проверка выполнена: найдено обновлений — {len(triggered)}, завершено — {len(finished)}."
    )
    try:
        await callback.message.edit_text(text + note, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass


@router.callback_query(F.data.startswith("tr:wask:"))
async def cb_tr_watch_ask(
    callback: CallbackQuery,
    config: Config,
    repo: Repository,
    transmission: TransmissionService | None = None,
    rutracker: RuTrackerWatchService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    tid_str = callback.data.split(":", 2)[2]
    if not tid_str.isdigit():
        await callback.answer("Неверный ID", show_alert=True)
        return
    tid = int(tid_str)
    try:
        det = await transmission.get_torrent_details(tid)
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)
        return
    if det is None:
        await callback.answer("Торрент не найден", show_alert=True)
        return

    # If .torrent already has RuTracker URL in comment, subscribe immediately in 1 tap!
    auto_topic = extract_rutracker_topic_id(str(det.get("comment") or ""))
    if auto_topic is not None:
        info = await _bind_watch_to_torrent(
            auto_topic, tid, callback.from_user.id, repo, transmission, rutracker,
        )
        await callback.answer(f"🔔 Подписка на t={auto_topic} включена!")
        watches = await repo.list_torrent_watches()
        text, kb = await _render_torrents(transmission, watches=watches)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        return

    _WAITING_WATCH_TORRENT[callback.from_user.id] = tid
    name = html.escape(str(det.get("name") or f"#{tid}")[:80])
    await callback.message.answer(
        f"🔔 Пришлите ссылку на тему RuTracker (<code>viewtopic.php?t=...</code>) "
        f"для привязки к <b>#{tid} {name}</b>.",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("tr:wbind:"))
async def cb_tr_watch_bind(
    callback: CallbackQuery,
    config: Config,
    repo: Repository,
    transmission: TransmissionService | None = None,
    rutracker: RuTrackerWatchService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config) or transmission is None:
        await callback.answer("Недоступно", show_alert=True)
        return
    parts = callback.data.split(":", 3)
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await callback.answer("Неверный запрос", show_alert=True)
        return
    topic_id = int(parts[2])
    tid = int(parts[3])
    try:
        info = await _bind_watch_to_torrent(
            topic_id, tid, callback.from_user.id, repo, transmission, rutracker,
        )
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)
        return

    folder = category_label_for_dir(info["download_dir"])
    await callback.message.edit_text(
        f"🔔 <b>Отслеживание включено!</b>\n"
        f"📺 <b>{html.escape(info['title'])}</b>\n"
        f"Тема: <code>t={topic_id}</code> · Файлов уже на диске: {info['files_count']}\n"
        f"Папка: {html.escape(folder)}\n\n"
        "Когда выйдет новая серия — докачаю только её и напишу, как только она окажется в Plex.",
        parse_mode="HTML",
    )
    await callback.answer("🔔 Подписка включена")


@router.callback_query(F.data.startswith("tr:wnew:"))
async def cb_tr_watch_new(
    callback: CallbackQuery,
    config: Config,
    repo: Repository,
    rutracker: RuTrackerWatchService | None = None,
) -> None:
    if not _is_admin(callback.from_user.id, config):
        await callback.answer("Недоступно", show_alert=True)
        return
    parts = callback.data.split(":", 3)
    if len(parts) != 4 or not parts[2].isdigit():
        await callback.answer("Неверный запрос", show_alert=True)
        return
    topic_id = int(parts[2])
    cat = DOWNLOAD_CATEGORIES.get(parts[3])
    if cat is None:
        await callback.answer("Неизвестная папка", show_alert=True)
        return
    cat_label, target_dir = cat

    entry = None
    if rutracker is not None:
        try:
            entry = await rutracker.discover_topic_entry(topic_id)
        except Exception:
            entry = None

    title = entry["clean_title"] if entry else f"Тема #{topic_id}"
    forum_id = entry.get("forum_id") if entry else None
    await repo.upsert_torrent_watch(
        callback.from_user.id,
        topic_id,
        title=title,
        download_dir=target_dir,
        forum_id=forum_id,
    )
    await callback.message.edit_text(
        f"🔔 <b>Подписка создана!</b>\n"
        f"📺 <b>{html.escape(title)}</b>\n"
        f"Тема: <code>t={topic_id}</code> · Папка: {html.escape(cat_label)}\n\n"
        "Как только тема обновится на RuTracker — скачаю обновление и пришлю уведомление.",
        parse_mode="HTML",
    )
    await callback.answer("🔔 Подписка создана")


@router.callback_query(F.data.startswith("tr:wdel:"))
async def cb_tr_watch_delete(
    callback: CallbackQuery,
    config: Config,
    repo: Repository,
) -> None:
    if not _is_admin(callback.from_user.id, config):
        await callback.answer("Недоступно", show_alert=True)
        return
    tid_str = callback.data.split(":", 2)[2]
    if not tid_str.isdigit():
        await callback.answer("Неверный ID", show_alert=True)
        return
    topic_id = int(tid_str)
    await repo.delete_torrent_watch(topic_id)
    text, kb = await _render_watches(repo)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer(f"🔕 Отключено t={topic_id}")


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
    callback: CallbackQuery,
    config: Config,
    repo: Repository | None = None,
    transmission: TransmissionService | None = None,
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
        watches = await repo.list_torrent_watches() if repo is not None else None
        text, kb = await _render_torrents(transmission, watches=watches)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer(f"📁 Перенесено в {cat_label}")
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)


@router.callback_query(F.data.startswith("tr:ctl:"))
async def cb_tr_control(
    callback: CallbackQuery,
    config: Config,
    repo: Repository | None = None,
    transmission: TransmissionService | None = None,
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
        watches = await repo.list_torrent_watches() if repo is not None else None
        text, kb = await _render_torrents(transmission, watches=watches)
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        labels = {"start": "▶️ Запущено", "stop": "⏸ На паузе", "remove": "🗑 Убрано из списка"}
        await callback.answer(labels.get(action, "Готово"))
    except Exception as exc:
        await callback.answer(f"Ошибка: {str(exc)[:100]}", show_alert=True)
