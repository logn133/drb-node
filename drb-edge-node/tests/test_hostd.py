"""Remote-ops WP-1 — scripts/drb-hostd.sh (root host agent) and hostd_client.

Runs the real script against stub systemctl/docker/etc on PATH and a temp
install dir, checking the allowlist, injection handling, rate limits and the
reboot boot-loop guard.
"""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "drb-hostd.sh"

pytestmark = pytest.mark.skipif(
    not (SCRIPT.exists() and shutil.which("bash") and shutil.which("jq") and shutil.which("flock")),
    reason="needs scripts/ plus bash, jq, flock",
)

STUB = '#!/usr/bin/env bash\necho "$(basename "$0") $*" >> "$STUBLOG"\nexit 0\n'


@pytest.fixture
def env(tmp_path):
    inst = tmp_path / "inst"
    (inst / "configs/hostd/requests").mkdir(parents=True)
    conf = tmp_path / "updater.conf"
    conf.write_text(f"INSTALL_DIR={inst}\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for n in ("systemctl", "docker", "journalctl", "dmesg", "lsusb", "apt-get", "chattr", "sync", "sleep"):
        p = bindir / n
        p.write_text(STUB)
        p.chmod(0o755)
    state = tmp_path / "state"
    sysfs = tmp_path / "usb"
    up = tmp_path / "uptime"
    up.write_text("100000.00 1.0\n")
    log = tmp_path / "stub.log"
    log.write_text("")
    e = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", STUBLOG=str(log),
             DRB_HOSTD_CONF=str(conf), DRB_HOSTD_STATE=str(state), DRB_HOSTD_SYSFS=str(sysfs),
             DRB_HOSTD_UPTIME=str(up), DRB_HOSTD_LOCK=str(tmp_path / "lock"),
             DRB_HOSTD_UPDATER_LOCK=str(tmp_path / "updlock"), DRB_HOSTD_USB_DELAY="0")
    return dict(e=e, req=inst / "configs/hostd/requests", out=state / "out", inst=inst, log=log,
                state=state, sysfs=sysfs, uptime=up)


def run(env):
    return subprocess.run(["bash", str(SCRIPT)], env=env["e"], capture_output=True, text=True, timeout=60)


def req(env, rid, text, age=0):
    p = env["req"] / f"{rid}.req"
    p.write_text(text)
    if age:
        t = time.time() - age
        os.utime(p, (t, t))
    return p


def res(env, rid):
    return json.loads((env["out"] / f"{rid}.json").read_text())


def calls(env):
    return env["log"].read_text()


def test_diagnostics_ok_and_capped(env):
    req(env, "diag00001", "verb=diagnostics\n")
    assert run(env).returncode == 0
    r = res(env, "diag00001")
    assert r["status"] == "ok" and r["artifact"] == "diag-diag00001.txt"
    assert (env["out"] / r["artifact"]).stat().st_size <= 262144
    assert not (env["req"] / "diag00001.req").exists()


@pytest.mark.parametrize("text", [
    "verb=rm\n", "verb=reboot\narg=; reboot\n", "verb=restart-service\narg=op25;id\n",
    "verb=restart-service\narg=$(id)\n", "verb=restart-service\narg=nginx\n",
    "verb=diagnostics\nextra=1\n", "verb=reboot\nverb=reboot\n", "verb=clean\narg=../../etc\n",
    "verb=usb-reset\narg=0bda:ffff\n", "verb=usb-reset\narg=1234:5678\n", "verb=reboot\narg=now\n",
    "verb=diagnostics\n" + "a" * 600, "verb=`id`\n", "verb=reboot\n&& id\n",
])
def test_rejects_injection_and_non_allowlist(env, text):
    req(env, "evil0001", text)
    run(env)
    assert res(env, "evil0001")["status"] == "rejected"
    assert "systemctl" not in calls(env) and "docker compose" not in calls(env)
    assert not (env["req"] / "evil0001.req").exists()


def test_bad_names_and_symlinks_dropped(env, tmp_path):
    (env["req"] / "../../../x;y.req").parent.mkdir(exist_ok=True)
    (env["req"] / "ab.req").write_text("verb=reboot\n")        # id too short
    (env["req"] / "noext12345").write_text("verb=reboot\n")     # wrong extension
    target = tmp_path / "secret"
    target.write_text("verb=reboot\n")
    os.symlink(target, env["req"] / "link00001.req")
    run(env)
    assert "systemctl" not in calls(env)
    assert not list(env["req"].iterdir())
    assert res(env, "link00001")["status"] == "rejected"


def test_restart_service_allowlisted(env):
    req(env, "rs000001", "verb=restart-service\narg=op25\n")
    run(env)
    assert res(env, "rs000001")["status"] == "ok"
    assert "docker compose" in calls(env) and "restart op25" in calls(env)


def test_expired_and_replay(env):
    req(env, "old00001", "verb=reboot\n", age=3600)
    run(env)
    assert res(env, "old00001")["status"] == "expired"
    assert "systemctl" not in calls(env)
    req(env, "old00001", "verb=reboot\n")
    run(env)
    assert "systemctl" not in calls(env)  # replay dropped, result kept


