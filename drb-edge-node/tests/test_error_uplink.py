import logging

from app.internal import error_ring
from app.internal.error_uplink import ErrorUplink


def _ring():
    r = error_ring.ErrorRing("t")
    lg = logging.getLogger("t-ring")
    lg.addHandler(r)
    lg.propagate = False
    return r, lg


def test_ring_folds_repeats_and_ignores_info():
    r, lg = _ring()
    lg.info("noise")
    for _ in range(5):
        lg.warning("rtl_eeprom failed on SDR 1")
    snap = r.since(0)
    assert len(snap["entries"]) == 1
    assert snap["entries"][0]["count"] == 5


def test_ring_redacts_credentials():
    r, lg = _ring()
    lg.error("upload failed api_key=abcd1234efgh Authorization: Bearer xyzxyzxyz123")
    msg = r.since(0)["entries"][0]["msg"]
    assert "abcd1234efgh" not in msg and "xyzxyzxyz123" not in msg


def test_ring_caps_entries():
    r, lg = _ring()
    for i in range(error_ring.MAX_ENTRIES + 50):
        lg.warning(f"distinct {i}")
    assert len(r.since(0)["entries"]) == error_ring.MAX_ENTRIES


class _Mqtt:
    def __init__(self, up):
        self.is_connected = up
        self.sent = []

    def publish_logs(self, p):
        self.sent.append(p)


def test_uplink_holds_while_offline_then_sends_once():
    r, lg = _ring()
    lg.error("boom")
    u = ErrorUplink()
    u._take("t", r.since(0))
    off = _Mqtt(False)
    assert u.flush(off) == 0 and not off.sent
    on = _Mqtt(True)
    assert u.flush(on) == 1
    assert on.sent[0]["entries"][0]["msg"] == "boom"
    u._take("t", r.since(0))           # nothing new since last seq
    assert u.flush(on) == 0


def test_uplink_rereads_after_container_restart():
    u = ErrorUplink()
    u._seq["op25"] = 500
    u._take("op25", {"seq": 2, "entries": [
        {"source": "op25", "level": "ERROR", "logger": "x", "msg": "m", "count": 1,
         "first_ts": 1, "last_ts": 1, "seq": 2}]})
    assert len(u._pending) == 1
