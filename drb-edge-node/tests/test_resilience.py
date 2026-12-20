"""WP-5: key rotation (client side), endpoint rollout, clock fallback, offline buffer."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import settings
from app.internal import clock, credentials, endpoints, key_pickup, mqtt_manager as mm_mod
from app.internal.mqtt_manager import MQTTManager

_real_sleep = asyncio.sleep


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(credentials, "_CREDS_FILE", tmp_path / "credentials.json")
    monkeypatch.setattr(credentials, "_PICKUP_FILE", tmp_path / "pickup_secret")
    monkeypatch.setattr(credentials, "_api_key", "old-key")
    monkeypatch.setattr(credentials, "_pending_key", None)
    monkeypatch.setattr(credentials, "_pending_rotation_id", None)
    monkeypatch.setattr(settings, "config_path", str(tmp_path))
    monkeypatch.setattr(settings, "c2_url", "https://c2.example")
    monkeypatch.setattr(settings, "mqtt_broker", "boot.example")
    monkeypatch.setattr(settings, "mqtt_port", 8883)
    monkeypatch.setitem(endpoints.BOOT, "c2_url", "https://c2.example")
    monkeypatch.setitem(endpoints.BOOT, "mqtt_host", "boot.example")
    monkeypatch.setitem(endpoints.BOOT, "mqtt_port", 8883)
    (tmp_path / "pickup_secret").write_text("ps")

    async def fast(_d):
        await _real_sleep(0)
    monkeypatch.setattr(mm_mod.asyncio, "sleep", fast)
    return tmp_path


class FakeC2:
    """Mirror of the server's two-phase state machine, behind httpx.MockTransport."""
    def __init__(self, monkeypatch):
        self.current, self.pending, self.reachable, self.refuse = "old-key", None, True, False
        self.calls = []
        real = httpx.AsyncClient

        def factory(*a, **kw):
            kw["transport"] = httpx.MockTransport(self.handle)
            return real(*a, **kw)
        monkeypatch.setattr(httpx, "AsyncClient", factory)

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req.url.path)
        if not self.reachable:
            raise httpx.ConnectError("offline")
        auth = req.headers.get("authorization", "")[7:]
        if req.url.path.endswith("/key-confirm"):
            if auth == self.current:
                return httpx.Response(200, json={"ok": True})
            if auth == self.pending and not self.refuse:
                self.current, self.pending = auth, None
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(401)
        if req.url.path.endswith("/credentials"):
            body = {"approval_status": "approved", "api_key": self.current}
            if self.pending:
                body.update(pending_api_key=self.pending, rotation_id="r1")
            return httpx.Response(200, json=body)
        if req.url.path.endswith("/endpoint-result"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


def _mgr():
    m = MQTTManager()
    m._rebuild_client = AsyncMock()
    return m


async def _drain(m):
    if m._confirm_task:
        await asyncio.wait_for(m._confirm_task, 5)


@pytest.mark.asyncio
async def test_push_confirms_then_promotes_and_reconnects(monkeypatch):
    c2 = FakeC2(monkeypatch); c2.pending = "new-key"
    m = _mgr()
    await m._on_rotation_push({"api_key": "new-key", "rotation_id": "r1", "phase": "pending"})
    await _drain(m)
    assert credentials.get_api_key() == "new-key" and credentials.get_pending()[0] is None
    m._rebuild_client.assert_awaited_once()


@pytest.mark.asyncio
async def test_node_offline_mid_rotation_keeps_old_key_and_retries(monkeypatch):
    c2 = FakeC2(monkeypatch); c2.pending = "new-key"; c2.reachable = False
    m = _mgr()
    await m._on_rotation_push({"api_key": "new-key", "rotation_id": "r1"})
    for _ in range(5):
        await _real_sleep(0)
    assert credentials.get_api_key() == "old-key"          # still the working key
    assert credentials.get_pending()[0] == "new-key"       # persisted for a restart
    c2.reachable = True                                    # link returns
    await _drain(m)
    assert credentials.get_api_key() == "new-key"


@pytest.mark.asyncio
async def test_restart_mid_rotation_resumes_from_disk(monkeypatch):
    c2 = FakeC2(monkeypatch); c2.pending = "new-key"
    credentials.save_pending("new-key", "r1")
    monkeypatch.setattr(credentials, "_pending_key", None)  # simulate process restart
    credentials.load()
    assert credentials.get_pending()[0] == "new-key"
    m = _mgr()
    assert await m._confirm_pending_once() is True
    assert credentials.get_api_key() == "new-key"


@pytest.mark.asyncio
async def test_missed_mqtt_push_is_picked_up_over_https_after_connect(monkeypatch):
    c2 = FakeC2(monkeypatch); c2.pending = "new-key"
    m = _mgr()
    await m._post_connect()
    await _drain(m)
    assert credentials.get_api_key() == "new-key"


@pytest.mark.asyncio
async def test_c2_refusal_drops_pending_and_keeps_old_key(monkeypatch):
    c2 = FakeC2(monkeypatch); c2.pending = "new-key"; c2.refuse = True
    m = _mgr()
    await m._on_rotation_push({"api_key": "new-key", "rotation_id": "r1"})
    await _drain(m)
    assert credentials.get_api_key() == "old-key" and credentials.get_pending()[0] is None
    m._rebuild_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_redelivered_retained_push_after_commit_is_ignored(monkeypatch):
    FakeC2(monkeypatch)
    credentials.save_api_key("new-key")
    m = _mgr()
    await m._on_rotation_push({"api_key": "new-key", "rotation_id": "r1"})
    assert credentials.get_pending()[0] is None and m._confirm_task is None


def test_empty_retained_clear_message_is_ignored():
    m = _mgr()
    m._loop = asyncio.new_event_loop()
    msg = type("M", (), {"topic": m._t_api_key, "payload": b""})()
    m.on_api_key = AsyncMock()
    m._on_message(None, None, msg)  # must not raise or call legacy handler
    m.on_api_key.assert_not_called()


# --- endpoints ----------------------------------------------------------------
def test_validate_rejects_bad_pushes():
    for bad in ({"c2_urls": ["http://x.com"]}, {"c2_urls": ["https://u:p@x.com"]}, {"mqtt": [{"host": "a b"}]},
                {"mqtt": [{"host": "ok.com", "port": 70000}]}, {"tuning": {"keepalive_s": 1}}, {"tuning": {"x": 1}}, {}):
        with pytest.raises(endpoints.EndpointError):
            endpoints.validate(bad)
    assert endpoints.validate({"c2_urls": ["https://New.Example:8443/"]})["c2_urls"] == ["https://new.example:8443"]


@pytest.mark.asyncio
async def test_rollout_commits_after_trial_and_keeps_bootstrap_as_fallback(monkeypatch):
    FakeC2(monkeypatch)
    monkeypatch.setattr(endpoints, "trial_c2", AsyncMock(return_value=True))
    monkeypatch.setattr(endpoints, "trial_mqtt", AsyncMock(return_value=True))
    sw = AsyncMock()
    r = await endpoints.handle_push({"rollout_id": "a", "c2_urls": ["https://new.example"],
                                     "mqtt": [{"host": "mqtt.new.example", "port": 8883}]}, sw)
    assert r == "committed" and settings.c2_url == "https://new.example" and settings.mqtt_broker == "mqtt.new.example"
    sw.assert_awaited_once()
    assert endpoints.mqtt_candidates()[-1] == ("boot.example", 8883)
    assert endpoints.c2_candidates()[-1] == "https://c2.example"
    assert await endpoints.handle_push({"rollout_id": "a", "c2_urls": ["https://other.example"]}, sw) == "ignored"


@pytest.mark.asyncio
async def test_rollout_reverts_when_new_endpoint_fails_trial(monkeypatch):
    FakeC2(monkeypatch)
    monkeypatch.setattr(endpoints, "trial_c2", AsyncMock(return_value=False))
    sw = AsyncMock()
    assert await endpoints.handle_push({"rollout_id": "b", "c2_urls": ["https://dead.example"]}, sw) == "reverted"
    assert settings.c2_url == "https://c2.example"
    sw.assert_not_awaited()
    assert await endpoints.handle_push({"rollout_id": "c", "c2_urls": ["http://insecure"]}, sw) == "reverted"


@pytest.mark.asyncio
async def test_probation_expiry_reverts_to_previous_and_connected_link_confirms(monkeypatch):
    FakeC2(monkeypatch)
    monkeypatch.setattr(endpoints, "trial_mqtt", AsyncMock(return_value=True))
    await endpoints.handle_push({"rollout_id": "d", "mqtt": [{"host": "mqtt.new.example"}]}, AsyncMock())
    assert settings.mqtt_broker == "mqtt.new.example"
    st = endpoints._read(); st["probation_until"] = time.time() - 1; endpoints._write(st)
    prev = endpoints.revert_if_probation_expired(connected=False)
    assert prev["mqtt_host"] == "boot.example" and settings.mqtt_broker == "boot.example"
    # second rollout, link comes up: probation is cleared, no revert later
    await endpoints.handle_push({"rollout_id": "e", "mqtt": [{"host": "mqtt.new.example"}]}, AsyncMock())
    assert endpoints.revert_if_probation_expired(connected=True) is None
    assert endpoints.probation_pending() is False


def test_tuning_clamps_persisted_values():
    endpoints._write({"tuning": {"keepalive_s": 1, "reconnect_max_s": 120}})
    t = endpoints.tuning()
    assert t["keepalive_s"] == 60 and t["reconnect_max_s"] == 120


# --- clock --------------------------------------------------------------------
def test_clock_date_parse_and_bounds():
    assert clock.parse_date_header("Mon, 21 Dec 2026 12:00:00 GMT") == 1797854400
    assert clock.parse_date_header("garbage") is None
    assert clock.accept_fallback(1797854400) and not clock.accept_fallback(0) and not clock.accept_fallback(None)


@pytest.mark.asyncio
async def test_clock_fallback_applies_offset_and_writes_host_request(isolated, monkeypatch):
    def handler(req):
        return httpx.Response(308, headers={"date": "Mon, 21 Dec 2026 12:00:00 GMT"})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
    monkeypatch.setattr(clock, "_applied", None)
    off = await clock.recover_from_bad_clock()
    assert off is not None and abs(clock.now() - 1797854400) < 5
    assert json.loads((isolated / "clock_set_request").read_text())["epoch"] == 1797854400
    rep = clock.report()
    assert rep["clock_synced"] is False and rep["clock_source"] == "http_date_fallback"


@pytest.mark.asyncio
async def test_clock_fallback_rejects_implausible_date(isolated, monkeypatch):
    real = httpx.AsyncClient
    h = lambda req: httpx.Response(200, headers={"date": "Thu, 01 Jan 1970 00:00:10 GMT"})  # noqa: E731
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(h)}))
    assert await clock.recover_from_bad_clock() is None
    assert not (isolated / "clock_set_request").exists()


# --- offline buffer ------------------------------------------------------------
@pytest.mark.asyncio
async def test_offline_buffer_is_capped_drops_oldest_and_replays_in_order():
    m = MQTTManager()
    m._connected = False
    cap = m._offline_buffer.maxlen
    for i in range(cap + 3):
        await m.publish_metadata("call_end", {"call_id": f"c{i}"})
    assert len(m._offline_buffer) == cap and m._offline_dropped == 3
    sent = []
    m._publish = lambda topic, payload, **kw: sent.append(payload["call_id"])
    await m._flush_offline_buffer()
    assert sent == [f"c{i}" for i in range(3, cap + 3)]   # oldest dropped, FIFO replay
