"""
C2-pushed endpoints + connection tuning with validated rollout (WP-5).

.env / hardcoded values stay the BOOTSTRAP defaults (BOOT). C2 may push a
fallback list of C2 URLs and MQTT brokers plus keepalive/backoff tuning on
nodes/{id}/endpoints (retained). Rollout is: validate -> trial every new
candidate with the node's own credentials (a real authenticated C2 call, a real
MQTT CONNACK) -> commit (persist + switch) -> probation window where a link
that does not come up reverts to the previous endpoints automatically. A bad
push can therefore never take the node off the network for good; the
bootstrap values are always the last entry of every fallback list.

Risk note (ciso): C2 URLs must be https; MQTT hosts are validated; the node's
key is only sent to a candidate AFTER it passed validation and only over the
same TLS settings as today (system CA verification, never disabled). A C2
that is compromised could redirect a node, which it can already do through
node_update; this adds bounds and a revert path, not new trust.
"""
import asyncio
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx
import paho.mqtt.client as mqtt

from app.config import settings
from app.internal import credentials
from app.internal.logger import logger

PROBATION_S = 300
TRIAL_TIMEOUT_S = 12

# Mirrors Server app/internal/endpoint_policy.py. The node re-validates; it
# never trusts the broker or C2 to have done so.
_LABEL = r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST_RE = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(\.{_LABEL})*$")
_C2_RE = re.compile(r"^https://([A-Za-z0-9.-]{1,253})(?::(\d{1,5}))?/?$")
TUNING_BOUNDS = {"keepalive_s": (15, 300), "reconnect_min_s": (1, 30), "reconnect_max_s": (10, 600)}
DEFAULT_TUNING = {"keepalive_s": 60, "reconnect_min_s": 2, "reconnect_max_s": 60}

BOOT = {"c2_url": settings.c2_url, "mqtt_host": settings.mqtt_broker, "mqtt_port": settings.mqtt_port}


class EndpointError(ValueError):
    pass


def validate(body: Any) -> dict:
    if not isinstance(body, dict):
        raise EndpointError("not an object")
    out: dict = {}
    if "c2_urls" in body:
        urls = body["c2_urls"]
        if not isinstance(urls, list) or not 1 <= len(urls) <= 4:
            raise EndpointError("c2_urls needs 1-4 entries")
        clean = []
        for u in urls:
            m = _C2_RE.match(u.strip()) if isinstance(u, str) else None
            if not m or not _HOST_RE.match(m.group(1)) or (m.group(2) and not 1 <= int(m.group(2)) <= 65535):
                raise EndpointError(f"bad c2 url {u!r}")
            clean.append(f"https://{m.group(1).lower()}" + (f":{m.group(2)}" if m.group(2) else ""))
        out["c2_urls"] = clean
    if "mqtt" in body:
        ms = body["mqtt"]
        if not isinstance(ms, list) or not 1 <= len(ms) <= 4:
            raise EndpointError("mqtt needs 1-4 entries")
        clean_m = []
        for m in ms:
            if not isinstance(m, dict) or not isinstance(m.get("host"), str) or not _HOST_RE.match(m["host"]):
                raise EndpointError(f"bad mqtt entry {m!r}")
            port = m.get("port", 8883)
            if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                raise EndpointError(f"bad port {port!r}")
            clean_m.append({"host": m["host"].lower(), "port": port})
        out["mqtt"] = clean_m
    if "tuning" in body:
        t = body["tuning"]
        if not isinstance(t, dict):
            raise EndpointError("tuning not an object")
        tun = {}
        for k, v in t.items():
            if k not in TUNING_BOUNDS:
                raise EndpointError(f"unknown tuning key {k!r}")
            lo, hi = TUNING_BOUNDS[k]
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not lo <= v <= hi:
                raise EndpointError(f"{k} out of bounds")
            tun[k] = v
        out["tuning"] = tun
    if not out:
        raise EndpointError("empty")
    return out


# --- persisted state ---------------------------------------------------------
def _path() -> Path:
    return Path(settings.config_path) / "endpoints.json"


def _read() -> dict:
    try:
        d = json.loads(_path().read_text())
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _write(d: dict) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(d))
    os.replace(tmp, p)


