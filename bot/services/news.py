from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import feedparser
from bs4 import BeautifulSoup

from bot.services.http import get_http_client
from bot.services.search import HEADERS, MAX_REDIRECTS, fetch_page_text, is_safe_url

if TYPE_CHECKING:
    from bot.database.repository import Repository
    from bot.services.llm import LLMService

logger = logging.getLogger(__name__)

MAX_ITEMS = 8

NEWS_PRESETS: dict[str, tuple[str, str]] = {
    "habr": ("Habr Лучшее", "https://habr.com/ru/rss/best/daily/?fl=ru"),
    "hn": ("Hacker News", "https://hnrss.org/frontpage?points=100"),
    "gh": ("GitHub Trending", "https://mshibanami.github.io/GitHubTrendingRSS/daily/all.xml"),
    "selfhosted": ("r/selfhosted", "https://www.reddit.com/r/selfhosted/.rss"),
    "localllama": ("r/LocalLLaMA", "https://www.reddit.com/r/LocalLLaMA/.rss"),
    "3dnews": ("3DNews", "https://3dnews.ru/news/rss/"),
    "vc": ("vc.ru", "https://vc.ru/rss/all"),
}

_TG_RE = re.compile(
    r"^(?:@|https?://(?:t\.me|telegram\.me)/(?:s/)?|t\.me/(?:s/)?)([A-Za-z][A-Za-z0-9_]{3,})$",
    re.IGNORECASE,
)
_REDDIT_RE = re.compile(
    r"^(?:/?r/|https?://(?:www\.|old\.)?reddit\.com/r/)([A-Za-z0-9_]{2,})/?(?:\.rss)?$",
    re.IGNORECASE,
)
_YT_CHANNEL_RE = re.compile(
    r"^https?://(?:www\.|m\.)?youtube\.com/channel/(UC[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_YT_HANDLE_RE = re.compile(
    r"^https?://(?:www\.|m\.)?youtube\.com/(@[A-Za-z0-9_.-]+|c/[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{4,}")
_STOP_WORDS = {
    "this", "that", "with", "from", "have", "your", "about", "what", "when", "where",
    "which", "their", "there", "will", "into", "more", "than", "over", "after",
    "если", "чтобы", "когда", "только", "через", "после", "перед", "можно", "нужно",
    "очень", "будет", "были", "было", "также", "более", "между", "этого", "этом",
}


async def _fetch_url_text(url: str, timeout: float = 12.0) -> str:
    """Fetch URL body via shared httpx client with SSRF-checked redirects."""
    client = get_http_client()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not is_safe_url(current):
            logger.warning("Blocked fetch to non-public URL: %s", current)
            return ""
        resp = await client.get(current, headers=HEADERS, timeout=timeout, follow_redirects=False)
        if resp.is_redirect and "location" in resp.headers:
            current = urljoin(current, resp.headers["location"])
            continue
        resp.raise_for_status()
        return resp.text
    logger.warning("Too many redirects fetching %s", url)
    return ""


async def resolve_news_source(raw: str) -> tuple[str, str]:
    """Resolve user-provided source (@channel, t.me/..., r/sub, YouTube, or RSS URL).

    Returns (normalized_url, suggested_name).
    """
    src = raw.strip()

    # Telegram public channel
    m = _TG_RE.match(src)
    if m:
        handle = m.group(1)
        return f"https://t.me/s/{handle}", f"@{handle}"

    # Reddit subreddit
    m = _REDDIT_RE.match(src)
    if m:
        sub = m.group(1)
        return f"https://www.reddit.com/r/{sub}/.rss", f"r/{sub}"

    # YouTube direct channel ID
    m = _YT_CHANNEL_RE.match(src)
    if m:
        cid = m.group(1)
        return f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", "YouTube"

    # YouTube @handle / c/name -> resolve channel_id from page HTML
    m = _YT_HANDLE_RE.match(src)
    if m:
        handle = m.group(1)
        try:
            page_html = await _fetch_url_text(src, timeout=12.0)
            cid_match = (
                re.search(r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]+)"', page_html)
                or re.search(r"channel_id=(UC[A-Za-z0-9_-]+)", page_html)
            )
            if cid_match:
                cid = cid_match.group(1)
                title_m = re.search(r"<title>([^<]+)</title>", page_html, re.IGNORECASE)
                name = (
                    title_m.group(1).replace(" - YouTube", "").strip()
                    if title_m else handle
                )
                return f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", name
        except Exception as exc:
            logger.warning("Failed to resolve YouTube handle %s: %s", src, exc)
        return src, handle

    return src, ""


