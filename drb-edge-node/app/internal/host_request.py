"""File interface to the host-level agent (WP-1). STUB until WP-1 lands.

The edge-node container is not root on the host, so anything that needs host
privileges (reboot, journal/dmesg, docker logs of other containers, restarting
a sibling container) is requested by dropping a JSON file the host agent picks
up, exactly like update_request.py's sentinel:

    <configs>/host-requests/<request_id>.json   {"id", "verb", "param"}
    <configs>/host-results/<request_id>.json    {"id", "ok", "output"}  (written by the host)

The verb is an allowlisted word and `param` a single allowlisted token; nothing
here is ever passed to a shell. If WP-1 ships a different layout, only this
module changes.
"""
import asyncio
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from app.config import settings
from app.internal.logger import logger

VERBS = {"reboot", "journal", "dmesg", "docker_logs", "restart_container"}
_PARAM_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")


def _dir(name: str) -> Path:
    return Path(settings.config_path) / name


def submit(verb: str, param: Optional[str] = None) -> Optional[str]:
    """Drop a request. Returns the request id, or None if it cannot be written/validated."""
    if verb not in VERBS or (param is not None and not _PARAM_RE.match(param)):
        return None
    rid = uuid.uuid4().hex
    try:
        d = _dir("host-requests")
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{rid}.tmp"
        tmp.write_text(json.dumps({"id": rid, "verb": verb, "param": param}))
        os.replace(tmp, d / f"{rid}.json")
    except OSError as e:
        logger.error(f"host request {verb} could not be written ({e})")
        return None
    return rid


async def wait_result(rid: str, timeout: float = 30.0) -> Optional[Dict[str, Any]]:
    """Poll for the host's answer. None = the host agent never answered (not installed / slow)."""
    path = _dir("host-results") / f"{rid}.json"
    waited = 0.0
    while waited < timeout:
        try:
            data = json.loads(path.read_text())
            path.unlink(missing_ok=True)
            return data
        except (OSError, ValueError):
            pass
        await asyncio.sleep(1.0)
        waited += 1.0
    return None
