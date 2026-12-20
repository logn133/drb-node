"""One-shot "why is it silent" snapshot for the run_diagnostics command.

Read-only and bounded. Every probe is wrapped: a failing probe is reported as
an error string, never an exception, so diagnostics can't take the node down.
"""
import os
import shutil
import time
from typing import Any, Dict

from app.config import settings


def _safe(fn) -> Any:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - diagnostics must never raise
        return f"error: {type(e).__name__}: {e}"[:200]


def _disk() -> Dict[str, int]:
    u = shutil.disk_usage(settings.config_path if os.path.isdir(settings.config_path) else "/")
    return {"free_kb": u.free // 1024, "total_kb": u.total // 1024}


def _meminfo() -> Dict[str, int]:
    out = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, _, v = line.partition(":")
            if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                out[k] = int(v.split()[0])
    return out


def _uptime() -> float:
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


async def collect() -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "node_id": settings.node_id,
        "collected_at": time.time(),
        "disk": _safe(_disk),
        "mem_kb": _safe(_meminfo),
        "loadavg": _safe(lambda: list(os.getloadavg())),
        "host_uptime_s": _safe(_uptime),
    }
    try:
        from app.internal.health import gather_facts, build_checks
        facts = await gather_facts()
        out["checks"] = [{k: c[k] for k in ("id", "state", "summary")} for c in build_checks(facts)]
    except Exception as e:  # noqa: BLE001
        out["checks"] = f"error: {type(e).__name__}: {e}"[:200]
    return out
