"""Audio supervisor + op25 health predicates (WP-6). No OP25/GNU Radio needed."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app", "internal"))

import audio_health  # noqa: E402
import audio_supervisor as sup  # noqa: E402


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def die(self, code=1):
        self.returncode = code


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def make(tmp_path):
    clock, procs = Clock(), []

    def spawn():
        p = FakeProc()
        procs.append(p)
        return p
    s = sup.Supervisor("cfg", clock=clock, spawn_multi=spawn, spawn_liq=spawn, state_file=str(tmp_path / "s.json"))
    s.start()
    return s, clock, procs


def test_healthy_node_is_never_touched(tmp_path):
    s, clock, procs = make(tmp_path)
    for _ in range(1000):
        clock.t += 5
        assert s.tick() is None
    assert len(procs) == 2 and s.gov.total_restarts == 0


def test_dead_liquidsoap_restarted_after_backoff(tmp_path):
    s, clock, procs = make(tmp_path)
    procs[1].die(-9)
    s.tick()
    assert len(procs) == 2 and s.restart_at == clock.t + 5   # not instant
    clock.t += 4
    s.tick()
    assert len(procs) == 2
    clock.t += 2
    s.tick()
    assert len(procs) == 3 and s.liq is procs[2]
    assert any("restarted" in e["msg"] for e in s.events)


def test_flapping_hits_hourly_cap_then_gives_up(tmp_path):
    s, clock, procs = make(tmp_path)
    for _ in range(sup.MAX_RESTARTS_PER_HOUR):
        s.liq.die(1)
        s.tick()
        clock.t += 301
        s.tick()
    assert s.liq is not None and s.gov.total_restarts == sup.MAX_RESTARTS_PER_HOUR
    spawned = len(procs)
    s.liq.die(1)
    s.tick()
    assert s.gov.gave_up and s.liq is None and s.restart_at is None
    clock.t += 10000
    s.tick()
    assert len(procs) == spawned            # storm stopped: no more spawns
    assert s.events[-1]["level"] == "ERROR"


def test_backoff_ladder_grows_and_resets_when_stable():
    g = sup.RestartGovernor()
    assert [g.on_death(0, 0) for _ in range(3)] == [5, 15, 60]
    g2 = sup.RestartGovernor()
    g2.on_death(0, 0)
    g2.on_death(10, 0)
    assert g2.on_death(10 + sup.STABLE_AFTER_S + 1, 10) == 5   # ran stable: ladder reset


def test_cap_window_rolls(tmp_path):
    g = sup.RestartGovernor(max_per_hour=2)
    assert g.on_death(0, 0) is not None and g.on_death(1, 0) is not None
    assert g.on_death(2, 0) is None
    g.gave_up = False
    assert g.on_death(4000, 0) is not None


def test_multi_rx_exit_stops_liquidsoap_and_returns_code(tmp_path):
    s, clock, procs = make(tmp_path)
    procs[0].die(3)
    assert s.tick() == 3
    assert procs[1].terminated


def test_spawn_failure_counts_and_cap_applies(tmp_path):
    s, clock, procs = make(tmp_path)
    s.spawn_liq = lambda: (_ for _ in ()).throw(OSError("no liquidsoap"))
    procs[1].die(1)
    for _ in range(40):
        clock.t += 400
        s.tick()
    assert s.gov.gave_up


def test_health_predicates():
    ok = {"multi_rx": True, "liquidsoap": True, "defunct": []}
    assert audio_health.evaluate(True, ok, None)["healthy"]
    assert audio_health.evaluate(False, {"multi_rx": False, "liquidsoap": False, "defunct": []}, None)["healthy"]
    bad = audio_health.evaluate(True, {"multi_rx": True, "liquidsoap": False, "defunct": ["liquidsoap"]}, None)
    assert not bad["healthy"] and len(bad["problems"]) == 2
    gave = audio_health.evaluate(True, ok, {"gave_up": True, "liquidsoap_restarts": 5})
    assert not gave["healthy"] and gave["gave_up"] and gave["liquidsoap_restarts"] == 5
