"""Typed command channel (WP-2): dedupe, expiry, unknown types, state machine."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.internal import commands as C


def _env(cmd_id="cmd-00000001", ctype="request_clean", params=None, nonce=None, ttl=300):
    return {
        "cmd_id": cmd_id, "type": ctype, "params": params or {},
        "issued_by": "admin-uid", "nonce": nonce or f"nonce-{cmd_id}",
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat(),
    }


@pytest.fixture
def ex(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "config_path", str(tmp_path))
    return C.CommandExecutor()


def run(ex, env):
    out = []
    asyncio.run(ex.handle(env, out.append))
    return out


def states(out):
    return [m["state"] for m in out]


def test_happy_path_acks_runs_and_finishes(ex, tmp_path):
    out = run(ex, _env())
    assert states(out) == ["acked", "running", "done"]
    assert (tmp_path / "clean-requested").exists()


def test_duplicate_id_is_not_rerun_and_replays_stored_result(ex, tmp_path):
    run(ex, _env())
    (tmp_path / "clean-requested").unlink()
    out = run(ex, _env())                      # QoS1 redelivery
    assert states(out) == ["done"]
    assert not (tmp_path / "clean-requested").exists()


def test_dedupe_survives_a_node_restart(ex, tmp_path):
    run(ex, _env())
    (tmp_path / "clean-requested").unlink()
    fresh = C.CommandExecutor()                # new process, same /configs
    assert states(run(fresh, _env())) == ["done"]
    assert not (tmp_path / "clean-requested").exists()


def test_expired_is_refused_not_run(ex, tmp_path):
    out = run(ex, _env(ttl=-5))
    assert states(out) == ["expired"]
    assert not (tmp_path / "clean-requested").exists()


def test_unknown_type_gets_an_explicit_unsupported(ex):
    out = run(ex, _env(ctype="format_disk"))
    assert states(out) == ["unsupported"] and "unknown" in out[0]["error"]


def test_bad_params_and_extra_keys_unsupported(ex):
    assert states(run(ex, _env("cmd-00000002", "restart_service", {"service": "rm -rf /"}))) == ["unsupported"]
    assert states(run(ex, _env("cmd-00000003", "request_clean", {"x": 1}))) == ["unsupported"]
    assert states(run(ex, _env("cmd-00000004", "pull_logs", {"source": "host", "lines": 9999}))) == ["unsupported"]


def test_nonce_reuse_under_new_id_is_refused(ex):
    run(ex, _env("cmd-00000001", nonce="same-nonce-1"))
    out = run(ex, _env("cmd-00000002", nonce="same-nonce-1"))
    assert states(out) == ["unsupported"] and "nonce" in out[0]["error"]


def test_missing_expiry_or_nonce_refused(ex):
    e = _env()
    del e["expires_at"]
    assert states(run(ex, e)) == ["unsupported"]
    e = _env("cmd-00000009")
    del e["nonce"]
    assert states(run(ex, e)) == ["unsupported"]


def test_handler_crash_becomes_failed_not_an_exception(ex, monkeypatch):
    async def boom(p):
        raise RuntimeError("disk gone")
    monkeypatch.setitem(C.HANDLERS, "request_clean", (C._no_params, boom))
    out = run(ex, _env())
    assert states(out) == ["acked", "running", "failed"] and "disk gone" in out[-1]["error"]


def test_interrupted_running_command_fails_but_reboot_counts_as_done(ex):
    ex._record("cmd-0000000a", type="request_update", nonce="n-aaaaaaaa", state="running")
    ex._record("cmd-0000000b", type="reboot", nonce="n-bbbbbbbb", state="running")
    assert states(run(ex, _env("cmd-0000000a"))) == ["failed"]
    assert states(run(ex, _env("cmd-0000000b", "reboot"))) == ["done"]


def test_result_is_redacted_and_size_capped(ex, monkeypatch):
    async def noisy(p):
        return "api_key=SECRETSECRET12 " + "x" * 50000
    monkeypatch.setitem(C.HANDLERS, "run_diagnostics", (C._no_params, noisy))
    out = run(ex, _env(ctype="run_diagnostics"))
    res = out[-1]["result"]
    assert "SECRETSECRET12" not in res and len(res) < C.MAX_RESULT_CHARS + 50


def test_reboot_without_host_agent_fails_clearly(ex):
    out = run(ex, _env(ctype="reboot"))
    assert states(out)[-1] == "failed" and "host agent" in out[-1]["error"]


def test_reboot_hands_request_to_host_agent(ex, tmp_path, monkeypatch):
    from app.internal import hostd_client
    monkeypatch.setattr(hostd_client, "RESULTS_DIR", tmp_path)
    (tmp_path / "hostd" / "requests").mkdir(parents=True)
    out = run(ex, _env(ctype="reboot"))
    assert states(out)[-1] == "done"
    assert len(list((tmp_path / "hostd" / "requests").glob("*.req"))) == 1


def test_unlisted_service_is_unsupported(ex):
    assert states(run(ex, _env("cmd-00000005", "restart_service", {"service": "liquidsoap"}))) == ["unsupported"]
