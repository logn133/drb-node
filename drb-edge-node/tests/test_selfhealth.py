import time

from app.internal import selfhealth as sh


def facts(**kw):
    now = time.time()
    base = {"now": now, "last_voice_epoch": now - 12, "last_call_epoch": now - 300, "recorder_capturing": True,
            "console": {"last_poll_epoch": now - 1, "trunk": [{"last_tsbk": now - 2}]},
            "conventional": [], "sdr_serials": ["00000001"], "process_uptime_s": 50}
    base.update(kw)
    return base


def test_payload_shape_and_units():
    out = sh.build_telemetry(facts())
    assert out["last_audio_age_s"] == 12 and out["last_call_age_s"] == 300
    assert out["decode"]["control_channel_locked"] is True
    assert out["sdr_serials_now"] == ["00000001"]
    for k in ("cpu_temp_c", "op25_health", "self_heal_events", "decode", "recorder_capturing"):
        assert k in out
    assert "throttled_flags" not in out and "clock_offset_s" not in out   # x86: omitted, not faked


def test_never_heard_audio_is_none_not_zero():
    out = sh.build_telemetry(facts(last_voice_epoch=None, last_call_epoch=None))
    assert out["last_audio_age_s"] is None and out["last_call_age_s"] is None


def test_tsbk_stale_means_unlocked_and_analog_is_none():
    now = time.time()
    out = sh.build_telemetry(facts(console={"trunk": [{"last_tsbk": now - 60}]}))
    assert out["decode"]["control_channel_locked"] is False
    assert sh.build_telemetry(facts(console={}))["decode"]["control_channel_locked"] is None


def test_throttle_decode_and_clock_carried():
    out = sh.build_telemetry(facts(throttled=0x50005, clock_offset_s=1.5))
    assert "undervoltage_now" in out["throttled_flags"] and "throttled_occurred" in out["throttled_flags"]
    assert out["clock_offset_s"] == 1.5


def test_throttled_skipped_on_x86(monkeypatch):
    monkeypatch.setattr(sh.platform, "machine", lambda: "x86_64")
    called = []
    monkeypatch.setattr(sh.subprocess, "run", lambda *a, **k: called.append(1))
    assert sh.read_throttled() is None and not called


def test_edge_healthy_predicate():
    assert sh.edge_healthy(True, True, True)
    assert not sh.edge_healthy(False, False, True)
    assert not sh.edge_healthy(True, True, False)
    assert sh.edge_healthy(True, False, False)      # standalone node, no C2


def test_tracker_reports_each_transition_once(monkeypatch):
    msgs = []
    monkeypatch.setattr(sh.logger, "warning", msgs.append)
    t = sh._Tracker()
    t.observe({"healthy": True})
    t.observe({"healthy": False, "problems": ["liquidsoap not running"]})
    t.observe({"healthy": False, "problems": ["liquidsoap not running"]})
    t.observe({"healthy": True})
    assert len(msgs) == 2 and t.events == 2