def _strip_html(raw: str, max_chars: int = 500) -> str:
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


def _entry_published_at(entry) -> datetime:
    """Parse publication time from a feedparser entry; fall back to now."""
    for attr in ("published_parsed", "updated_parsed"):
        val = getattr(entry, attr, None)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)


def _parse_telegram_channel_html(raw_html: str, channel_url: str, cutoff: datetime) -> list[dict]:
    """Parse public Telegram channel web preview (https://t.me/s/<channel>)."""
    soup = BeautifulSoup(raw_html, "html.parser")
    items: list[dict] = []

    for wrap in soup.select(".tgme_widget_message_wrap, .tgme_widget_message"):
        msg = wrap if "tgme_widget_message" in (wrap.get("class") or []) else wrap.select_one(".tgme_widget_message")
        if msg is None:
            continue

        date_link = msg.select_one("a.tgme_widget_message_date")
        time_el = msg.select_one("time[datetime]")
        text_el = msg.select_one(".tgme_widget_message_text")
        if not date_link or not time_el or not text_el:
            continue

        href = (date_link.get("href") or "").strip()
        if not href:
            continue

        dt_raw = (time_el.get("datetime") or "").strip()
        try:
            pub = datetime.fromisoformat(dt_raw.replace("Z", "+00:00"))
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            else:
                pub = pub.astimezone(timezone.utc)
        except ValueError:
            pub = datetime.now(timezone.utc)

        if pub < cutoff:
            continue

        full_text = text_el.get_text(separator="\n", strip=True)
        full_text = re.sub(r"\n{3,}", "\n\n", full_text).strip()
        if len(full_text) < 15:
            continue

        first_line = full_text.splitlines()[0].strip()
        title = first_line[:110] + ("…" if len(first_line) > 110 else "")
        items.append({
            "title": title,
            "url": href,
            "published": pub,
            "summary": full_text[:1500],
        })

    # Deduplicate by URL (since outer/inner selectors may match)
    dedup: dict[str, dict] = {}
    for item in items:
        dedup[item["url"]] = item
    return list(dedup.values())


async def fetch_feed(url: str, hours: int = 24) -> list[dict]:
    """Fetch and parse one RSS/Atom feed or public Telegram channel."""
    if not is_safe_url(url):
        logger.warning("Blocked news fetch to non-public URL: %s", url)
        return []

    try:
        raw_text = await _fetch_url_text(url, timeout=12.0)
    except Exception as exc:
        logger.warning("Failed to fetch feed %s: %s", url, exc)
        return []

    if not raw_text:
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    if "t.me/s/" in url.lower():
        return _parse_telegram_channel_html(raw_text, url, cutoff)

    loop = asyncio.get_running_loop()
    try:
        parsed = await loop.run_in_executor(None, feedparser.parse, raw_text)
    except Exception as exc:
        logger.warning("Failed to parse feed %s: %s", url, exc)
        return []

    items = []
    for entry in parsed.entries:
        pub = _entry_published_at(entry)
        if pub < cutoff:
            continue
        link = (entry.get("link") or "").strip()
        title = (entry.get("title") or "").strip()
        if not link or not title:
            continue
        raw_summary = entry.get("summary") or entry.get("description") or ""
        summary = _strip_html(raw_summary, max_chars=500)
        items.append({
            "title": title,
            "url": link,
            "published": pub,
            "summary": summary,
        })
    return items


