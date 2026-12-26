from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from bot.services.http import get_http_client

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=3)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

# Max redirect hops to follow while re-validating each target (SSRF guard).
MAX_REDIRECTS = 5

# Max HTTP response body bytes to read into memory (OOM / DoS guard).
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024

# FakeIP range commonly used by transparent VPN DNS (e.g. Clash/Sing-Box/MikroTik).
_VPN_FAKEIP_NET = ipaddress.ip_network("198.18.0.0/15")

_BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".localdomain",
    ".nip.io",
    ".sslip.io",
    ".xip.io",
)

_BINARY_CONTENT_PREFIXES = (
    "video/",
    "audio/",
    "image/",
    "application/octet-stream",
    "application/zip",
    "application/x-bittorrent",
    "application/pdf",
)


def is_safe_resolved_ip(ip_str: str) -> bool:
    """Validate a DNS-resolved IP address against SSRF while allowing VPN FakeIP (198.18.0.0/15)."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if isinstance(ip, ipaddress.IPv4Address) and ip in _VPN_FAKEIP_NET:
        return True

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return False
    return True


def is_safe_url(url: str) -> bool:
    """Reject non-http(s) schemes, literal private IPs, and known-private/rebinding hostnames."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False

    hostname = parsed.hostname

    # Block literal private/loopback/link-local IP addresses written directly in the URL.
    try:
        ip = ipaddress.ip_address(hostname)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
        return True
    except ValueError:
        pass  # not a literal IP — it's a hostname, proceed

    # Block well-known private and wildcard DNS-rebinding hostname patterns.
    _h = hostname.lower().rstrip(".")
    if _h == "localhost" or _h.endswith(_BLOCKED_HOST_SUFFIXES):
        return False

    return True


async def resolve_and_check_url(url: str) -> bool:
    """Validate URL syntactically AND resolve DNS to reject internal/private IPs."""
    if not is_safe_url(url):
        return False

    hostname = urlparse(url).hostname or ""
    try:
        ipaddress.ip_address(hostname)
        return True  # literal IP already verified by is_safe_url
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        logger.warning("DNS resolution failed for URL host: %s", hostname)
        return False

    if not infos:
        return False

    for info in infos:
        addr = info[4][0]
        if not is_safe_resolved_ip(addr):
            logger.warning("Blocked SSRF target %s resolved to non-public IP %s", hostname, addr)
            return False
    return True


async def safe_fetch_text(
    url: str,
    *,
    timeout: float = 10.0,
    max_bytes: int = MAX_HTTP_BODY_BYTES,
) -> str:
    """Stream-fetch text from URL with DNS SSRF validation per redirect and strict body size cap."""
    client = get_http_client()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not await resolve_and_check_url(current):
            logger.warning("Blocked fetch to non-public URL: %s", current)
            return ""
        async with client.stream(
            "GET", current, headers=HEADERS, timeout=timeout, follow_redirects=False,
        ) as resp:
            if resp.is_redirect and "location" in resp.headers:
                current = urljoin(current, resp.headers["location"])
                continue
            resp.raise_for_status()

            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ctype and any(ctype.startswith(p) for p in _BINARY_CONTENT_PREFIXES):
                logger.warning("Skipped binary content-type %s for %s", ctype, current)
                return ""

            cl_raw = resp.headers.get("content-length")
            if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_bytes:
                logger.warning("Skipped oversized response (%s bytes) for %s", cl_raw, current)
                return ""

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    logger.warning("Aborted response exceeding %d bytes for %s", max_bytes, current)
                    return ""
                chunks.append(chunk)

            encoding = resp.encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")

    logger.warning("Too many redirects fetching %s", url)
    return ""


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
    loop = asyncio.get_running_loop()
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
        raw_html = await safe_fetch_text(url, timeout=10.0, max_bytes=MAX_HTTP_BODY_BYTES)
        if not raw_html:
            return ""

        soup = BeautifulSoup(raw_html, "html.parser")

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
