import ctypes
import ctypes.util
import json
import os
import re
import secrets
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from internal.logger import create_logger

LOGGER = create_logger(__name__)

# One decoder per mode, each on its own SDR (node-26#9). The node's secondary
# SDR *priority* (e.g. ["adsb", "ais"]) is applied by apply(): decoders start
# down the list until no free dongle is left, so every SDR the node has gets
# used and the ones beyond the list's reach simply aren't started. OP25 always
# keeps its own dongle — it is started first and never part of this list.
MODES = ("adsb", "ais")

# Which RTL-SDR index op25 holds is NOT fixed — on radio-box op25 had index 1
# and index 0 was free, so "op25 is always 0" was wrong. rtlsdr can't open a
# dongle another process has claimed, and the decoders exit within ~50ms when
# that happens, so _start_one() tries each index and keeps the first that
# stays up. op25 is never disturbed: a failed claim doesn't touch its dongle.
MAX_SDR_INDEX = 4
_STARTUP_GRACE_S = 2.0

_STATE_DIR = Path("/tmp/secondary_sdr")
ADSB_JSON_DIR = Path("/tmp/adsb")

# Live decoder handles. poll() is the only reliable liveness check: a decoder
# that dies on startup stays an unreaped zombie, and killpg(pgid, 0) still
# succeeds on a zombie.
_procs: Dict[str, subprocess.Popen] = {}
_indices: Dict[str, int] = {}
_lock = threading.Lock()

# AIS-catcher streams one JSON object per received message on stdout rather
# than writing a periodic snapshot file (readsb's approach) — so the
# current-vessel snapshot lives in memory, keyed by mmsi, kept warm by a
# background reader thread for as long as the decoder is alive.
_ais_vessels: Dict[str, Dict[str, Any]] = {}
_ais_lock = threading.Lock()


def _pgid_file(mode: str) -> Path:
    return _STATE_DIR / f"{mode}.pgid"


def _reap_orphans() -> None:
    """Kill decoders left behind by a previous API process (uvicorn --reload
    restarts this process, but decoders run in their own session and would
    otherwise keep holding their SDRs)."""
    if not _STATE_DIR.exists():
        return
    for f in _STATE_DIR.glob("*.pgid"):
        try:
            os.killpg(int(f.read_text().strip()), signal.SIGTERM)
            LOGGER.info(f"Stopped orphaned secondary decoder from {f.name}")
        except Exception:
            pass
        f.unlink(missing_ok=True)


_reap_orphans()


def _adsb_command(index: int) -> List[str]:
    ADSB_JSON_DIR.mkdir(parents=True, exist_ok=True)
    return [
        "/opt/readsb/readsb",
        "--net",
        "--device-type", "rtlsdr",
        "--device", str(index),
        "--write-json", str(ADSB_JSON_DIR),
        "--write-json-every", "1",
    ]


def _ais_command(index: int) -> List[str]:
    return [
        "/opt/AIS-catcher/build/AIS-catcher",
        f"-d:{index}",  # "-d <x>" would select by serial, not index
        "-o", "5",  # JSON Full: decoded fields (4 = sparse, "JSON" is rejected)
    ]


_COMMANDS = {"adsb": _adsb_command, "ais": _ais_command}