def _tokenize(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if w not in _STOP_WORDS}


def _score_article(
    item: dict,
    now: datetime,
    source_scores: dict[str, int],
    liked_words: Counter[str],
    disliked_words: Counter[str],
) -> float:
    age_hours = max(0.0, (now - item["published"]).total_seconds() / 3600.0)
    recency = max(0.0, 1.0 - (age_hours / 48.0))  # 0..1

    src_net = source_scores.get(item.get("source", ""), 0)
    # Gentle adjustment: a single dislike is -0.15, never bans the whole site
    src_bonus = max(-0.6, min(0.6, src_net * 0.15))

    tokens = _tokenize(f"{item.get('title', '')} {item.get('summary', '')[:200]}")
    like_hits = sum(1 for t in tokens if liked_words.get(t, 0) > 0)
    dislike_hits = sum(1 for t in tokens if disliked_words.get(t, 0) > 0)
    topic_score = min(1.5, like_hits * 0.35) - min(1.5, dislike_hits * 0.45)

    return recency + src_bonus + topic_score


async def get_news_for_user(
    user_id: int,
    repo: "Repository",
    max_items: int = MAX_ITEMS,
    hours: int = 24,
    mark_shown: bool = False,
) -> list[dict]:
    """Fetch, filter (seen + muted), rank by interests, and optionally persist shown items."""
    sources = await repo.list_news_sources(user_id)
    if not sources:
        return []

    shown_urls = await repo.get_shown_urls_last_24h(user_id)
    mutes = [m["keyword"].lower() for m in await repo.list_news_mutes(user_id)]
    source_scores = await repo.get_news_source_scores(user_id)
    liked_titles = await repo.get_recent_rated_news(user_id, liked=1, limit=30)
    disliked_titles = await repo.get_recent_rated_news(user_id, liked=0, limit=30)

    liked_words: Counter[str] = Counter()
    for t in liked_titles:
        liked_words.update(_tokenize(t))
    disliked_words: Counter[str] = Counter()
    for t in disliked_titles:
        disliked_words.update(_tokenize(t))

    tasks = [fetch_feed(s["url"], hours=hours) for s in sources]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    candidates: list[dict] = []
    seen_batch: set[str] = set()
    for source, result in zip(sources, results):
        if isinstance(result, BaseException):
            logger.warning("Feed error for %s: %s", source["url"], result)
            continue
        src_name = source["name"] or source["url"]
        for item in result:
            url = item["url"]
            if url in shown_urls or url in seen_batch:
                continue
            haystack = f"{item['title']} {item.get('summary', '')}".lower()
            if any(kw in haystack for kw in mutes):
                continue
            seen_batch.add(url)
            item["source"] = src_name
            candidates.append(item)

    if not candidates:
        return []

    now = datetime.now(timezone.utc)
    for item in candidates:
        item["_score"] = _score_article(item, now, source_scores, liked_words, disliked_words)

    candidates.sort(key=lambda x: (x["_score"], x["published"]), reverse=True)

    # Light source diversity: cap at 3 per source on first pass if multiple sources exist
    selected: list[dict] = []
    overflow: list[dict] = []
    per_source: Counter[str] = Counter()
    per_source_cap = 3 if len(sources) > 1 else max_items

    for item in candidates:
        if len(selected) >= max_items:
            break
        src = item["source"]
        if per_source[src] < per_source_cap:
            per_source[src] += 1
            selected.append(item)
        else:
            overflow.append(item)

    for item in overflow:
        if len(selected) >= max_items:
            break
        selected.append(item)

    if mark_shown:
        for item in selected:
            item["item_id"] = await repo.add_news_item(
                user_id,
                title=item["title"],
                url=item["url"],
                source=item["source"],
                summary=item.get("summary", ""),
            )

    return selected


