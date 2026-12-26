from __future__ import annotations

import asyncio
import base64
import html
import logging
from typing import Any

import httpx
from aiogram import Bot

from bot.services.http import get_http_client

logger = logging.getLogger(__name__)

# Transmission torrent status codes
STATUS_LABELS = {
    0: "⏸ Пауза",
    1: "⏳ Проверка (очередь)",
    2: "🔍 Проверка",
    3: "⏳ В очереди",
    4: "⬇️ Скачивается",
    5: "⏳ Раздача (очередь)",
    6: "⬆️ Раздаётся",
}

# Plex library folders inside Transmission (/downloads -> /mnt/media/trnt -> Plex /trnt)
DOWNLOAD_CATEGORIES: dict[str, tuple[str, str]] = {
    "film": ("🎬 Фильмы", "/downloads/film"),
    "series": ("📺 Сериалы", "/downloads/series"),
    "mult_film": ("🧸 Мультфильмы", "/downloads/mult/film"),
    "mult_series": ("🧸 Мультсериалы", "/downloads/mult/series"),
    "anime_film": ("⛩ Аниме фильмы", "/downloads/anime/film"),
    "anime_series": ("⛩ Аниме сериалы", "/downloads/anime/series"),
    "adult": ("🔞 Adult", "/downloads/adult"),
    "other": ("📦 Прочее", "/downloads/"),
}


def category_label_for_dir(path: str | None) -> str:
    if not path:
        return ""
    norm = path.rstrip("/") or "/"
    for label, target in DOWNLOAD_CATEGORIES.values():
        if (target.rstrip("/") or "/") == norm:
            return label
    return path


def format_bytes(num: int | float) -> str:
    val = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} PB"


