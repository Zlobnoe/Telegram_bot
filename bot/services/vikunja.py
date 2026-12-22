from __future__ import annotations

import logging
from typing import Any

from bot.services.http import get_http_client

logger = logging.getLogger(__name__)


class VikunjaService:
    """Async Vikunja REST API v1 client."""

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def _url(self, base_url: str, path: str) -> str:
        return f"{base_url.rstrip('/')}{path}"

    async def list_projects(self, base_url: str, token: str) -> list[dict[str, Any]]:
        client = get_http_client()
        resp = await client.get(
            self._url(base_url, "/api/v1/projects"),
            headers=self._headers(token),
            timeout=10.0,
        )
        resp.raise_for_status()
        projects = resp.json() or []
        return [p for p in projects if int(p.get("id", 0)) > 0]

    async def list_open_tasks(
        self, base_url: str, token: str, project_id: int = 0, limit: int = 15,
    ) -> list[dict[str, Any]]:
        client = get_http_client()
        path = (
            f"/api/v1/projects/{project_id}/tasks"
            if project_id > 0
            else "/api/v1/tasks/all"
        )
        resp = await client.get(
            self._url(base_url, path),
            params={"per_page": 50},
            headers=self._headers(token),
            timeout=10.0,
        )
        resp.raise_for_status()
        tasks = resp.json() or []
        open_tasks = [t for t in tasks if not t.get("done")]
        return open_tasks[:limit]

    async def create_task(
        self, base_url: str, token: str, project_id: int, title: str, description: str = "",
    ) -> dict[str, Any]:
        """Create a task in Vikunja (REST v1 uses PUT for creation)."""
        client = get_http_client()
        body: dict[str, Any] = {"title": title}
        if description:
            body["description"] = description
        resp = await client.put(
            self._url(base_url, f"/api/v1/projects/{project_id}/tasks"),
            json=body,
            headers=self._headers(token),
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def set_task_done(
        self, base_url: str, token: str, task_id: int, done: bool = True,
    ) -> dict[str, Any]:
        """Fetch task then POST with done=True so existing fields are preserved across versions."""
        client = get_http_client()
        url = self._url(base_url, f"/api/v1/tasks/{task_id}")
        get_resp = await client.get(url, headers=self._headers(token), timeout=10.0)
        get_resp.raise_for_status()
        task = get_resp.json()
        task["done"] = done
        post_resp = await client.post(url, json=task, headers=self._headers(token), timeout=10.0)
        post_resp.raise_for_status()
        return post_resp.json()

    async def delete_task(self, base_url: str, token: str, task_id: int) -> None:
        client = get_http_client()
        resp = await client.delete(
            self._url(base_url, f"/api/v1/tasks/{task_id}"),
            headers=self._headers(token),
            timeout=10.0,
        )
        resp.raise_for_status()
