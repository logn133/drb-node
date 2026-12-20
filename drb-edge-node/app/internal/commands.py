"""Typed, acknowledged command channel from C2 (WP-2).

C2 publishes an envelope on nodes/{id}/commands:

    {"cmd_id", "type", "params", "issued_by", "issued_at", "expires_at", "nonce"}

and this module answers on nodes/{id}/command_result with
{"cmd_id", "type", "state", "result"?, "error"?, "at"}. States the node reports:
acked -> running -> done | failed, or the terminal "unsupported" (unknown type /
bad params) and "expired". Payloads without `cmd_id` are the legacy
`{"action": ...}` commands and never reach this module.

Safety properties:
  * Idempotent by cmd_id: a redelivered command (MQTT QoS1 replay after a
    reconnect, C2 re-flush) never runs twice; the stored outcome is re-sent.
    The log is persisted in /configs so this also holds across a node restart.
  * A nonce is single use: the same nonce under a different cmd_id is refused.
  * Nothing is executed after expires_at. Unknown types are answered, never
    silently dropped. A handler crash becomes a "failed" result, never an
    exception out of the MQTT callback.
  * Results are size-capped and run through the error-ring redaction.
  * Privileged work only goes through the allowlisted host_request file interface.
"""
import asyncio
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from app.config import settings
from app.internal import hostd_client
from app.internal.error_ring import redact
from app.internal.logger import logger

MAX_RESULT_CHARS = 8000
MAX_LOG_ENTRIES = 200
SERVICES = hostd_client.SERVICES
LOG_SOURCES = ("edge-node", "op25", "secondary-sdr", "host")
MAX_LOG_LINES = 200
TERMINAL = ("done", "failed", "unsupported", "expired")

Publish = Callable[[Dict[str, Any]], None]


class BadParams(ValueError):
    pass


