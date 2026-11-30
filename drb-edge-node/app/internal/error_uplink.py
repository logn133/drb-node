"""Ship WARNING+ log records from every node container to C2 (node-26#53).

C2 has no shell on a field node; MQTT is the only link. Every 30s this drains
edge-node's own error ring plus the op25 and secondary-sdr rings (local HTTP)
and publishes what changed on nodes/{id}/logs. While MQTT is down entries
stay pending (capped, repeats folded), so a fault during an outage still
arrives once the link is back.
"""
import asyncio
import time
from typing import Any, Dict, Tuple

import httpx

from app.config import settings
from app.internal import error_ring
from app.internal.logger import logger

INTERVAL_S = 30
MAX_PENDING = 200
MAX_PER_BATCH = 50

_REMOTE = {
    "op25": lambda: settings.op25_api_url,
    "secondary-sdr": lambda: settings.secondary_sdr_api_url,
}


class ErrorUplink:
    def __init__(self) -> None:
        self._seq: Dict[str, int] = {}
        self._pending: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    def _merge(self, entries) -> None:
        for e in entries:
            key = (e["source"], e["level"], e["logger"], e["msg"])
            cur = self._pending.get(key)
            if cur is None:
                self._pending[key] = dict(e)
            else:  # ring counts are cumulative per container run
                cur["count"] = max(cur["count"], e["count"])
                cur["last_ts"] = e["last_ts"]
        if len(self._pending) > MAX_PENDING:
            oldest = sorted(self._pending, key=lambda k: self._pending[k]["last_ts"])
            for k in oldest[:len(self._pending) - MAX_PENDING]:
                del self._pending[k]

    def _take(self, source: str, snap: Dict[str, Any]) -> None:
        last = self._seq.get(source, 0)
        if snap["seq"] < last:                 # that container restarted
            last = 0
        self._merge([e for e in snap["entries"] if e["seq"] > last])
        self._seq[source] = snap["seq"]

    async def collect(self) -> None:
        own = error_ring.install("edge-node")
        self._take("edge-node", own.since(self._seq.get("edge-node", 0)))
        async with httpx.AsyncClient(timeout=5) as client:
            for source, url in _REMOTE.items():
                try:
                    r = await client.get(f"{url()}/logs/errors", params={"after": 0})
                    r.raise_for_status()
                    self._take(source, r.json())
                except Exception as e:      # optional container / still starting
                    logger.debug(f"error uplink: {source} unreachable: {e}")

    def flush(self, mqtt) -> int:
        if not self._pending or not mqtt.is_connected:
            return 0
        batch = sorted(self._pending.items(), key=lambda kv: kv[1]["last_ts"])[:MAX_PER_BATCH]
        mqtt.publish_logs({"sent_at": time.time(), "entries": [
            {k: v for k, v in e.items() if k != "seq"} for _, e in batch]})
        for k, _ in batch:
            del self._pending[k]
        return len(batch)

    async def loop(self) -> None:
        from app.internal.mqtt_manager import mqtt_manager
        while True:
            await asyncio.sleep(INTERVAL_S)
            try:
                await self.collect()
                self.flush(mqtt_manager)
            except Exception as e:
                logger.debug(f"error uplink tick failed: {e}")


error_uplink = ErrorUplink()