def test_rate_limit_per_verb(env):
    req(env, "dg000001", "verb=diagnostics\n")
    run(env)
    req(env, "dg000002", "verb=diagnostics\n")
    run(env)
    assert res(env, "dg000001")["status"] == "ok"
    assert res(env, "dg000002")["status"] == "rate_limited"


def test_rate_limit_hourly(env):
    env["state"].mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    (env["state"] / "window").write_text("".join(f"{now - i}\n" for i in range(20)))
    req(env, "hr000001", "verb=diagnostics\n")
    run(env)
    assert res(env, "hr000001")["status"] == "rate_limited"


def test_reboot_ok_then_boot_loop_guard(env):
    req(env, "rb000001", "verb=reboot\n")
    run(env)
    assert res(env, "rb000001")["status"] == "ok" and "systemctl reboot" in calls(env)
    # fresh boot: refused
    env["uptime"].write_text("120.00 1.0\n")
    (env["state"] / "last-reboot").write_text("0")
    req(env, "rb000002", "verb=reboot\n")
    run(env)
    assert res(env, "rb000002")["status"] == "rejected" and "boot-loop" in res(env, "rb000002")["message"]
    assert calls(env).count("systemctl reboot") == 1


def test_reboot_capped_at_two_per_six_hours(env):
    env["state"].mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    (env["state"] / "reboots").write_text(f"{now - 3000}\n{now - 2000}\n")
    req(env, "rb000003", "verb=reboot\n")
    run(env)
    r = res(env, "rb000003")
    assert r["status"] == "rejected" and "6h" in r["message"]
    assert "systemctl" not in calls(env)


def test_disruptive_refused_while_updater_runs(env, tmp_path):
    lock = tmp_path / "updlock"
    lock.write_text("")
    holder = subprocess.Popen(["flock", str(lock), "sleep", "20"])
    time.sleep(0.5)
    try:
        req(env, "ub000001", "verb=restart-service\narg=op25\n")
        run(env)
        assert res(env, "ub000001")["status"] == "rejected"
        assert "docker compose" not in calls(env)
    finally:
        holder.kill()


def _dev(env, name, vid, pid, serial):
    d = env["sysfs"] / name
    d.mkdir(parents=True)
    for k, v in (("idVendor", vid), ("idProduct", pid), ("serial", serial), ("authorized", "1")):
        (d / k).write_text(v + "\n")
    return d


def test_usb_reset_only_sdr_and_by_serial(env):
    sdr = _dev(env, "1-2", "0bda", "2838", "SN001")
    disk = _dev(env, "1-3", "0781", "5567", "DISK1")
    req(env, "us000001", "verb=usb-reset\narg=serial:SN001\n")
    run(env)
    assert res(env, "us000001")["status"] == "ok"
    assert sdr.joinpath("authorized").read_text().strip() == "1"
    # a non-SDR serial is never matched
    (env["state"] / "last-usb-reset").write_text("0")
    req(env, "us000002", "verb=usb-reset\narg=serial:DISK1\n")
    run(env)
    assert res(env, "us000002")["status"] == "failed"
    assert disk.joinpath("authorized").read_text().strip() == "1"


def test_usb_reset_ambiguous_vidpid(env):
    _dev(env, "1-2", "0bda", "2838", "A")
    _dev(env, "1-4", "0bda", "2838", "B")
    req(env, "us000003", "verb=usb-reset\narg=0bda:2838\n")
    run(env)
    assert res(env, "us000003")["status"] == "rejected"


def test_clean_aggressive_queues_updater_sentinel(env):
    req(env, "cl000001", "verb=clean\narg=aggressive\n")
    run(env)
    assert res(env, "cl000001")["status"] == "ok"
    assert (env["inst"] / "configs/clean-requested").exists()


def test_action_log_records_everything(env):
    req(env, "ev000001", "verb=bogus\n")
    req(env, "dg000009", "verb=diagnostics\n")
    run(env)
    log = (env["state"] / "actions.log").read_text()
    assert "verb=bogus" in log and "rejected_verb" in log and "verb=diagnostics" in log


def test_flood_is_bounded(env):
    for i in range(30):
        req(env, f"fl{i:08d}", "verb=bogus\n")
    run(env)
    assert not list(env["req"].iterdir())
    assert len(list(env["out"].glob("fl*.json"))) <= 10


def test_client_validates_and_roundtrips(tmp_path, monkeypatch):
    from app.internal import hostd_client as hc
    monkeypatch.setattr(hc.settings, "config_path", str(tmp_path))
    monkeypatch.setattr(hc, "RESULTS_DIR", tmp_path / "res")
    (tmp_path / "res").mkdir()
    for bad in (("rm", ""), ("reboot", "x"), ("restart-service", "nginx"), ("clean", "../x"), ("usb-reset", "a;b")):
        with pytest.raises(ValueError):
            hc.submit(*bad)
    rid = hc.submit("restart-service", "op25")
    assert (tmp_path / "hostd/requests" / f"{rid}.req").read_text() == "verb=restart-service\narg=op25\n"
    assert hc.result(rid) is None
    (tmp_path / "res" / f"{rid}.json").write_text(json.dumps({"status": "ok"}))
    assert hc.result(rid)["status"] == "ok"
    with pytest.raises(ValueError):
        hc.result("../etc")
