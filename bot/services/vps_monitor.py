from __future__ import annotations

import asyncio
import html
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from aiogram import Bot

from bot.config import Config
from bot.database.repository import Repository

logger = logging.getLogger(__name__)

_warned_no_known_hosts = False


def get_ssh_known_hosts(config) -> str | None:
    """Return known_hosts file path if populated, otherwise warn once and fall back to None."""
    global _warned_no_known_hosts
    kh_path = getattr(config, "vps_known_hosts_path", None)
    if kh_path and os.path.isfile(kh_path) and os.path.getsize(kh_path) > 0:
        return kh_path
    if not _warned_no_known_hosts:
        logger.warning(
            "VPS known_hosts file not found or empty (%s) — SSH host key verification disabled",
            kh_path,
        )
        _warned_no_known_hosts = True
    return None

# One SSH session runs several lightweight commands
METRICS_CMD = r"""
{ head -n 1 /proc/stat; sleep 0.5; head -n 1 /proc/stat; } | awk 'NR==1{t1=$2+$3+$4+$5+$6+$7+$8;i1=$5} NR==2{t2=$2+$3+$4+$5+$6+$7+$8;i2=$5;dt=t2-t1;if(dt>0)printf "%.1f",100*(dt-(i2-i1))/dt;else printf "0.0"}'
echo ""
awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}END{printf "%.1f %d %d",100*(t-a)/t,(t-a)/1024,t/1024}' /proc/meminfo
echo ""
df / | awk 'NR==2{gsub(/%/,"");printf "%s %.4f %.4f",$5,$3/1048576,$2/1048576}'
echo ""
awk '{printf "%d",$1}' /proc/uptime
echo ""
cat /proc/loadavg
echo ""
docker ps -a --format "{{.Names}}|{{.Status}}|{{.Image}}" 2>/dev/null || echo "DOCKER_UNAVAILABLE"
""".strip()


def _parse_metrics(stdout: str) -> dict:
    lines = stdout.strip().splitlines()
    # expected order: cpu, mem (3 fields), disk (3 fields), uptime, loadavg, docker lines...
    cpu_pct = float(lines[0]) if len(lines) > 0 else None

    mem_parts = lines[1].split() if len(lines) > 1 else []
    mem_pct = float(mem_parts[0]) if mem_parts else None
    mem_used_mb = int(mem_parts[1]) if len(mem_parts) > 1 else None
    mem_total_mb = int(mem_parts[2]) if len(mem_parts) > 2 else None

    disk_parts = lines[2].split() if len(lines) > 2 else []
    disk_pct = float(disk_parts[0]) if disk_parts else None
    disk_used_gb = float(disk_parts[1]) if len(disk_parts) > 1 else None
    disk_total_gb = float(disk_parts[2]) if len(disk_parts) > 2 else None

    uptime_sec = int(lines[3]) if len(lines) > 3 else None

    load_parts = lines[4].split() if len(lines) > 4 else []
    load_1 = float(load_parts[0]) if load_parts else None
    load_5 = float(load_parts[1]) if len(load_parts) > 1 else None
    load_15 = float(load_parts[2]) if len(load_parts) > 2 else None

    containers_json = None
    if len(lines) > 5:
        docker_lines = lines[5:]
        if docker_lines and docker_lines[0] != "DOCKER_UNAVAILABLE":
            containers = []
            for dl in docker_lines:
                if not dl.strip():
                    continue
                parts = dl.split("|")
                if len(parts) >= 3:
                    containers.append({
                        "name": parts[0],
                        "status": parts[1],
                        "image": parts[2],
                    })
            containers_json = json.dumps(containers, ensure_ascii=False)

    return {
        "cpu_pct": cpu_pct,
        "mem_pct": mem_pct,
        "mem_used_mb": mem_used_mb,
        "mem_total_mb": mem_total_mb,
        "disk_pct": disk_pct,
        "disk_used_gb": disk_used_gb,
        "disk_total_gb": disk_total_gb,
        "uptime_sec": uptime_sec,
        "load_1": load_1,
        "load_5": load_5,
        "load_15": load_15,
        "containers_json": containers_json,
    }