def _ais_reader(proc: subprocess.Popen) -> None:
    """
    Consume AIS-catcher's stdout, one JSON message per line, and keep the
    latest report per mmsi. Field names (mmsi/lat/lon/speed/course or
    heading/shipname or name) are believed correct from AIS-catcher's
    published JSON output docs but UNVERIFIED against a real capture in
    this session — same caveat as dump1090's aircraft.json mapping.
    Malformed/partial lines (e.g. static-data-only messages with no
    position) are skipped rather than raising, since dropping one line must
    never kill the reader thread.
    """
    if not proc.stdout:
        return
    for line in proc.stdout:
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mmsi = msg.get("mmsi")
        if not mmsi:
            continue
        # AIS-catcher emits separate message TYPES per mmsi — static data
        # (name, no position) and position reports (lat/lon, no name) arrive
        # as distinct lines. Merge onto the existing entry, only overwriting
        # a field the new message actually carries, so a position-only
        # report doesn't blank out a name learned from an earlier message.
        name = (msg.get("shipname") or msg.get("name") or "").strip() or None
        heading = msg.get("heading") if msg.get("heading") is not None else msg.get("course")
        updates = {
            "mmsi": str(mmsi),
            "name": name,
            "lat": msg.get("lat"),
            "lon": msg.get("lon"),
            "speed_kt": msg.get("speed"),
            "heading_deg": heading,
        }
        with _ais_lock:
            existing = _ais_vessels.get(str(mmsi), {})
            for key, value in updates.items():
                if value is not None:
                    existing[key] = value
            _ais_vessels[str(mmsi)] = existing


def is_running(mode: str) -> bool:
    proc = _procs.get(mode)
    return proc is not None and proc.poll() is None


def running() -> List[str]:
    return [m for m in MODES if is_running(m)]


def _start_one(mode: str, candidates: Optional[List[int]] = None) -> bool:
    """Start one decoder on the first free SDR among `candidates` (default:
    every index). False when none is free."""
    if mode not in _COMMANDS:
        raise ValueError(f"Unknown secondary SDR mode: {mode!r}")
    if is_running(mode):
        return True
    if mode == "ais":
        with _ais_lock:
            _ais_vessels.clear()

    needs_stdout = mode == "ais"
    for index in candidates if candidates is not None else range(MAX_SDR_INDEX):
        if index in {_indices[m] for m in running() if m in _indices}:
            continue
        try:
            proc = subprocess.Popen(
                _COMMANDS[mode](index),
                preexec_fn=os.setsid,
                stdout=subprocess.PIPE if needs_stdout else None,
                text=True if needs_stdout else None,
                bufsize=1 if needs_stdout else -1,
            )
        except Exception as e:
            LOGGER.error(f"Failed to start secondary SDR decoder mode={mode!r}: {e}")
            return False
        try:
            proc.wait(timeout=_STARTUP_GRACE_S)
            LOGGER.info(f"Secondary SDR decoder mode={mode!r} could not use SDR index {index}, trying next")
            continue
        except subprocess.TimeoutExpired:
            pass
        if needs_stdout:
            threading.Thread(target=_ais_reader, args=(proc,), daemon=True).start()
        _procs[mode] = proc
        _indices[mode] = index
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        _pgid_file(mode).write_text(str(proc.pid))
        LOGGER.info(f"Started secondary SDR decoder mode={mode!r} on SDR index {index} pid={proc.pid}")
        return True

    LOGGER.warning(f"Secondary SDR decoder mode={mode!r}: no free SDR left (candidates={candidates})")
    return False


def _stop_one(mode: str) -> None:
    proc = _procs.pop(mode, None)
    _indices.pop(mode, None)
    if proc is not None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    _pgid_file(mode).unlink(missing_ok=True)


def start(mode: str) -> bool:
    with _lock:
        return _start_one(mode)


def stop(mode: Optional[str] = None) -> None:
    with _lock:
        for m in [mode] if mode else list(_procs):
            _stop_one(m)


def _candidates(mode: str, pins: Dict[str, str], reserved: List[str], devs: List[Dict[str, Any]]) -> List[int]:
    """SDR indices `mode` may use. A pinned mode gets exactly its dongle; an
    unpinned one gets any dongle that isn't op25's (reserved) or pinned to
    another service. Without enumeration, fall back to probing every index."""
    if not devs:
        return [] if pins.get(mode) else list(range(MAX_SDR_INDEX))
    if pins.get(mode):
        idx = _index_of(pins[mode], devs)
        return [] if idx is None else [idx]
    # A reserved serial shared by several dongles can't say which one OP25
    # holds; excluding it would exclude them all (Toughny, node-26#53). OP25's
    # dongle is claimed, so a decoder that tries it fails to open and moves on.
    serials = [d["serial"] for d in devs]
    taken = {s for s in reserved if serials.count(s) == 1} | {s for m, s in pins.items() if m != mode and s}
    return [d["index"] for d in devs if d["serial"] not in taken]


