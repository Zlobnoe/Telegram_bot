from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=3)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

# Max redirect hops to follow while re-validating each target (SSRF guard).
MAX_REDIRECTS = 5


def is_safe_url(url: str) -> bool:
    """Reject non-http(s) schemes and any host resolving to a private/internal IP.

    Guards against SSRF: an approved user could otherwise make the bot fetch
    cloud metadata (169.254.169.254), localhost services, or RFC1918 hosts.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False

    hostname = parsed.hostname

    # Block literal private/loopback IP addresses in the URL itself.
    try:
        ip = ipaddress.ip_address(hostname)
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
        return True
    except ValueError:
        pass  # not a literal IP address

    # Block well-known private hostname patterns without needing DNS.
    _h = hostname.lower()
    if _h == "localhost" or _h.endswith((".local", ".internal", ".localdomain")):
        return False

    try:
        infos = socket.getaddrinfo(hostname, parsed.port or 80, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        # DNS failed — likely a transient network/ISP issue, not a private host.
        # Allow through so the downstream request can fail with a proper error.
        logger.debug("DNS lookup failed for %s, allowing URL", hostname)
        return True

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


def _search_sync(query: str, max_results: int = 5) -> list[dict]:
    from duckduckgo_search import DDGS
    results = []
    with DDGS() as ddgs:
        for r in ddgs.text(query, max_results=max_results):
            results.append({
                "title": r.get("title", ""),
                "url": r.get("href", ""),
                "snippet": r.get("body", ""),
            })
    return results


async def web_search(query: str, max_results: int = 5) -> list[dict]:
    """Search the web using DuckDuckGo."""
    loop = asyncio.get_event_loop()
    try:
        results = await loop.run_in_executor(_executor, _search_sync, query, max_results)
        logger.info("Web search: query=%r, results=%d", query, len(results))
        return results
    except Exception:
        logger.exception("Web search error: %s", query)
        return []


async def fetch_page_text(url: str, max_chars: int = 3000) -> str:
    """Fetch a page and extract readable text."""
    try:
        # Follow redirects manually so every hop is re-validated against SSRF.
        async with httpx.AsyncClient(headers=HEADERS, timeout=10, follow_redirects=False) as client:
            current = url
            for _ in range(MAX_REDIRECTS + 1):
                if not is_safe_url(current):
                    logger.warning("Blocked fetch to non-public URL: %s", current)
                    return ""
                resp = await client.get(current)
                if resp.is_redirect and "location" in resp.headers:
                    current = urljoin(current, resp.headers["location"])
                    continue
                resp.raise_for_status()
                break
            else:
                logger.warning("Too many redirects fetching %s", url)
                return ""

        soup = BeautifulSoup(resp.text, "html.parser")

        # remove noise
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "iframe"]):
            tag.decompose()

        # try to find main content
        main = soup.find("main") or soup.find("article") or soup.find("div", {"role": "main"})
        if main:
            text = main.get_text(separator="\n", strip=True)
        else:
            text = soup.get_text(separator="\n", strip=True)

        # clean up whitespace
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        text = "\n".join(lines)

        return text[:max_chars]
    except Exception:
        logger.debug("Failed to fetch %s", url)
        return ""


async def search_and_fetch(query: str, max_results: int = 5, pages_to_fetch: int = 3) -> str:
    """Search the web AND fetch content from top pages."""
    results = await web_search(query, max_results)
    if not results:
        return "No search results found."

    # fetch top pages in parallel
    urls = [r["url"] for r in results[:pages_to_fetch]]
    page_tasks = [fetch_page_text(url) for url in urls]
    page_contents = await asyncio.gather(*page_tasks)

    # build rich context
    lines = []
    for i, r in enumerate(results):
        lines.append(f"### {i+1}. {r['title']}")
        lines.append(f"URL: {r['url']}")
        lines.append(f"Snippet: {r['snippet']}")

        # add page content if we fetched it
        if i < len(page_contents) and page_contents[i]:
            lines.append(f"Page content:\n{page_contents[i]}")

        lines.append("")

    return "\n".join(lines)


def format_search_results(results: list[dict]) -> str:
    """Format search results as text (snippets only, legacy)."""
    if not results:
        return "No search results found."
    lines = []
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. **{r['title']}**\n   {r['snippet']}\n   {r['url']}")
    return "\n\n".join(lines)
