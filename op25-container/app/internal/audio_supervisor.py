"""Audio-chain supervisor for the op25 container (WP-6, node-26#40).

Replaces the bare `wait $MULTI_RX_PID` in run_multi-rx_service.sh. node-002's
Liquidsoap sat defunct from Dec 02 while multi_rx looked fine and the audio
was silent for days; nothing noticed because only multi_rx was waited on.

Policy (fail SAFE — a bug here must never restart-loop a healthy node):
  * multi_rx exits  -> stop liquidsoap and exit with its code (unchanged: the
    op25 API then reports "crashed", edge-node's own logic decides what next).
  * liquidsoap dies (exited, killed, or defunct) -> restart ONLY liquidsoap,
    after a backoff (5s, 15s, 60s, 300s, ...), at most MAX_RESTARTS_PER_HOUR in
    any rolling hour. Over the cap it stops restarting, reports GAVE_UP and
    leaves multi_rx running.
  * a liquidsoap that stayed up STABLE_AFTER_S resets the backoff ladder.
  * every action is appended to the state file (read by main.py /op25/health
    and shipped to C2 through the WARNING+ error uplink, node-26#53).
Nothing here probes audio levels or kills a *running* process: a silent sink
is reported by the checkin (last_audio_age_s), never "fixed" by a restart.

Run as: python audio_supervisor.py <config.json>   (cwd = OP25 apps dir)
"""
import json
import os
import signal
import subprocess
import sys
import time
from collections import deque
from typing import Callable, Deque, List, Optional

STATE_FILE = "/tmp/drb_audio_supervisor.json"
BACKOFF_S = (5, 15, 60, 300)
MAX_RESTARTS_PER_HOUR = 5
STABLE_AFTER_S = 600
POLL_S = 2.0
MAX_EVENTS = 50


class RestartGovernor:
    """Pure decision logic: may we restart now, and when?"""

    def __init__(self, backoff=BACKOFF_S, max_per_hour: int = MAX_RESTARTS_PER_HOUR,
                 stable_after: float = STABLE_AFTER_S):
        self.backoff = backoff
        self.max_per_hour = max_per_hour
        self.stable_after = stable_after
        self.history: Deque[float] = deque()   # restart timestamps, rolling hour
        self.streak = 0
        self.gave_up = False
        self.total_restarts = 0

    def on_death(self, now: float, started_at: Optional[float]) -> Optional[float]:
        """Liquidsoap is dead. Return the delay before restarting, or None = give up."""
        if started_at is not None and now - started_at >= self.stable_after:
            self.streak = 0
        while self.history and now - self.history[0] > 3600:
            self.history.popleft()
        if len(self.history) >= self.max_per_hour:
            self.gave_up = True
            return None
        delay = self.backoff[min(self.streak, len(self.backoff) - 1)]
        self.streak += 1
        self.history.append(now + delay)
        self.total_restarts += 1
        return float(delay)


def _proc_dead(p: "subprocess.Popen") -> bool:
    """poll() reaps a zombie child, so a defunct liquidsoap reads as dead here."""
    return p.poll() is not None


class Supervisor:
    def __init__(self, config_file: str, clock: Callable[[], float] = time.time,
                 spawn_multi: Optional[Callable] = None, spawn_liq: Optional[Callable] = None,
                 state_file: str = STATE_FILE):
        self.config_file = config_file
        self.clock = clock
        self.state_file = state_file
        self.spawn_multi = spawn_multi or (lambda: subprocess.Popen(["./multi_rx.py", "-v", "1", "-c", config_file]))
        self.spawn_liq = spawn_liq or (lambda: subprocess.Popen(["liquidsoap", "/configs/op25.liq"]))
        self.gov = RestartGovernor()
        self.events: List[dict] = []
        self.seq = 0
        self.multi = None
        self.liq = None
        self.liq_started: Optional[float] = None
        self.restart_at: Optional[float] = None

    def event(self, level: str, msg: str) -> None:
        self.seq += 1
        self.events.append({"seq": self.seq, "ts": self.clock(), "level": level, "msg": msg})
        del self.events[:-MAX_EVENTS]
        self.write_state()

    def write_state(self) -> None:
        state = {
            "updated": self.clock(),
            "liquidsoap_running": self.liq is not None and not _proc_dead(self.liq),
            "multi_rx_running": self.multi is not None and self.multi.poll() is None,
            "liquidsoap_restarts": self.gov.total_restarts,
            "restart_pending": self.restart_at is not None,
            "gave_up": self.gov.gave_up,
            "events": self.events,
        }
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, self.state_file)
        except OSError:
            pass  # state is advisory; never let it stop the supervisor

    def start(self) -> None:
        self.multi = self.spawn_multi()
        self.liq = self.spawn_liq()
        self.liq_started = self.clock()
        self.write_state()

    def tick(self) -> Optional[int]:
        """One poll. Returns an exit code when the supervisor should exit."""
        now = self.clock()
        rc = self.multi.poll()
        if rc is not None:
            self.event("WARNING", f"multi_rx exited (code {rc}) - stopping liquidsoap.")
            self.stop_liq()
            return rc
        if self.liq is not None and _proc_dead(self.liq):
            code = self.liq.returncode
            self.liq = None
            delay = self.gov.on_death(now, self.liq_started)
            if delay is None:
                self.event("ERROR", "liquidsoap died again and the hourly restart cap "
                           f"({self.gov.max_per_hour}) is used up - NOT restarting; audio is down "
                           "until OP25 is restarted.")
            else:
                self.restart_at = now + delay
                self.event("WARNING", f"liquidsoap died (code {code}); restarting in {int(delay)}s "
                           f"(restart #{self.gov.total_restarts}).")
        elif self.liq is None and self.restart_at is not None and now >= self.restart_at:
            self.restart_at = None
            try:
                self.liq = self.spawn_liq()
                self.liq_started = now
                self.event("WARNING", "liquidsoap restarted by the audio supervisor.")
            except Exception as e:  # could not even exec: count it as a death
                delay = self.gov.on_death(now, None)
                if delay is None:
                    self.event("ERROR", f"liquidsoap restart failed ({e}); cap reached, giving up.")
                else:
                    self.restart_at = now + delay
                    self.event("ERROR", f"liquidsoap restart failed ({e}); retry in {int(delay)}s.")
        return None

    def stop_liq(self) -> None:
        if self.liq is not None and self.liq.poll() is None:
            self.liq.terminate()
        self.liq = None
        self.write_state()

    def run(self) -> int:
        self.start()

        def _term(*_):
            for p in (self.multi, self.liq):
                if p is not None and p.poll() is None:
                    p.terminate()
            self.event("INFO", "supervisor got SIGTERM; children terminated.")
            sys.exit(0)
        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
        errors = 0
        while True:
            try:
                rc = self.tick()
                errors = 0
            except Exception as e:  # a supervisor bug must not take down the decoder
                errors += 1
                self.event("ERROR", f"audio supervisor tick failed: {e!r}")
                rc = None
                if errors >= 5:     # degrade to the legacy behaviour: just wait on multi_rx
                    self.event("ERROR", "audio supervisor disabled after repeated faults; waiting on multi_rx only.")
                    return self.multi.wait()
            if rc is not None:
                return rc
            time.sleep(POLL_S)


if __name__ == "__main__":
    cfg = sys.argv[1] if len(sys.argv) > 1 else "/configs/active.cfg.json"
    sys.exit(Supervisor(cfg).run())