def apply(priority: List[str], pins: Optional[Dict[str, str]] = None,
          reserved: Optional[List[str]] = None) -> List[str]:
    """Run decoders in priority order until SDRs run out; stop everything else.

    `pins` maps a mode to the serial of the dongle carrying its antenna;
    `reserved` lists serials no decoder may touch (op25's). Pins only bind
    enabled modes — a disabled service's dongle is free for the others.
    Unchanged when the right decoders already run on allowed dongles, so
    re-applying the same settings is a no-op rather than a restart.
    """
    for m in priority:
        if m not in _COMMANDS:
            raise ValueError(f"Unknown secondary SDR mode: {m!r}")
    global _last_policy
    all_pins = {m: s for m, s in (pins or {}).items() if s}
    pins = {m: s for m, s in all_pins.items() if m in priority}
    reserved = [s for s in (reserved or []) if s]
    with _lock:
        # Boot: the first apply() is the first time pins are known. Every pin
        # is protected here, enabled service or not, so none is ever orphaned.
        _last_policy = (all_pins, reserved)
        anchor_serials(all_pins, reserved)
        devs = devices()
        for m in running():
            if m not in priority or _indices.get(m) not in _candidates(m, pins, reserved, devs):
                _stop_one(m)
        for i, m in enumerate(priority):
            if m in running():
                continue
            cands = _candidates(m, pins, reserved, devs)
            if _start_one(m, cands):
                continue
            # Out of free dongles: take one from the lowest-priority decoder
            # holding a dongle this mode may use, which then gets its own turn.
            lower = [x for x in priority[i + 1:] if x in running() and _indices.get(x) in cands]
            if lower:
                _stop_one(lower[-1])
                _start_one(m, cands)
        return running()


def devices() -> List[Dict[str, Any]]:
    """Every RTL-SDR on the node with its USB serial — readable even while a
    dongle is claimed (op25's included), since it doesn't open the device.
    Cheap dongles often ship with the same serial (00000001); those are
    flagged, because pinning a service to a shared serial is ambiguous."""
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("rtlsdr") or "librtlsdr.so.0")
        lib.rtlsdr_get_device_name.restype = ctypes.c_char_p
        out = []
        for i in range(lib.rtlsdr_get_device_count()):
            manufact, product, serial = (ctypes.create_string_buffer(256) for _ in range(3))
            lib.rtlsdr_get_device_usb_strings(i, manufact, product, serial)
            out.append({
                "index": i,
                "serial": serial.value.decode(errors="replace") or None,
                "name": (lib.rtlsdr_get_device_name(i) or b"").decode(errors="replace"),
            })
    except Exception as e:
        LOGGER.warning(f"SDR enumeration failed: {e}")
        return []
    serials = [d["serial"] for d in out]
    for d in out:
        d["duplicate_serial"] = d["serial"] is not None and serials.count(d["serial"]) > 1
    return out


