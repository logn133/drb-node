"""Node self-health telemetry for the checkin (WP-6, node-26#40).

Everything here is read-only and best-effort: a field the platform cannot
provide is omitted or None, never guessed. `build_telemetry()` is a pure
function of facts so the payload shape is unit-testable; `collect()` does the
I/O. Field names/units are documented in docs/NODE_HEALTH_TELEMETRY.md.
"""
import glob
import platform
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

import httpx

from app.config import settings
from app.internal.logger import logger

# Bits of the Pi firmware "throttled" word.
_THROTTLE_BITS = {
    0: "undervoltage_now", 1: "freq_capped_now", 2: "throttled_now", 3: "soft_temp_limit_now",
    16: "undervoltage_occurred", 17: "freq_capped_occurred", 18: "throttled_occurred",
    19: "soft_temp_limit_occurred",
}
# Tsbk older than this = control channel not locked (same as health.py).
TSBK_STALE_SECONDS = 15.0


def decode_throttled(word: int) -> List[str]:
    return [name for bit, name in _THROTTLE_BITS.items() if word & (1 << bit)]


def read_cpu_temp_c() -> Optional[float]:
    """Highest thermal-zone reading, or None if the platform exposes none."""
    best: Optional[float] = None
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(path) as f:
                v = int(f.read().strip()) / 1000.0
        except (OSError, ValueError):
            continue
        if -40 < v < 150 and (best is None or v > best):
            best = v
    return None if best is None else round(best, 1)


def read_throttled() -> Optional[int]:
    """Raspberry Pi firmware throttle word; None everywhere else (x86, no vcgencmd).

    Platform is checked FIRST: vcgencmd is never invoked on x86.
    """
    if not platform.machine().lower().startswith(("arm", "aarch")):
        return None
    for path in glob.glob("/sys/devices/platform/soc/soc:firmware/get_throttled"):
        try:
            with open(path) as f:
                return int(f.read().strip(), 0)
        except (OSError, ValueError):
            pass
    exe = shutil.which("vcgencmd")
    if exe:
        try:
            out = subprocess.run([exe, "get_throttled"], capture_output=True, text=True, timeout=3).stdout
            return int(out.split("=", 1)[1].strip(), 0)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return None
    return None


def read_host_uptime() -> Dict[str, Any]:
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return {"host_uptime_s": None, "boot_time_epoch": None}
    return {"host_uptime_s": int(up), "boot_time_epoch": int(time.time() - up)}


def _age(now: float, epoch: Optional[float]) -> Optional[int]:
    return None if epoch is None else max(0, int(now - epoch))


def decode_state(console: Dict[str, Any], conventional: List[Dict[str, Any]], now: float) -> Dict[str, Any]:
    """Compact decode health from what metadata_watcher already holds."""
    trunk = console.get("trunk") or []
    tsbk = [float(t.get("last_tsbk") or 0) for t in trunk]
    last_poll = console.get("last_poll_epoch")
    nacs = sorted({c["nac"] for c in conventional if c.get("nac")})
    return {
        "console_age_s": _age(now, last_poll),
        # None on analog/conventional (no control channel to lock).
        "control_channel_locked": (max(tsbk) > 0 and now - max(tsbk) < TSBK_STALE_SECONDS) if trunk else None,
        "last_tsbk_age_s": _age(now, max(tsbk)) if tsbk and max(tsbk) > 0 else None,
        "nacs_heard": nacs,
        "encrypted_channels": sum(1 for c in conventional if c.get("encrypted")),
        "frames_decoded": sum(int(t.get("frames") or t.get("tsbk_count") or 0) for t in trunk) or None,
    }


def build_telemetry(f: Dict[str, Any]) -> Dict[str, Any]:
    """Facts -> checkin fields. Keys with no data are None (C2 overwrites stale values)."""
    now = f["now"]
    out: Dict[str, Any] = {
        "last_audio_age_s": _age(now, f.get("last_voice_epoch")),
        "last_call_age_s": _age(now, f.get("last_call_epoch")),
        "recorder_capturing": bool(f.get("recorder_capturing")),
        "decode": decode_state(f.get("console") or {}, f.get("conventional") or [], now),
        "sdr_serials_now": f.get("sdr_serials"),
        "process_uptime_s": f.get("process_uptime_s"),
        "host_uptime_s": f.get("host_uptime_s"),
        "boot_time_epoch": f.get("boot_time_epoch"),
        "cpu_temp_c": f.get("cpu_temp_c"),
    }
    thr = f.get("throttled")
    if thr is not None:  # Pi only; absent on x86
        out["throttled_flags"] = decode_throttled(thr)
    health = f.get("op25_health")
    out["op25_health"] = None if health is None else {
        k: health.get(k) for k in
        ("healthy", "problems", "multi_rx", "liquidsoap", "liquidsoap_restarts", "gave_up", "uptime_s")}
    if f.get("clock_offset_s") is not None:  # WP-5 owns the clock logic
        out["clock_offset_s"] = f["clock_offset_s"]
    out["self_heal_events"] = f.get("self_heal_events", 0)
    return out


def edge_healthy(recorder_capturing: bool, c2_configured: bool, mqtt_connected: bool) -> bool:
    """Docker HEALTHCHECK predicate for edge-node: the recorder is alive, and MQTT
    is connected if (and only if) a C2 is configured."""
    return bool(recorder_capturing) and (mqtt_connected or not c2_configured)


class _Tracker:
    """Remembers op25 health between checkins so every transition is reported once."""

    def __init__(self) -> None:
        self.healthy: Optional[bool] = None
        self.restarts = 0
        self.events = 0

    def observe(self, health: Optional[Dict[str, Any]]) -> None:
        if health is None:
            return
        ok, n = bool(health.get("healthy")), int(health.get("liquidsoap_restarts") or 0)
        if self.healthy is not None and ok != self.healthy:
            self.events += 1
            if ok:
                logger.warning("[self-heal] op25 audio chain recovered.")
            else:
                logger.warning(f"[self-heal] op25 audio chain UNHEALTHY: {'; '.join(health.get('problems') or [])}")
        if n > self.restarts:
            self.events += 1
        self.healthy, self.restarts = ok, n


tracker = _Tracker()


async def _op25_health() -> Optional[Dict[str, Any]]:
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(f"{settings.op25_api_url}/health")
            if r.status_code in (200, 503):
                return r.json()
    except Exception as e:
        logger.debug(f"op25 /health unreachable: {e}")
    return None


async def collect(sdr_devices: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    from app.internal.call_recorder import call_recorder
    from app.internal.metadata_watcher import metadata_watcher
    from app.internal.mqtt_manager import mqtt_manager

    now = time.time()
    console = metadata_watcher.console_state
    heard = console.get("last_heard") or {}
    health = await _op25_health()
    tracker.observe(health)
    activity = call_recorder.audio_activity()
    facts = {
        "now": now,
        "last_voice_epoch": activity.last_voice_epoch,
        "last_call_epoch": heard.get("epoch"),
        "recorder_capturing": call_recorder.is_capturing,
        "console": console,
        "conventional": metadata_watcher.conventional_channels,
        "sdr_serials": None if sdr_devices is None else [d.get("serial") for d in sdr_devices],
        "process_uptime_s": int(now - _START),
        "cpu_temp_c": read_cpu_temp_c(),
        "throttled": read_throttled(),
        "op25_health": health,
        "clock_offset_s": getattr(mqtt_manager, "clock_offset_s", None),
        "self_heal_events": tracker.events,
        **read_host_uptime(),
    }
    return build_telemetry(facts)


_START = time.time()