def tuning() -> dict:
    t = dict(DEFAULT_TUNING)
    for k, v in (_read().get("tuning") or {}).items():
        lo, hi = TUNING_BOUNDS.get(k, (None, None))
        if lo is not None and isinstance(v, (int, float)) and lo <= v <= hi:
            t[k] = v
    if t["reconnect_min_s"] > t["reconnect_max_s"]:
        t["reconnect_min_s"] = DEFAULT_TUNING["reconnect_min_s"]
        t["reconnect_max_s"] = DEFAULT_TUNING["reconnect_max_s"]
    return t


def mqtt_candidates() -> list[tuple[str, int]]:
    """Pushed list first, bootstrap always last (the fallback of last resort)."""
    out = [(m["host"], m["port"]) for m in _read().get("mqtt", [])]
    boot = (BOOT["mqtt_host"], BOOT["mqtt_port"])
    if boot not in out:
        out.append(boot)
    return out


def c2_candidates() -> list[str]:
    out = list(_read().get("c2_urls", []))
    if BOOT["c2_url"] and BOOT["c2_url"].rstrip("/") not in out:
        out.append(BOOT["c2_url"].rstrip("/"))
    return out


def load() -> None:
    """Startup: apply the persisted active endpoints over the .env bootstrap."""
    d = _read()
    act = d.get("active") or {}
    if act.get("c2_url"):
        settings.c2_url = act["c2_url"]
    if act.get("mqtt_host"):
        settings.mqtt_broker, settings.mqtt_port = act["mqtt_host"], int(act.get("mqtt_port", settings.mqtt_port))
    if act:
        logger.info(f"Endpoints from C2 rollout in effect: C2 {settings.c2_url}, "
                    f"MQTT {settings.mqtt_broker}:{settings.mqtt_port}")


def _set_active(c2_url: Optional[str], host: Optional[str], port: Optional[int]) -> None:
    if c2_url:
        settings.c2_url = c2_url
    if host:
        settings.mqtt_broker, settings.mqtt_port = host, port or settings.mqtt_port


def current() -> dict:
    return {"c2_url": settings.c2_url, "mqtt_host": settings.mqtt_broker, "mqtt_port": settings.mqtt_port}


# --- trials ------------------------------------------------------------------
async def trial_c2(url: str) -> bool:
    """A real authenticated call: proves the URL reaches C2 and our key works there."""
    key = credentials.get_api_key()
    if not key:
        return False
    try:
        async with httpx.AsyncClient(timeout=TRIAL_TIMEOUT_S) as c:
            r = await c.post(f"{url}/nodes/{settings.node_id}/endpoint-result", json={"state": "probe"},
                             headers={"Authorization": f"Bearer {key}"})
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"Endpoint trial: C2 {url} failed ({e})")
        return False


def _trial_mqtt_sync(host: str, port: int) -> bool:
    key = credentials.get_api_key()
    if not key:
        return False
    done = threading.Event()
    result = {"ok": False}

    def on_connect(client, userdata, flags, reason_code, properties):
        result["ok"] = reason_code == 0
        done.set()

    c = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                    # never the live client id: that would kick the live session
                    client_id=f"{settings.node_id}-probe-{uuid.uuid4().hex[:6]}")
    c.username_pw_set(settings.node_id, key)
    if settings.mqtt_tls:
        c.tls_set()
    c.on_connect = on_connect
    try:
        c.connect(host, port, keepalive=30)
        c.loop_start()
        done.wait(TRIAL_TIMEOUT_S)
    except Exception as e:
        logger.warning(f"Endpoint trial: MQTT {host}:{port} failed ({e})")
    finally:
        try:
            c.disconnect()
            c.loop_stop()
        except Exception:
            pass
    return result["ok"]


async def trial_mqtt(host: str, port: int) -> bool:
    return await asyncio.to_thread(_trial_mqtt_sync, host, port)


async def _report(url: Optional[str], rollout_id: Optional[str], state: str, detail: str) -> None:
    key = credentials.get_api_key()
    for u in [url] + [x for x in c2_candidates() if x != url]:
        if not u or not key:
            continue
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(f"{u}/nodes/{settings.node_id}/endpoint-result",
                                 headers={"Authorization": f"Bearer {key}"},
                                 json={"rollout_id": rollout_id, "state": state, "detail": detail[:200],
                                       "c2_url": settings.c2_url, "mqtt_host": settings.mqtt_broker})
            if r.status_code == 200:
                return
        except Exception:
            continue


