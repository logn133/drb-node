"""op25 container health (WP-6): pure predicates + a /proc reader.

`evaluate()` is a pure function of facts so it is unit-testable. The Docker
HEALTHCHECK curls /health (main.py) and so reports real function, not just
"uvicorn answers". Docker marks the container unhealthy but does NOT restart
it; the fix is the supervisor, this is the visibility (and edge-node ships it).
"""
import json
import os
import time
from typing import Any, Dict, List, Optional

STATE_FILE = "/tmp/drb_audio_supervisor.json"
PROC_START = time.time()


def read_procs(pgid: Optional[int]) -> Dict[str, Any]:
    """Live (non-zombie) multi_rx / liquidsoap / defunct counts in OP25's process group."""
    found = {"multi_rx": False, "liquidsoap": False, "defunct": []}
    if pgid is None:
        return found
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                raw = f.read()
            name = raw[raw.index("(") + 1:raw.rindex(")")]
            fields = raw.rsplit(")", 1)[1].split()
            state, pg = fields[0], int(fields[2])
            if pg != pgid:
                continue
            if state == "Z":
                found["defunct"].append(name)
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read()
            if b"multi_rx.py" in cmd:
                found["multi_rx"] = True
            if b"liquidsoap" in cmd:
                found["liquidsoap"] = True
        except (OSError, IndexError, ValueError):
            continue
    return found


def read_state(path: str = STATE_FILE) -> Optional[Dict[str, Any]]:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def evaluate(expected_running: bool, procs: Dict[str, Any], supervisor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """healthy = idle (nothing expected) or the whole audio chain alive.

    A node that is deliberately stopped (no active config / user pressed Stop)
    is healthy: an unhealthy flag there would be noise and could trip
    auto-heal tooling into restarting a node the owner stopped on purpose.
    """
    problems: List[str] = []
    if expected_running:
        if not procs.get("multi_rx"):
            problems.append("multi_rx not running")
        if not procs.get("liquidsoap"):
            problems.append("liquidsoap not running")
        if procs.get("defunct"):
            problems.append("defunct: " + ",".join(sorted(set(procs["defunct"]))))
        if supervisor and supervisor.get("gave_up"):
            problems.append("audio supervisor gave up restarting liquidsoap")
    return {
        "healthy": not problems,
        "problems": problems,
        "expected_running": expected_running,
        "multi_rx": bool(procs.get("multi_rx")),
        "liquidsoap": bool(procs.get("liquidsoap")),
        "liquidsoap_restarts": (supervisor or {}).get("liquidsoap_restarts", 0),
        "gave_up": bool((supervisor or {}).get("gave_up", False)),
        "uptime_s": int(time.time() - PROC_START),
    }
