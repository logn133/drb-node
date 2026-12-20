"""
Client for the root host agent (scripts/drb-hostd.sh, remote-ops WP-1).

The edge-node container cannot reboot the host, read other containers' logs or
reset USB. It asks the host agent: write a tiny request file into
<config_path>/hostd/requests/ (bind-mounted from the install dir), read the
answer from /hostd/<id>.json (root-written, mounted read-only). See
Client/docs/HOSTD.md for the full interface and security model.

Nothing here executes anything. Requests are validated with the same rules the
agent enforces, so a bad request fails fast instead of being deleted by the
agent.
"""
import json
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from app.config import settings

RESULTS_DIR = Path("/hostd")  # fixed bind-mount, read-only inside the container
SERVICES = ("icecast", "op25", "secondary-sdr", "edge-node")
_VALUE = re.compile(r"^[A-Za-z0-9._:-]{0,64}$")
_ID = re.compile(r"^[A-Za-z0-9]{8,32}$")
_ARGS = {
    "reboot": lambda a: a == "",
    "diagnostics": lambda a: a == "",
    "usb-reset": lambda a: bool(re.fullmatch(r"serial:[A-Za-z0-9_-]{1,32}|[0-9a-f]{4}:[0-9a-f]{4}", a)),
    "restart-service": lambda a: a in SERVICES,
    "clean": lambda a: a in ("normal", "aggressive"),
}
VERBS = tuple(_ARGS)


def requests_dir() -> Path:
    return Path(settings.config_path) / "hostd" / "requests"


def available() -> bool:
    """True when the host agent's directories exist (agent installed on this node)."""
    return requests_dir().is_dir() and RESULTS_DIR.is_dir()


def submit(verb: str, arg: str = "") -> str:
    """Queue a host action and return its request id. Raises ValueError on a bad request."""
    if verb not in _ARGS:
        raise ValueError(f"verb {verb!r} is not allowed")
    if not _VALUE.match(arg) or not _ARGS[verb](arg):
        raise ValueError(f"bad argument for {verb}")
    rid = secrets.token_hex(8)
    d = requests_dir()
    d.mkdir(parents=True, exist_ok=True)
    body = f"verb={verb}\n" + (f"arg={arg}\n" if arg else "")
    tmp = d / f".{rid}.tmp"  # dotfile: the agent and its path unit ignore it
    tmp.write_text(body)
    os.replace(tmp, d / f"{rid}.req")
    return rid


def result(rid: str) -> Optional[dict]:
    """The agent's answer, or None while it is still pending."""
    if not _ID.match(rid):
        raise ValueError("bad request id")
    p = RESULTS_DIR / f"{rid}.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def read_artifact(res: dict, max_bytes: int = 262144) -> Optional[str]:
    """Text of a result's artifact (e.g. the diagnostics bundle), size-capped."""
    name = res.get("artifact") or ""
    if not re.fullmatch(r"diag-[A-Za-z0-9]{8,32}\.txt", name):
        return None
    try:
        return (RESULTS_DIR / name).read_bytes()[:max_bytes].decode("utf-8", "replace")
    except OSError:
        return None