def _parse_ts(value: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cap(value: Any) -> Any:
    """Redact credentials and bound the size of a result."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = redact(text)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "...[truncated]"
    return text


# --- param validation (one function per type; unknown keys are rejected) -----

def _no_params(p: dict) -> dict:
    if p:
        raise BadParams("this command takes no parameters")
    return {}


def _p_restart_service(p: dict) -> dict:
    if set(p) != {"service"} or p["service"] not in SERVICES:
        raise BadParams(f"service must be one of {SERVICES}")
    return {"service": p["service"]}


def _p_pull_logs(p: dict) -> dict:
    if set(p) - {"source", "lines"} or p.get("source") not in LOG_SOURCES:
        raise BadParams(f"source must be one of {LOG_SOURCES}")
    lines = p.get("lines", 100)
    if not isinstance(lines, int) or isinstance(lines, bool) or not 1 <= lines <= MAX_LOG_LINES:
        raise BadParams(f"lines must be an integer 1..{MAX_LOG_LINES}")
    return {"source": p["source"], "lines": lines}


# --- handlers: return a result (str/dict) or raise ---------------------------

async def _h_restart_service(p: dict) -> Any:
    if p["service"] == "op25":
        from app.internal.op25_client import op25_client
        await op25_client.stop()
        await asyncio.sleep(2)
        await op25_client.start()
        return "op25 restarted"
    if p["service"] == "edge-node":
        # Kills this very process; the host result can never be read back.
        # C2 re-sends and the persisted log answers "done" via the replay path.
        return await _host("restart-service", "edge-node", wait=False)
    return await _host("restart-service", p["service"])


async def _h_run_diagnostics(p: dict) -> Any:
    from app.internal import diagnostics
    out = await diagnostics.collect()
    if hostd_client.available():
        try:
            rid = hostd_client.submit("diagnostics")
            res = await _wait(rid, 20)
            out["host_bundle"] = (hostd_client.read_artifact(res, 6000) if res else None) or "host agent gave no bundle"
        except Exception as e:  # noqa: BLE001 - the local half is still worth returning
            out["host_bundle"] = f"error: {type(e).__name__}: {e}"[:200]
    else:
        out["host_bundle"] = "host agent not installed on this node"
    return out


async def _h_pull_logs(p: dict) -> Any:
    src, lines = p["source"], p["lines"]
    if src == "host":
        # The host agent's diagnostics bundle carries the journal/dmesg/docker tails.
        return await _host("diagnostics", "", artifact=True)
    from app.internal import error_ring
    if src == "edge-node":
        entries = error_ring.install("edge-node").since(0)["entries"]
    else:
        import httpx
        url = settings.op25_api_url if src == "op25" else settings.secondary_sdr_api_url
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{url}/logs/errors", params={"after": 0})
            r.raise_for_status()
            entries = r.json().get("entries", [])
    out = [f"[{e.get('level')}] x{e.get('count')} {e.get('logger')}: {e.get('msg')}" for e in entries[-lines:]]
    return "\n".join(out) or "(no warning/error records in the ring)"


async def _h_request_update(p: dict) -> Any:
    from app.internal.update_request import request_host_update
    if not request_host_update():
        raise RuntimeError("could not write the update sentinel")
    return "update requested; the host updater takes it from here"


async def _h_request_clean(p: dict) -> Any:
    path = Path(settings.config_path) / "clean-requested"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(timezone.utc).isoformat())
    except OSError as e:
        raise RuntimeError(f"could not write the clean sentinel: {e}")
    return "clean-up requested; the host updater runs it and reports freed space on its next check-in"


async def _h_reboot(p: dict) -> Any:
    return await _host("reboot", "", wait=False)


async def _wait(rid: str, timeout: float) -> Optional[dict]:
    waited = 0.0
    while waited < timeout:
        res = hostd_client.result(rid)
        if res is not None:
            return res
        await asyncio.sleep(1.0)
        waited += 1.0
    return None


async def _host(verb: str, arg: str, wait: bool = True, artifact: bool = False) -> Any:
    if not hostd_client.available():
        raise RuntimeError("the host agent is not installed on this node yet (it arrives with the next update)")
    try:
        rid = hostd_client.submit(verb, arg)
    except (ValueError, OSError) as e:
        raise RuntimeError(f"host request '{verb}' refused: {e}")
    if not wait:
        return f"'{verb}' handed to the host agent"
    res = await _wait(rid, 30)
    if res is None:
        raise RuntimeError("the host agent did not answer in time")
    if res.get("status") != "ok":
        raise RuntimeError(f"host agent: {res.get('status')}: {res.get('message')}")
    if artifact:
        return hostd_client.read_artifact(res) or res.get("message", "ok")
    return res.get("message", "ok")


HANDLERS: Dict[str, tuple] = {
    "restart_service": (_p_restart_service, _h_restart_service),
    "run_diagnostics": (_no_params, _h_run_diagnostics),
    "pull_logs": (_p_pull_logs, _h_pull_logs),
    "request_update": (_no_params, _h_request_update),
    "request_clean": (_no_params, _h_request_clean),
    "reboot": (_no_params, _h_reboot),
}


class CommandExecutor:
    def __init__(self) -> None:
        self._live: set = set()
        self._log: Optional[Dict[str, Dict[str, Any]]] = None

    # -- persisted dedupe log (cmd_id -> outcome), oldest evicted first -------
    def _path(self) -> Path:
        return Path(settings.config_path) / "command_log.json"

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if self._log is None:
            try:
                self._log = json.loads(self._path().read_text())
            except (OSError, ValueError):
                self._log = {}
        return self._log

    def _save(self) -> None:
        log = self._load()
        while len(log) > MAX_LOG_ENTRIES:
            log.pop(next(iter(log)))
        try:
            p = self._path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(log))
            os.replace(tmp, p)
        except OSError as e:
            logger.warning(f"command log not persisted ({e}); dedupe is in-memory only")

    def _record(self, cmd_id: str, **fields: Any) -> Dict[str, Any]:
        log = self._load()
        entry = log.pop(cmd_id, {})  # re-insert at the end = most recent
        entry.update(fields, at=time.time())
        log[cmd_id] = entry
        self._save()
        return entry

    def _report(self, publish: Publish, cmd_id: str, ctype: Any, state: str,
                result: Any = None, error: Optional[str] = None) -> None:
        msg: Dict[str, Any] = {"cmd_id": cmd_id, "type": ctype, "state": state,
                               "at": datetime.now(timezone.utc).isoformat()}
        if result is not None:
            msg["result"] = _cap(result)
        if error:
            msg["error"] = _cap(error)[:500]
        try:
            publish(msg)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"command result for {cmd_id} not published ({e})")

    async def handle(self, env: Dict[str, Any], publish: Publish) -> None:
        cmd_id = env.get("cmd_id")
        ctype = env.get("type")
        if not isinstance(cmd_id, str) or not 8 <= len(cmd_id) <= 64:
            logger.warning("Command without a usable cmd_id ignored")
            return
        log = self._load()
        prior = log.get(cmd_id)

        # --- replay of a command we already know ---------------------------
        if prior is not None:
            state = prior.get("state")
            if cmd_id in self._live:
                self._report(publish, cmd_id, prior.get("type"), "running")
            elif state in TERMINAL:
                self._report(publish, cmd_id, prior.get("type"), state,
                             prior.get("result"), prior.get("error"))
            elif prior.get("type") == "reboot":
                # The reboot we were running is why this replay arrived.
                self._record(cmd_id, state="done", result="rebooted")
                self._report(publish, cmd_id, "reboot", "done", "rebooted")
            else:
                self._record(cmd_id, state="failed", error="interrupted by a node restart")
                self._report(publish, cmd_id, prior.get("type"), "failed",
                             error="interrupted by a node restart")
            return

        # --- envelope checks (answered, never dropped) ----------------------
        def refuse(state: str, why: str) -> None:
            self._record(cmd_id, type=ctype, state=state, error=why)
            self._report(publish, cmd_id, ctype, state, error=why)

        nonce = env.get("nonce")
        if not isinstance(nonce, str) or not 8 <= len(nonce) <= 64:
            return refuse("unsupported", "missing or malformed nonce")
        if any(e.get("nonce") == nonce for e in log.values()):
            return refuse("unsupported", "nonce already used")
        exp = _parse_ts(env.get("expires_at"))
        if exp is None:
            return refuse("unsupported", "missing or malformed expires_at")
        if datetime.now(timezone.utc) > exp:
            return refuse("expired", "expired before it reached this node")
        if ctype not in HANDLERS:
            return refuse("unsupported", f"unknown command type {str(ctype)[:40]!r}")
        params = env.get("params") or {}
        if not isinstance(params, dict):
            return refuse("unsupported", "params must be an object")
        validate, handler = HANDLERS[ctype]
        try:
            clean = validate(params)
        except BadParams as e:
            return refuse("unsupported", f"invalid params: {e}")

        # --- run -------------------------------------------------------------
        self._record(cmd_id, type=ctype, nonce=nonce, state="running")
        self._live.add(cmd_id)
        self._report(publish, cmd_id, ctype, "acked")
        self._report(publish, cmd_id, ctype, "running")
        try:
            result = await handler(clean)
            entry = self._record(cmd_id, state="done", result=_cap(result))
            self._report(publish, cmd_id, ctype, "done", entry["result"])
        except Exception as e:  # noqa: BLE001 - a handler must not escape the MQTT callback
            logger.error(f"Command {ctype} ({cmd_id}) failed: {e}")
            entry = self._record(cmd_id, state="failed", error=_cap(f"{type(e).__name__}: {e}")[:500])
            self._report(publish, cmd_id, ctype, "failed", error=entry["error"])
        finally:
            self._live.discard(cmd_id)


command_executor = CommandExecutor()
