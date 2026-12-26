from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from aiogram import Bot

from bot.services.search import safe_fetch_text
from bot.services.transmission import (
    TransmissionService,
    category_label_for_dir,
    format_bytes,
)

if TYPE_CHECKING:
    from bot.database.repository import Repository

logger = logging.getLogger(__name__)

ATOM_GLOBAL_URL = "https://feed.rutracker.cc/atom/f/0.atom"
ATOM_FORUM_URL = "https://feed.rutracker.cc/atom/f/{forum_id}.atom"
DISCOVERY_SERIES_FORUMS = (189, 2366, 842, 2359, 1102, 33, 921)

FEED_POLL_SECONDS = 900
PENDING_CHECK_SECONDS = 25

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_TOPIC_URL_RE = re.compile(
    r"rutracker\.[a-z]+/forum/viewtopic\.php\?[^#\s]*\bt=(\d+)",
    re.IGNORECASE,
)
_TOPIC_ID_ATTR_RE = re.compile(r"/t/(\d+)\b")
_BTIH_RE = re.compile(r"xt=urn:btih:([0-9A-Fa-f]{40})\b", re.IGNORECASE)
_FORUM_TERM_RE = re.compile(r"^f-(\d+)$", re.IGNORECASE)
_TORRENT_BYTES_TOPIC_RE = re.compile(
    rb"rutracker\.[a-z]+/forum/viewtopic\.php\?[^#\s\x00-\x1f]*\bt=(\d+)",
    re.IGNORECASE,
)


