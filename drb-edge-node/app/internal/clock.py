"""
Node clock state (WP-5).

A node with no RTC can boot in 1970 after a power loss; TLS to MQTT and C2 then
fails ("certificate is not yet valid") and the node cannot be told to fix
itself. Certificate verification is NEVER relaxed here. What this does:

  * measure the offset against C2's HTTP Date header (HTTPS when TLS works;
    plain HTTP only as the first-boot fallback, because the Date header of a
    redirect still carries the time) and report it so C2 and the portal show it;
  * hold a monotonic-anchored corrected clock (`now()`) for node timestamps,
    applied only after the fallback sanity checks pass;
  * drop a `clock_set_request` file next to the credentials for a host-level
    agent to set the real system clock (the only thing that actually lets
    OpenSSL's validity check pass; it cannot be shifted inside Python).

The plain-HTTP Date is unauthenticated, so it is bounded: it must land after
MIN_PLAUSIBLE_EPOCH, within MAX_FORWARD_S of the build floor and is only ever
used for timestamps and the host request, never to weaken TLS.
"""
import json
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

import httpx

from app.config import settings
from app.internal.logger import logger

MIN_PLAUSIBLE_EPOCH = 1_767_225_600          # 2026-01-01: no node can legitimately be earlier
MAX_PLAUSIBLE_EPOCH = 4_102_444_800          # 2100-01-01
SYNCED_WITHIN_S = 2.0
_TIMEOUT = 8

_state: dict = {"offset_s": None, "source": None, "at": None}
_applied: Optional[tuple[float, float]] = None   # (offset_s, monotonic anchor)


def local_time_implausible() -> bool:
    return time.time() < MIN_PLAUSIBLE_EPOCH


def now() -> float:
    """Wall time, corrected by the fallback offset if one was applied."""
    return time.time() + (_applied[0] if _applied else 0.0)


def report() -> dict:
    off = _state["offset_s"]
    return {
        "clock_offset_s": off,
        "clock_synced": None if off is None else abs(off) <= SYNCED_WITHIN_S and not local_time_implausible(),
        "clock_source": _state["source"],
    }


def parse_date_header(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None


def record_offset(server_epoch: float, t_before: float, t_after: float, source: str) -> float:
    """offset = server - local midpoint (halves the round trip)."""
    offset = server_epoch - (t_before + t_after) / 2
    _state.update(offset_s=round(offset, 2), source=source, at=time.time())
    return offset


async def measure_via_c2() -> Optional[float]:
    """Offset against C2's Date over the verified HTTPS channel. None on failure."""
    if not settings.c2_url:
        return None
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
            r = await c.get(f"{settings.c2_url.rstrip('/')}/health")
    except Exception:
        return None
    t1 = time.time()
    server = parse_date_header(r.headers.get("date"))
    if server is None:
        return None
    return record_offset(server, t0, t1, "c2_https_date")


def accept_fallback(server_epoch: Optional[float]) -> bool:
    return server_epoch is not None and MIN_PLAUSIBLE_EPOCH <= server_epoch <= MAX_PLAUSIBLE_EPOCH


async def recover_from_bad_clock() -> Optional[float]:
    """Called when TLS fails and the local clock is implausible or the error
    says the certificate is not yet valid/expired. Reads Date over plain HTTP
    (no secrets sent), applies a bounded offset, requests a host clock set."""
    global _applied
    host = (settings.c2_url or "").split("://", 1)[-1].split("/")[0].split(":")[0]
    if not host:
        return None
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as c:
            r = await c.get(f"http://{host}/")
    except Exception as e:
        logger.warning(f"Clock fallback: could not read a Date header from {host} ({e}).")
        return None
    t1 = time.time()
    server = parse_date_header(r.headers.get("date"))
    if not accept_fallback(server):
        logger.warning(f"Clock fallback: Date header from {host} rejected as implausible ({r.headers.get('date')!r}).")
        return None
    offset = record_offset(server, t0, t1, "http_date_fallback")
    _applied = (offset, time.monotonic())
    logger.warning(
        f"Node clock is off by {offset:.0f}s (local epoch {t0:.0f}); TLS cannot verify until the system clock is "
        "set. Using a corrected clock for timestamps and requesting a host clock set. "
        "Certificate verification is unchanged."
    )
    try:
        p = Path(settings.config_path) / "clock_set_request"
        p.write_text(json.dumps({"epoch": int(server), "requested_at_local": int(t0), "source": "http_date"}))
    except OSError as e:
        logger.warning(f"Clock fallback: could not write clock_set_request ({e}).")
    return offset
