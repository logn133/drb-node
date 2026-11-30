"""In-memory ring of this process's WARNING+ log records (node-26#53).

Field nodes have no shell access from C2 — MQTT is the only link — so a fault
that only reaches `docker logs` is invisible. Every container installs this
handler on the root logger; edge-node drains its own ring and the op25 /
secondary-sdr rings (over their local HTTP APIs) and ships them to C2.

Identical messages are folded into one entry with a count, so a crash loop
costs one slot, not the whole ring. This file is copied verbatim into each
container (they share no package) — keep the copies identical.
"""
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List

MAX_ENTRIES = 200
MAX_MSG_CHARS = 1000

# Never ship a credential that a log line happens to echo.
_REDACT = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[redacted]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|passwd|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]{4,}"),
     r"\1[redacted]"),
    (re.compile(r"(?i)(://[^/\s:@]+:)[^@\s/]+@"), r"\1[redacted]@"),
]


def redact(text: str) -> str:
    for pat, rep in _REDACT:
        text = pat.sub(rep, text)
    return text


class ErrorRing(logging.Handler):
    def __init__(self, source: str):
        super().__init__(level=logging.WARNING)
        self.source = source
        self._lock = threading.Lock()
        self._seq = 0
        self._entries: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                exc = record.exc_info[1]
                msg = f"{msg} | {type(exc).__name__}: {exc}"
            msg = redact(msg)[:MAX_MSG_CHARS]
            key = (record.levelname, record.name, msg)
            now = time.time()
            with self._lock:
                self._seq += 1
                e = self._entries.pop(key, None)
                if e is None:
                    e = {"source": self.source, "level": record.levelname, "logger": record.name,
                         "msg": msg, "count": 0, "first_ts": now}
                e["count"] += 1
                e["last_ts"] = now
                e["seq"] = self._seq
                self._entries[key] = e          # most recent at the end
                while len(self._entries) > MAX_ENTRIES:
                    self._entries.popitem(last=False)
        except Exception:
            pass                                 # a log handler must never raise

    def since(self, seq: int) -> Dict[str, Any]:
        """Entries changed after `seq` (oldest first) and the current seq."""
        with self._lock:
            out: List[Dict[str, Any]] = [dict(e) for e in self._entries.values() if e["seq"] > seq]
            return {"seq": self._seq, "entries": out}


_ring: Dict[str, ErrorRing] = {}


def install(source: str) -> ErrorRing:
    """Attach the ring to the root logger once per process."""
    if source not in _ring:
        h = ErrorRing(source)
        logging.getLogger().addHandler(h)
        _ring[source] = h
    return _ring[source]