def extract_rutracker_topic_id(raw: str) -> int | None:
    """Extract numeric RuTracker topic_id from URL, 't=123456', or bare 5-9 digit ID."""
    text = (raw or "").strip()
    if not text:
        return None
    m = _TOPIC_URL_RE.search(text)
    if m:
        return int(m.group(1))
    m = re.match(r"^t=(\d{4,10})$", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    if re.fullmatch(r"\d{5,9}", text):
        return int(text)
    return None


def extract_topic_id_from_torrent_bytes(raw_bytes: bytes) -> int | None:
    """Extract RuTracker topic_id from raw .torrent file comment/publisher metadata."""
    if not raw_bytes:
        return None
    m = _TORRENT_BYTES_TOPIC_RE.search(raw_bytes)
    return int(m.group(1)) if m else None


def extract_btih(magnet: str) -> str | None:
    m = _BTIH_RE.search(magnet or "")
    return m.group(1).upper() if m else None


def parse_rutracker_atom(xml_text: str) -> dict[int, dict]:
    """Parse RuTracker Atom XML into {topic_id: entry_dict}."""
    if not xml_text or not xml_text.strip():
        return {}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning("Failed to parse RuTracker Atom XML: %s", exc)
        return {}

    entries: dict[int, dict] = {}
    for el in root.findall(f"{_ATOM_NS}entry"):
        title_el = el.find(f"{_ATOM_NS}title")
        raw_title = (title_el.text or "").strip() if title_el is not None else ""
        clean_title = re.sub(r"^\[Обновлено\]\s*", "", raw_title, flags=re.IGNORECASE).strip()

        topic_id: int | None = None
        magnet = ""
        for link_el in el.findall(f"{_ATOM_NS}link"):
            href = (link_el.get("href") or "").strip()
            rel = (link_el.get("rel") or "").strip().lower()
            if rel == "enclosure" or href.lower().startswith("magnet:"):
                if href.lower().startswith("magnet:"):
                    magnet = href
            else:
                tid = extract_rutracker_topic_id(href)
                if tid is not None:
                    topic_id = tid

        if topic_id is None:
            id_el = el.find(f"{_ATOM_NS}id")
            if id_el is not None and id_el.text:
                m_id = _TOPIC_ID_ATTR_RE.search(id_el.text)
                if m_id:
                    topic_id = int(m_id.group(1))

        info_hash = extract_btih(magnet)
        if topic_id is None or not info_hash:
            continue

        forum_id: int | None = None
        cat_el = el.find(f"{_ATOM_NS}category")
        if cat_el is not None:
            term = (cat_el.get("term") or "").strip()
            fm = _FORUM_TERM_RE.match(term)
            if fm:
                forum_id = int(fm.group(1))

        upd_el = el.find(f"{_ATOM_NS}updated")
        updated = (upd_el.text or "").strip() if upd_el is not None else ""

        entries[topic_id] = {
            "topic_id": topic_id,
            "info_hash": info_hash,
            "magnet": magnet,
            "raw_title": raw_title,
            "clean_title": clean_title or raw_title,
            "forum_id": forum_id,
            "updated": updated,
        }

    return entries


def compute_delta_plan(
    prev_files: list[dict],
    new_files: list[dict],
) -> tuple[list[dict], list[int]]:
    """Compare previous torrent files with new torrent files.

    Returns (added_files, unwanted_indices):
    - added_files: files whose (basename, length) were NOT present before.
    - unwanted_indices: indices of already-downloaded files whose root folder was
      renamed by the uploader (so Transmission won't re-download them into a new folder).
      Files that kept the exact same relative path stay wanted so Transmission
      reuses them on disk via local hash verification without downloading any bytes.
    """
    prev_exact = {
        (str(f.get("name") or ""), int(f.get("length") or 0))
        for f in prev_files
        if f.get("name")
    }
    prev_base = {
        (os.path.basename(str(f.get("name") or "")), int(f.get("length") or 0))
        for f in prev_files
        if f.get("name")
    }

    added_files: list[dict] = []
    unwanted_indices: list[int] = []

    for idx, nf in enumerate(new_files):
        path_str = str(nf.get("name") or "")
        base_str = os.path.basename(path_str)
        length = int(nf.get("length") or 0)
        if (base_str, length) not in prev_base:
            added_files.append({"name": base_str, "path": path_str, "length": length})
        elif (path_str, length) not in prev_exact:
            unwanted_indices.append(idx)

    # Never mark 100% of files unwanted
    if len(unwanted_indices) >= len(new_files):
        unwanted_indices = []

    return added_files, unwanted_indices


def _merge_file_records(existing: list[dict], extra: list[dict]) -> list[dict]:
    seen: dict[tuple[str, int], dict] = {}
    for item in existing:
        name = str(item.get("name") or "")
        length = int(item.get("length") or 0)
        if name:
            seen[(name, length)] = {"name": name, "length": length}
    for item in extra:
        name = str(item.get("name") or "")
        length = int(item.get("length") or 0)
        if name:
            seen[(name, length)] = {"name": name, "length": length}
    return list(seen.values())


def _snapshot_completed_files(torrent: dict) -> list[dict]:
    files = torrent.get("files") or []
    stats = torrent.get("fileStats") or []
    pct = float(torrent.get("percentDone") or 0.0)
    out: list[dict] = []
    for idx, f in enumerate(files):
        name = str(f.get("name") or "")
        length = int(f.get("length") or 0)
        if not name or length <= 0:
            continue
        completed = int(f.get("bytesCompleted") or 0)
        if idx < len(stats) and isinstance(stats[idx], dict):
            completed = max(completed, int(stats[idx].get("bytesCompleted") or 0))
        if pct >= 0.99 or completed >= length:
            out.append({"name": name, "length": length})
    return out


class RuTrackerWatchService:
    """Monitors watched RuTracker topics via official Atom feeds and triggers delta downloads."""

    def __init__(
        self,
        repo: "Repository",
        transmission: TransmissionService | None,
        bot: Bot | None = None,
        admin_id: int | None = None,
    ) -> None:
        self._repo = repo
        self._transmission = transmission
        self._bot = bot
        self._admin_id = admin_id
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._transmission is not None:
            self._task = asyncio.create_task(self._loop())
            logger.info("RuTracker watch monitor started (poll=%ds)", FEED_POLL_SECONDS)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def fetch_atom_feed(self, url: str) -> dict[int, dict]:
        try:
            xml_text = await safe_fetch_text(url, timeout=15.0, max_bytes=2 * 1024 * 1024)
        except Exception as exc:
            logger.warning("Failed to fetch RuTracker Atom feed %s: %s", url, exc)
            return {}
        return parse_rutracker_atom(xml_text)

    async def discover_topic_entry(self, topic_id: int) -> dict | None:
        """Look up topic_id in global + common TV series Atom feeds (best-effort)."""
        urls = [ATOM_GLOBAL_URL] + [
            ATOM_FORUM_URL.format(forum_id=fid) for fid in DISCOVERY_SERIES_FORUMS
        ]
        results = await asyncio.gather(
            *(self.fetch_atom_feed(u) for u in urls),
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, dict) and topic_id in res:
                return res[topic_id]
        return None

    async def check_feeds_once(self) -> list[dict]:
        """Check Atom feeds for updates to watched topics and enqueue delta downloads."""
        if self._transmission is None:
            return []

        watches = await self._repo.list_torrent_watches()
        if not watches:
            return []

        feed_urls: set[str] = {ATOM_GLOBAL_URL}
        needs_discovery = False
        for w in watches:
            if w.get("forum_id"):
                feed_urls.add(ATOM_FORUM_URL.format(forum_id=int(w["forum_id"])))
            elif not w.get("last_info_hash"):
                needs_discovery = True

        if needs_discovery:
            for fid in DISCOVERY_SERIES_FORUMS:
                feed_urls.add(ATOM_FORUM_URL.format(forum_id=fid))

        fetched = await asyncio.gather(
            *(self.fetch_atom_feed(u) for u in sorted(feed_urls)),
            return_exceptions=True,
        )
        entries: dict[int, dict] = {}
        for res in fetched:
            if isinstance(res, dict):
                entries.update(res)

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        triggered: list[dict] = []

        for w in watches:
            tid = int(w["topic_id"])
            await self._repo.update_torrent_watch(tid, last_checked_at=now_iso)
            entry = entries.get(tid)
            if not entry:
                continue

            if entry.get("forum_id") and not w.get("forum_id"):
                await self._repo.update_torrent_watch(tid, forum_id=entry["forum_id"])

            new_hash = entry["info_hash"].upper()
            last_hash = (w.get("last_info_hash") or "").upper()
            pending_hash = (w.get("pending_hash") or "").upper()

            if new_hash == last_hash or new_hash == pending_hash:
                continue

            try:
                await self._apply_topic_update(w, entry)
                triggered.append({"topic_id": tid, "title": entry["raw_title"], "info_hash": new_hash})
            except Exception:
                logger.exception("Failed to apply RuTracker update for topic %d", tid)

        return triggered

    async def _apply_topic_update(self, watch: dict, entry: dict) -> None:
        assert self._transmission is not None
        prev_files: list[dict] = []
        try:
            prev_files = json.loads(watch.get("known_files_json") or "[]")
        except json.JSONDecodeError:
            prev_files = []

        download_dir = watch.get("download_dir") or "/downloads/series"
        old_t = None
        if watch.get("last_info_hash"):
            old_t = await self._transmission.get_torrent_details(watch["last_info_hash"].lower())
        if old_t is None and watch.get("torrent_id"):
            old_t = await self._transmission.get_torrent_details(int(watch["torrent_id"]))

        if old_t is not None:
            download_dir = old_t.get("downloadDir") or download_dir
            completed_old = _snapshot_completed_files(old_t)
            prev_files = _merge_file_records(prev_files, completed_old)
            await self._transmission.remove_torrent_keep_data(old_t["id"])

        new_hash = entry["info_hash"].upper()
        self._transmission.suppress_completion_for_hash(new_hash)
        added = await self._transmission.add_magnet(entry["magnet"], download_dir=download_dir)

        await self._repo.update_torrent_watch(
            int(watch["topic_id"]),
            forum_id=entry.get("forum_id") or watch.get("forum_id"),
            title=watch.get("title") or entry["clean_title"],
            download_dir=download_dir,
            last_info_hash=new_hash,
            torrent_id=added.get("id"),
            known_files_json=json.dumps(prev_files, ensure_ascii=False),
            pending_hash=new_hash,
            pending_new_files=None,
            pending_release=entry["raw_title"],
        )
        logger.info(
            "RuTracker topic %d updated -> enqueued magnet %s into %s",
            watch["topic_id"], new_hash[:10], download_dir,
        )

    async def check_pending_downloads_once(self) -> list[dict]:
        """Track active episode updates: apply files-unwanted delta once metadata arrives & notify on finish."""
        if self._transmission is None:
            return []

        watches = await self._repo.list_torrent_watches()
        finished: list[dict] = []

        for w in watches:
            pending_hash = (w.get("pending_hash") or "").strip().upper()
            if not pending_hash:
                continue

            self._transmission.suppress_completion_for_hash(pending_hash)
            try:
                cur = await self._transmission.get_torrent_details(pending_hash.lower())
            except Exception as exc:
                logger.debug("Pending torrent lookup skipped for %s: %s", pending_hash[:10], exc)
                continue
            if cur is None:
                continue

            cur_files = cur.get("files") or []
            if not cur_files:
                continue  # still fetching magnet metadata (ut_metadata)

            try:
                prev_files = json.loads(w.get("known_files_json") or "[]")
            except json.JSONDecodeError:
                prev_files = []

            pending_new_raw = w.get("pending_new_files")
            if pending_new_raw is None:
                if prev_files:
                    added_files, unwanted_idx = compute_delta_plan(prev_files, cur_files)
                    if unwanted_idx:
                        await self._transmission.set_files_unwanted(cur["id"], unwanted_idx)
                        logger.info(
                            "RuTracker topic %d: skipped %d already-downloaded files after folder rename",
                            w["topic_id"], len(unwanted_idx),
                        )
                else:
                    added_files = [
                        {"name": os.path.basename(str(f.get("name") or "")), "length": int(f.get("length") or 0)}
                        for f in cur_files
                    ]
                pending_new_raw = json.dumps(added_files, ensure_ascii=False)
                await self._repo.update_torrent_watch(
                    int(w["topic_id"]),
                    torrent_id=cur["id"],
                    pending_new_files=pending_new_raw,
                )

            size_target = int(cur.get("sizeWhenDone") or cur.get("totalSize") or 0)
            left = int(cur.get("leftUntilDone") or 0)
            status = int(cur.get("status") or 0)

            if size_target > 0 and left == 0 and status not in (1, 2):
                try:
                    added_files = json.loads(pending_new_raw or "[]")
                except json.JSONDecodeError:
                    added_files = []

                merged_known = _merge_file_records(prev_files, _snapshot_completed_files(cur))
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                await self._repo.update_torrent_watch(
                    int(w["topic_id"]),
                    torrent_id=cur["id"],
                    known_files_json=json.dumps(merged_known, ensure_ascii=False),
                    pending_hash=None,
                    pending_new_files=None,
                    pending_release=None,
                    last_updated_at=now_iso,
                )

                finished.append({
                    "topic_id": w["topic_id"],
                    "title": w.get("title") or cur.get("name") or f"Тема #{w['topic_id']}",
                    "added_files": added_files,
                    "release": w.get("pending_release") or "",
                    "download_dir": cur.get("downloadDir") or w.get("download_dir") or "",
                })
                await self._notify_episode_ready(finished[-1], size_target)

        return finished

    async def _notify_episode_ready(self, info: dict, fallback_size: int) -> None:
        if not self._bot or not self._admin_id:
            return
        series_title = html.escape(str(info["title"])[:100])
        added_files: list[dict] = info.get("added_files") or []
        if added_files:
            parts = [
                f"<code>{html.escape(str(f['name'])[:80])}</code> ({format_bytes(f.get('length', 0))})"
                for f in added_files[:5]
            ]
            if len(added_files) > 5:
                parts.append(f"… и ещё {len(added_files) - 5}")
            files_line = "\n".join(f"• {p}" for p in parts)
        else:
            files_line = f"• Обновлённые файлы ({format_bytes(fallback_size)})"

        release = str(info.get("release") or "").strip()
        release_line = f"\n📦 <i>{html.escape(release[:160])}</i>" if release else ""
        folder = category_label_for_dir(info.get("download_dir"))
        folder_part = f" ({html.escape(folder)})" if folder else ""

        text = (
            "🍿 <b>Вышла и уже скачалась новая серия!</b>\n\n"
            f"📺 <b>{series_title}</b>\n"
            f"🆕 Докачано:\n{files_line}"
            f"{release_line}\n"
            f"📁 Уже в Plex{folder_part} — приходи смотреть!"
        )
        try:
            await self._bot.send_message(self._admin_id, text, parse_mode="HTML")
        except Exception:
            logger.exception("Failed to send RuTracker episode notification")

    async def _loop(self) -> None:
        await asyncio.sleep(10)
        elapsed_since_feed = FEED_POLL_SECONDS
        while True:
            try:
                await self.check_pending_downloads_once()
                if elapsed_since_feed >= FEED_POLL_SECONDS:
                    await self.check_feeds_once()
                    elapsed_since_feed = 0
            except Exception:
                logger.exception("RuTracker watch loop error")
            await asyncio.sleep(PENDING_CHECK_SECONDS)
            elapsed_since_feed += PENDING_CHECK_SECONDS