# --- rollout -----------------------------------------------------------------
async def handle_push(payload: Any, switch_mqtt) -> str:
    """Returns committed | reverted | ignored. `switch_mqtt(host, port)` rebuilds the MQTT client."""
    rollout_id = payload.get("rollout_id") if isinstance(payload, dict) else None
    st = _read()
    if rollout_id and st.get("rollout_id") == rollout_id:
        return "ignored"  # retained redelivery of one already handled
    try:
        clean = validate({k: v for k, v in payload.items() if k in ("c2_urls", "mqtt", "tuning")})
    except EndpointError as e:
        st["rollout_id"] = rollout_id
        _write(st)
        logger.warning(f"Endpoint push {rollout_id} rejected: {e}")
        await _report(settings.c2_url, rollout_id, "reverted", f"invalid: {e}")
        return "reverted"

    prev = current()
    new_c2: Optional[str] = None
    new_mqtt: Optional[tuple[str, int]] = None
    if "c2_urls" in clean:
        for u in clean["c2_urls"]:
            if await trial_c2(u):
                new_c2 = u
                break
        if new_c2 is None:
            st["rollout_id"] = rollout_id
            _write(st)
            logger.warning(f"Endpoint push {rollout_id}: no new C2 URL passed its trial; kept {prev['c2_url']}")
            await _report(settings.c2_url, rollout_id, "reverted", "no c2 url passed trial")
            return "reverted"
    if "mqtt" in clean:
        for h, p in [(m["host"], m["port"]) for m in clean["mqtt"]]:
            if await trial_mqtt(h, p):
                new_mqtt = (h, p)
                break
        if new_mqtt is None:
            st["rollout_id"] = rollout_id
            _write(st)
            logger.warning(f"Endpoint push {rollout_id}: no new MQTT broker passed its trial; kept {prev['mqtt_host']}")
            await _report(settings.c2_url, rollout_id, "reverted", "no mqtt broker passed trial")
            return "reverted"

    st.update({
        "rollout_id": rollout_id,
        "c2_urls": clean.get("c2_urls", st.get("c2_urls", [])),
        "mqtt": clean.get("mqtt", st.get("mqtt", [])),
        "tuning": clean.get("tuning", st.get("tuning", {})),
        "previous": prev,
    })
    act = {"c2_url": new_c2 or prev["c2_url"], "mqtt_host": (new_mqtt or (prev["mqtt_host"], prev["mqtt_port"]))[0],
           "mqtt_port": (new_mqtt or (prev["mqtt_host"], prev["mqtt_port"]))[1]}
    st["active"] = act
    new_pair = (act["mqtt_host"], act["mqtt_port"])
    changed_link = new_mqtt is not None and new_pair != (prev["mqtt_host"], prev["mqtt_port"])
    moved = changed_link or bool(new_c2 and new_c2 != prev["c2_url"])
    st["probation_until"] = time.time() + PROBATION_S if moved else None
    _write(st)
    _set_active(act["c2_url"], act["mqtt_host"], act["mqtt_port"])
    logger.warning(f"Endpoint push {rollout_id} committed: {current()} (probation {PROBATION_S}s)")
    if changed_link:
        await switch_mqtt()
    note = "trial passed; in probation" if st["probation_until"] else "tuning only"
    await _report(settings.c2_url, rollout_id, "committed", note)
    return "committed"


def probation_pending() -> bool:
    u = _read().get("probation_until")
    return bool(u)


def confirm_probation() -> None:
    st = _read()
    if st.get("probation_until"):
        st["probation_until"] = None
        _write(st)
        logger.info("Endpoint rollout confirmed: link is up on the new endpoints.")


def revert_if_probation_expired(connected: bool) -> Optional[dict]:
    """Return the previous endpoints (already re-activated) when a rollout's
    probation ended without a working link; None otherwise."""
    st = _read()
    until = st.get("probation_until")
    if not until:
        return None
    if connected:
        # Link is up on the new endpoints: the rollout holds, stop watching it.
        confirm_probation()
        return None
    if time.time() < until:
        return None
    prev = st.get("previous") or {}
    st["probation_until"] = None
    st["active"] = {}
    st["c2_urls"], st["mqtt"] = [], []   # the rolled-out lists failed; fall back to bootstrap
    _write(st)
    if prev:
        _set_active(prev.get("c2_url"), prev.get("mqtt_host"), prev.get("mqtt_port"))
    logger.error(f"Endpoint rollout {st.get('rollout_id')} did not bring the link up in {PROBATION_S}s; "
                 f"reverted to {current()}")
    return prev