class VpsMonitorService:
    """Background service that polls VPS servers via SSH and sends alerts."""

    ALERT_COOLDOWN = timedelta(hours=1)
    PRUNE_INTERVAL = timedelta(hours=6)

    def __init__(self, bot: Bot, repo: Repository, config: Config) -> None:
        self._bot = bot
        self._repo = repo
        self._config = config
        self._task: asyncio.Task | None = None
        self._last_alert: dict[str, datetime] = {}
        self._last_prune: datetime | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info("VPS monitor started, interval=%ds", self._config.vps_poll_interval)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _maybe_prune(self) -> None:
        now = datetime.now(timezone.utc)
        if self._last_prune is not None and now - self._last_prune < self.PRUNE_INTERVAL:
            return
        self._last_prune = now
        try:
            vps_del, news_del = await self._repo.prune_old_records(
                vps_days=self._config.vps_retention_days,
            )
            if vps_del or news_del:
                logger.info("Pruned old records: vps_metrics=%d, news_items=%d", vps_del, news_del)
        except Exception:
            logger.exception("Failed to prune old records")

    async def _loop(self) -> None:
        while True:
            try:
                await self._maybe_prune()
                servers = await self._repo.get_vps_servers()
                if servers:
                    results = await asyncio.gather(
                        *[self._poll_server(s) for s in servers],
                        return_exceptions=True,
                    )
                    for server, result in zip(servers, results):
                        alias = server["alias"]
                        if isinstance(result, Exception):
                            logger.warning("VPS poll failed for %s: %s", alias, result)
                            await self._maybe_alert(
                                alias,
                                f"🔴 Сервер <b>{html.escape(alias)}</b> недоступен!\n"
                                f"<code>{html.escape(str(result))}</code>",
                            )
                        else:
                            # Read previous metric BEFORE inserting the new one
                            prev = await self._repo.get_vps_latest_metric(server["id"])
                            await self._repo.add_vps_metric(server["id"], **result)
                            await self._check_thresholds(server, result)
                            await self._check_container_changes(server, result, prev)
            except Exception:
                logger.exception("VPS monitor loop error")

            await asyncio.sleep(self._config.vps_poll_interval)

    async def _poll_server(self, server: dict) -> dict:
        import asyncssh  # lazy import — optional dependency

        async with asyncssh.connect(
            server["host"],
            port=server["port"],
            username=server["user"],
            client_keys=[self._config.vps_ssh_key_path],
            known_hosts=get_ssh_known_hosts(self._config),
            connect_timeout=15,
        ) as conn:
            result = await conn.run(METRICS_CMD, check=True, timeout=30)
            return _parse_metrics(result.stdout)

    async def _maybe_alert(self, key: str, text: str) -> None:
        if not self._config.admin_id:
            return
        now = datetime.now(timezone.utc)
        last = self._last_alert.get(key)
        if last and now - last < self.ALERT_COOLDOWN:
            return
        self._last_alert[key] = now
        try:
            await self._bot.send_message(self._config.admin_id, text, parse_mode="HTML")
        except Exception:
            logger.exception("Failed to send VPS alert for %s", key)

    async def _check_thresholds(self, server: dict, metrics: dict) -> None:
        alias = server["alias"]
        alerts = []

        cpu = metrics.get("cpu_pct")
        if cpu is not None and cpu >= self._config.vps_cpu_threshold:
            alerts.append(f"CPU {cpu:.0f}% (порог {self._config.vps_cpu_threshold:.0f}%)")

        mem = metrics.get("mem_pct")
        if mem is not None and mem >= self._config.vps_mem_threshold:
            alerts.append(f"RAM {mem:.0f}% (порог {self._config.vps_mem_threshold:.0f}%)")

        disk = metrics.get("disk_pct")
        if disk is not None and disk >= self._config.vps_disk_threshold:
            alerts.append(f"Disk {disk:.0f}% (порог {self._config.vps_disk_threshold:.0f}%)")

        if alerts:
            text = f"⚠️ <b>{html.escape(alias)}</b> — превышены пороги:\n" + "\n".join(f"• {a}" for a in alerts)
            await self._maybe_alert(f"{alias}:thresholds", text)

    async def _check_container_changes(
        self, server: dict, metrics: dict, prev: dict | None = None,
    ) -> None:
        """Alert when a container goes from running to exited/dead."""
        new_json = metrics.get("containers_json")
        if not new_json:
            return

        if not prev or not prev.get("containers_json"):
            return

        try:
            old_containers = {c["name"]: c["status"] for c in json.loads(prev["containers_json"])}
            new_containers = {c["name"]: c for c in json.loads(new_json)}
        except (json.JSONDecodeError, KeyError):
            return

        alerts = []
        for name, new_c in new_containers.items():
            old_status = old_containers.get(name, "")
            new_status = new_c.get("status", "")
            was_running = "up" in old_status.lower() or "running" in old_status.lower()
            is_down = any(s in new_status.lower() for s in ("exited", "dead", "removing"))
            if was_running and is_down:
                alerts.append(f"📦 <code>{html.escape(name)}</code> → {html.escape(new_status)}")

        if alerts:
            alias = server["alias"]
            text = (
                f"🔴 <b>{html.escape(alias)}</b> — контейнеры упали:\n"
                + "\n".join(alerts)
            )
            await self._maybe_alert(f"{alias}:containers", text)