class TransmissionService:
    """Async Transmission JSON-RPC client with optional completion notifier."""

    POLL_INTERVAL = 30

    def __init__(
        self,
        rpc_url: str,
        user: str | None = None,
        password: str | None = None,
        bot: Bot | None = None,
        admin_id: int | None = None,
    ) -> None:
        self._rpc_url = rpc_url
        self._auth = httpx.BasicAuth(user, password or "") if user else None
        self._session_id: str = ""
        self._bot = bot
        self._admin_id = admin_id
        self._task: asyncio.Task | None = None
        self._known_done: dict[int, bool] = {}
        self._suppressed_hashes: set[str] = set()
        self._initialized = False

    def suppress_completion_for_hash(self, info_hash: str) -> None:
        h = (info_hash or "").strip().upper()
        if h:
            self._suppressed_hashes.add(h)

    async def _rpc(self, method: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"method": method}
        if arguments is not None:
            payload["arguments"] = arguments

        client = get_http_client()
        for _ in range(2):
            headers = {}
            if self._session_id:
                headers["X-Transmission-Session-Id"] = self._session_id
            resp = await client.post(
                self._rpc_url,
                json=payload,
                headers=headers,
                auth=self._auth,
                timeout=15.0,
            )
            if resp.status_code == 409:
                self._session_id = resp.headers.get("X-Transmission-Session-Id", "")
                continue
            resp.raise_for_status()
            data = resp.json()
            if data.get("result") != "success":
                raise RuntimeError(f"Transmission RPC error: {data.get('result')}")
            return data.get("arguments", {})
        raise RuntimeError("Transmission RPC failed after session-id retry")

    async def add_magnet(self, magnet: str, download_dir: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"filename": magnet}
        if download_dir:
            payload["download-dir"] = download_dir
        args = await self._rpc("torrent-add", payload)
        if "torrent-duplicate" in args:
            return {**args["torrent-duplicate"], "duplicate": True}
        return {**args.get("torrent-added", {}), "duplicate": False}

    async def add_torrent_bytes(
        self, raw_bytes: bytes, download_dir: str | None = None,
    ) -> dict[str, Any]:
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        payload: dict[str, Any] = {"metainfo": b64}
        if download_dir:
            payload["download-dir"] = download_dir
        args = await self._rpc("torrent-add", payload)
        if "torrent-duplicate" in args:
            return {**args["torrent-duplicate"], "duplicate": True}
        return {**args.get("torrent-added", {}), "duplicate": False}

    async def list_torrents(self) -> list[dict[str, Any]]:
        args = await self._rpc("torrent-get", {
            "fields": [
                "id", "name", "status", "percentDone", "rateDownload", "rateUpload",
                "eta", "totalSize", "sizeWhenDone", "leftUntilDone", "errorString",
                "isFinished", "downloadDir", "hashString", "comment",
            ]
        })
        torrents = args.get("torrents", [])
        # Show active downloads first, then newest IDs
        torrents.sort(key=lambda t: (t.get("percentDone", 0) >= 1.0, -(t.get("id", 0))))
        return torrents

    async def get_torrent_details(self, ident: int | str) -> dict[str, Any] | None:
        args = await self._rpc("torrent-get", {
            "ids": [ident],
            "fields": [
                "id", "name", "hashString", "status", "percentDone",
                "totalSize", "sizeWhenDone", "leftUntilDone", "downloadDir",
                "comment", "files", "fileStats",
            ],
        })
        torrents = args.get("torrents", [])
        return torrents[0] if torrents else None

    async def set_files_unwanted(self, ident: int | str, file_indices: list[int]) -> None:
        if not file_indices:
            return
        await self._rpc("torrent-set", {"ids": [ident], "files-unwanted": list(file_indices)})

    async def remove_torrent_keep_data(self, ident: int | str) -> None:
        await self._rpc("torrent-remove", {"ids": [ident], "delete-local-data": False})

    async def move_torrent(self, torrent_id: int, download_dir: str) -> None:
        await self._rpc(
            "torrent-set-location",
            {"ids": [torrent_id], "location": download_dir, "move": True},
        )

    async def control_torrent(self, torrent_id: int, action: str) -> None:
        if action == "start":
            await self._rpc("torrent-start", {"ids": [torrent_id]})
        elif action == "stop":
            await self._rpc("torrent-stop", {"ids": [torrent_id]})
        elif action == "remove":
            await self._rpc("torrent-remove", {"ids": [torrent_id], "delete-local-data": False})
        else:
            raise ValueError(f"Unknown action: {action}")

    async def get_free_space(self, path: str = "/downloads/") -> int | None:
        try:
            args = await self._rpc("free-space", {"path": path})
            return int(args.get("size-bytes")) if "size-bytes" in args else None
        except Exception:
            return None

    # ── background completion notifier ────────────────────

    def start(self) -> None:
        if self._bot and self._admin_id:
            self._task = asyncio.create_task(self._poll_loop())
            logger.info("Transmission monitor started (%s)", self._rpc_url)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def check_completions_once(self) -> list[dict[str, Any]]:
        """Check torrent states and return list of newly completed torrents."""
        torrents = await self.list_torrents()
        completed_now: list[dict[str, Any]] = []
        current_ids: set[int] = set()

        for t in torrents:
            tid = int(t["id"])
            current_ids.add(tid)
            total = int(t.get("sizeWhenDone") or t.get("totalSize") or 0)
            left = int(t.get("leftUntilDone") or 0)
            is_done = total > 0 and (left == 0 or float(t.get("percentDone") or 0) >= 1.0)
            info_hash = str(t.get("hashString") or "").upper()

            prev_done = self._known_done.get(tid)
            if self._initialized and prev_done is False and is_done:
                if info_hash and info_hash in self._suppressed_hashes:
                    self._suppressed_hashes.discard(info_hash)
                else:
                    completed_now.append(t)
            elif is_done and info_hash in self._suppressed_hashes:
                self._suppressed_hashes.discard(info_hash)
            self._known_done[tid] = is_done

        # Clean up removed torrents
        for stale_id in list(self._known_done):
            if stale_id not in current_ids:
                self._known_done.pop(stale_id, None)

        self._initialized = True
        return completed_now

    async def _poll_loop(self) -> None:
        while True:
            try:
                finished = await self.check_completions_once()
                for t in finished:
                    name = html.escape(str(t.get("name") or f"#{t.get('id')}"))
                    size = format_bytes(t.get("totalSize", 0))
                    folder = category_label_for_dir(t.get("downloadDir"))
                    folder_line = f"\nПапка: {html.escape(folder)}" if folder else ""
                    await self._bot.send_message(
                        self._admin_id,
                        f"🎬 <b>Загрузка завершена!</b>\n"
                        f"<code>{name}</code> ({size}){folder_line}\n"
                        f"Доступно на сервере / в Plex.",
                        parse_mode="HTML",
                    )
            except Exception as exc:
                logger.debug("Transmission poll skipped: %s", exc)
            await asyncio.sleep(self.POLL_INTERVAL)