def _safe_href(raw_url: str) -> str:
    if raw_url.startswith(("http://", "https://")):
        return html.escape(raw_url, quote=True)
    return "#"


async def build_ai_news_digest(
    articles: list[dict],
    llm: "LLMService | None",
    user_id: int,
) -> str:
    """Build a single-message HTML news digest with concise Russian AI summaries."""
    summaries_by_idx: dict[int, str] = {}

    if llm is not None and articles:
        payload_lines = []
        for idx, a in enumerate(articles, 1):
            snippet = (a.get("summary") or "")[:300].replace("\n", " ")
            payload_lines.append(
                f"{idx}. [{a.get('source', '')}] {a['title']}\n   Snippet: {snippet}"
            )
        system_prompt = (
            "Ты редактор персонального новостного дайджеста. "
            "Для каждой новости напиши 1–2 коротких содержательных предложения сути на русском языке "
            "(если новость на английском — переведи суть на русский). Не повторяй дословно заголовок, "
            "выделяй главное. Верни СТРОГО валидный JSON без пояснений: "
            '{"items": [{"index": 1, "tldr": "..."}]}'
        )
        user_prompt = "\n".join(payload_lines)
        try:
            raw = await llm.generate_ephemeral(
                system_prompt, user_prompt, user_id=user_id, max_tokens=1000,
            )
            cleaned = raw.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```\w*\n?", "", cleaned)
                cleaned = re.sub(r"\n?```$", "", cleaned)
            parsed = json.loads(cleaned)
            for entry in parsed.get("items", []):
                idx = int(entry.get("index", 0))
                tldr = str(entry.get("tldr") or "").strip()
                if idx and tldr:
                    summaries_by_idx[idx] = tldr[:240]
        except Exception as exc:
            logger.warning("AI news digest generation failed, falling back to snippets: %s", exc)

    lines = ["📰 <b>Дайджест новостей:</b>"]
    for idx, a in enumerate(articles, 1):
        title = html.escape(a["title"])
        source = html.escape(a.get("source", ""))
        href = _safe_href(a["url"])
        tldr = summaries_by_idx.get(idx)
        if not tldr:
            raw_snip = (a.get("summary") or "").replace("\n", " ").strip()
            if raw_snip and raw_snip.lower() != a["title"].lower():
                tldr = raw_snip[:160] + ("…" if len(raw_snip) > 160 else "")
        block = f'\n<b>{idx}. <a href="{href}">{title}</a></b> · <i>{source}</i>'
        if tldr:
            block += f"\n{html.escape(tldr)}"
        if sum(len(x) for x in lines) + len(block) > 3850:
            break
        lines.append(block)

    return "\n".join(lines)


async def summarize_news_item(item: dict, llm: "LLMService", user_id: int) -> str:
    """Fetch full article (or use stored post text) and return a Russian bullet TL;DR in HTML."""
    url = item.get("url", "")
    title = item.get("title", "")
    source = item.get("source", "")
    stored = (item.get("summary") or "").strip()

    content = ""
    if url and "t.me/" not in url.lower():
        content = await fetch_page_text(url, max_chars=9000)

    if len(content) < 150:
        content = stored or title

    system_prompt = (
        "Ты редактор, делающий выжимки статей. "
        "Напиши краткий и конкретный пересказ на русском языке в виде 4–6 буллетов (начинай каждый с '• '). "
        "Без воды, без Markdown-заголовков, только факты, цифры и выводы."
    )
    user_prompt = f"Заголовок: {title}\nИсточник: {source}\nURL: {url}\n\nТекст:\n{content}"

    summary_text = await llm.generate_ephemeral(
        system_prompt, user_prompt, user_id=user_id, max_tokens=700,
    )
    href = _safe_href(url)
    return (
        f'📝 <b><a href="{href}">{html.escape(title)}</a></b>\n'
        f"<i>{html.escape(source)}</i>\n\n"
        f"{html.escape(summary_text.strip()[:3200])}"
    )