# ── Serial anchoring ─────────────────────────────────────────────────────────
# Cheap dongles ship with the same serial (00000001), and two identical
# serials can't be told apart, so pinning breaks. On boot and whenever a dongle
# is plugged in, any FREE dongle whose serial doesn't carry the anchor gets a
# unique one written to its EEPROM (e.g. DRB3F9A1C). Guards:
#   * only a dongle nobody holds: rtl_eeprom can't open one that OP25 or a
#     decoder has claimed, and that failure is what keeps us off it;
#   * never a serial a service is pinned to, or OP25's own while it is
#     unique: rewriting would silently break that pin;
#   * once per dongle per container run: a dongle whose EEPROM won't take the
#     write is left alone, never retried in a loop.
ANCHOR = "DRB"
_ANCHOR_RE = re.compile(r"^DRB[0-9A-F]{6}$")
_RTL_USB_IDS = {("0bda", "2838"), ("0bda", "2832")}
_SYS_USB = Path("/sys/bus/usb/devices")
_HOTPLUG_POLL_S = 5.0
_REENUMERATE_S = 3.0
_anchor_tried: set = set()          # old serial + index already attempted
_last_policy: Optional[tuple] = None  # (pins, reserved) from the last apply()


def _new_anchor(taken: set) -> str:
    while True:
        s = f"{ANCHOR}{secrets.token_hex(3).upper()}"
        if s not in taken:
            return s


def _eeprom(index: int, new_serial: Optional[str] = None) -> Optional[str]:
    """Read the serial in a dongle's EEPROM via rtl_eeprom; with `new_serial`,
    write it and return what a separate read-back then finds. None when the
    dongle can't be opened (usually another process holds it) or the tool failed.

    rtl_eeprom's exit code is NOT a success signal: a plain read that dumps the
    whole EEPROM exits 1 (node-26#53 — every anchor attempt in 1.1.9-1.1.12
    was discarded on that). Success is the dump itself: a "Serial number:" line
    and no open/claim error."""
    def run(args: List[str]) -> Optional[str]:
        try:
            r = subprocess.run(["rtl_eeprom", "-d", str(index)] + args, input="y\n",
                               capture_output=True, text=True, timeout=20)
        except Exception as e:
            LOGGER.warning(f"rtl_eeprom on SDR {index} failed to run: {e}")
            return None
        out = r.stdout + r.stderr
        m = re.findall(r"Serial number:\s*(\S+)", out)
        if not m or re.search(r"(?i)failed to open|usb_claim_interface|error writing|no supported devices", out):
            tail = " | ".join(ln for ln in out.strip().splitlines() if ln.strip())[-300:]
            LOGGER.warning(f"rtl_eeprom on SDR {index} failed (rc={r.returncode}): {tail}")
            return None
        return m[0]   # the current config is printed first

    if new_serial is None:
        return run([])
    if run(["-s", new_serial]) is None:
        return None
    return run([])


def _reenumerate(old_serial: str) -> None:
    """Make the kernel re-read a rewritten dongle's descriptors (a soft
    unplug/replug through sysfs). Only dongles with the old serial that no
    process has claimed are touched, so OP25's live dongle is never reset."""
    for dev in _SYS_USB.glob("[0-9]*"):
        try:
            if ":" in dev.name:
                continue
            ids = ((dev / "idVendor").read_text().strip(), (dev / "idProduct").read_text().strip())
            if ids not in _RTL_USB_IDS or (dev / "serial").read_text().strip() != old_serial:
                continue
            drivers = {(i / "driver").resolve().name for i in dev.glob(dev.name + ":*") if (i / "driver").exists()}
            if "usbfs" in drivers:       # claimed through libusb — in use
                continue
            (dev / "authorized").write_text("0")
            time.sleep(0.5)
            (dev / "authorized").write_text("1")
        except Exception as e:
            LOGGER.warning(f"Could not re-enumerate USB device {dev.name}: {e}")


