from __future__ import annotations

import httpx

_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Return a shared reusable httpx.AsyncClient instance."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=25.0)
    return _client


async def close_http_client() -> None:
    """Close and clear the shared httpx.AsyncClient instance."""
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None