def anchor_serials(pins: Dict[str, str], reserved: List[str],
                   devs: Optional[List[Dict[str, Any]]] = None) -> List[str]:
    """Give every free, un-anchored, unpinned dongle a unique anchored serial.
    Returns the new serials written. Callers hold _lock."""
    devs = devices() if devs is None else devs
    serials = [d["serial"] for d in devs]
    protected = {s for s in pins.values() if s} | {s for s in reserved if s and serials.count(s) == 1}
    busy = {_indices[m] for m in running() if m in _indices}
    written = []
    for d in devs:
        old = d["serial"] or ""
        key = (old, d["index"])
        if _ANCHOR_RE.match(old) or old in protected or d["index"] in busy or key in _anchor_tried:
            continue
        _anchor_tried.add(key)
        if _eeprom(d["index"]) is None:  # held by OP25 (or unreadable) — leave it
            if serials.count(old) > 1:
                LOGGER.warning(f"SDR {d['index']} (shared serial {old!r}) could not be opened to anchor — "
                               "in use by another process, or rtl_eeprom failed")
            continue
        new = _new_anchor(set(serials) | set(written))
        if _eeprom(d["index"], new) != new:
            LOGGER.warning(f"SDR {d['index']} (serial {old!r}) did not take anchored serial {new} — leaving it")
            continue
        LOGGER.info(f"SDR {d['index']}: serial {old!r} -> {new} (anchored)")
        written.append(new)
        _reenumerate(old)
    if written:
        time.sleep(_REENUMERATE_S)
    return written


def _hotplug_watcher() -> None:
    """Re-run anchoring when the set of dongles changes. Waits for the first
    apply(), which carries the pins/reserved needed to anchor safely."""
    seen = None
    while True:
        try:
            devs = devices()
            now = sorted((d["index"], d["serial"]) for d in devs)
            if _last_policy is not None and now != seen:
                with _lock:
                    _anchor_tried.clear()   # a plugged-in dongle gets its own try
                    if anchor_serials(*_last_policy, devs=devs):
                        now = sorted((d["index"], d["serial"]) for d in devices())
                seen = now
        except Exception as e:
            LOGGER.warning(f"SDR hotplug watcher: {e}")
        time.sleep(_HOTPLUG_POLL_S)


def start_hotplug_watcher() -> None:
    threading.Thread(target=_hotplug_watcher, name="sdr-hotplug", daemon=True).start()


def _index_of(serial: str, devs: List[Dict[str, Any]]) -> Optional[int]:
    """Index of a uniquely-identified serial; None if absent or ambiguous."""
    matches = [d["index"] for d in devs if d["serial"] == serial]
    return matches[0] if len(matches) == 1 else None


def status() -> Dict[str, Any]:
    devs = devices()
    by_index = {d["index"]: d["serial"] for d in devs}
    return {
        "running": [
            {"mode": m, "sdr_index": _indices.get(m), "serial": by_index.get(_indices.get(m))} for m in running()
        ],
        "sdr_count": len(devs) if devs else None,
        "devices": devs,
    }


def _altitude(a: Dict[str, Any]) -> Optional[int]:
    alt = a.get("alt_baro", a.get("altitude"))
    if alt == "ground":
        return 0
    return alt if isinstance(alt, (int, float)) else None


def _read_adsb_snapshot() -> List[Dict[str, Any]]:
    """
    Map readsb's aircraft.json (--write-json output) to the server's
    telemetry schema. readsb uses the dump1090-fa field names: alt_baro (int,
    or the string "ground"), gs, track. Older dump1090 forks used
    altitude/speed, kept as a fallback.
    """
    path = ADSB_JSON_DIR / "aircraft.json"
    try:
        raw = json.loads(path.read_text())
    except Exception:
        return []

    out = []
    for a in raw.get("aircraft", []):
        icao = a.get("hex")
        if not icao:
            continue
        out.append({
            "icao": icao.upper(),
            "callsign": (a.get("flight") or "").strip() or None,
            "lat": a.get("lat"),
            "lon": a.get("lon"),
            "altitude_ft": _altitude(a),
            "ground_speed_kt": a.get("gs", a.get("speed")),
            "track_deg": a.get("track"),
        })
    return out


def data() -> Dict[str, Any]:
    with _ais_lock:
        vessels = list(_ais_vessels.values()) if is_running("ais") else []
    return {
        "running": running(),
        "aircraft": _read_adsb_snapshot() if is_running("adsb") else [],
        "vessels": vessels,
    }
