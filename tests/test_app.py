"""API tests: TestClient + stub daemon (httpx.MockTransport) + fakeredis.

No network, no real redis, no real SNMP: the daemon is conftest.StubDaemon,
redis is fakeredis, and power tests monkeypatch the poe module boundary.
"""

from __future__ import annotations

import json
import time

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from fpgas_online_gw import __version__, events
from fpgas_online_gw.app import MAX_BODY_BYTES, create_app

from .conftest import TOKEN

AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def app(config, secrets, daemon, redis_client):
    return create_app(config, secrets, daemon_transport=daemon.transport, redis_client=redis_client)


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


# -- site + boards ---------------------------------------------------------


def test_api_site(client):
    body = client.get("/api/site").json()
    assert body == {
        "site": {
            "id": "welland",
            "name": "Welland",
            "location": "Welland, South Australia",
            "timezone": "Australia/Adelaide",
        },
        "public_base": "https://gw.welland.fpgas.online",
        "version": __version__,
    }


def test_api_boards(client):
    boards = client.get("/api/boards").json()["boards"]
    assert [b["slug"] for b in boards] == ["tt07", "tt09", "ttgf", "fpga-1", "pi3"]
    by_slug = {b["slug"]: b for b in boards}
    assert by_slug["tt07"]["ssh"] == {"host": "gw.welland.fpgas.online", "port": 10722}
    assert by_slug["fpga-1"]["ssh"]["port"] == 23322
    assert by_slug["pi3"]["ssh"]["port"] == 10322
    assert by_slug["ttgf"]["live"] is False and by_slug["ttgf"]["ssh"] is None
    assert by_slug["tt09"]["live"] is False  # enabled: false
    assert all(b["ip_hidden"] is True for b in boards)
    assert "10.21" not in json.dumps(boards)  # private addressing never leaves


# -- status ----------------------------------------------------------------


def test_status_reachable_and_cached(client, daemon):
    first = client.get("/api/board/tt07/status").json()
    assert first["reachable"] is True
    assert first["slug"] == "tt07"  # daemon /health pass-through fields
    second = client.get("/api/board/tt07/status").json()
    assert second == first
    assert daemon.health_calls == 1  # 5 s cache: one daemon call for both


def test_status_unreachable(client):
    assert client.get("/api/board/pi3/status").json() == {"reachable": False}


def test_status_not_live(client):
    for slug in ("ttgf", "tt09"):
        resp = client.get(f"/api/board/{slug}/status")
        assert resp.status_code == 503
        assert resp.json() == {"error": "not-live"}


def test_unknown_slug_404(client):
    resp = client.get("/api/board/nope/status")
    assert resp.status_code == 404
    assert "unknown board" in resp.json()["error"]


# -- daemon pass-through ---------------------------------------------------


def test_designs_get_public(client, daemon):
    body = client.get("/api/board/fpga-1/designs").json()
    assert body["designs"][0]["name"] == "demo_blinky"
    assert daemon.requests[-1].url == httpx.URL("http://10.21.2.33:8765/designs")


def test_enable_requires_token(client):
    assert client.post("/api/board/fpga-1/designs/demo_blinky/enable").status_code == 401
    resp = client.post("/api/board/fpga-1/designs/demo_blinky/enable", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401
    assert resp.json() == {"error": "missing or invalid bearer token"}
    assert resp.headers["www-authenticate"] == "Bearer"


def test_enable_passes_body_through(client, daemon):
    resp = client.post(
        "/api/board/fpga-1/designs/demo_blinky/enable", headers=AUTH, json={"clock_hz": 10_000_000}
    )
    assert resp.status_code == 200
    assert resp.json() == {"enabled": "demo_blinky", "clock_hz": 10_000_000}
    assert daemon.requests[-1].url.path == "/designs/demo_blinky/enable"


def test_bitstream_upload_and_cap(client, daemon):
    resp = client.post(
        "/api/board/fpga-1/bitstream",
        headers={**AUTH, "Content-Type": "application/octet-stream"},
        content=b"x" * 1024,
    )
    assert resp.status_code == 200
    assert resp.json() == {"uploaded": 1024}
    assert daemon.requests[-1].headers["content-type"] == "application/octet-stream"

    before = len(daemon.requests)
    resp = client.post("/api/board/fpga-1/bitstream", headers=AUTH, content=b"x" * (MAX_BODY_BYTES + 1))
    assert resp.status_code == 413
    assert "body too large" in resp.json()["error"]
    assert len(daemon.requests) == before  # never reached the daemon


def test_demos_sync(client, daemon):
    assert client.post("/api/board/fpga-1/demos/sync").status_code == 401
    resp = client.post("/api/board/fpga-1/demos/sync", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {"synced": True}


def test_passthrough_daemon_unreachable(client):
    resp = client.get("/api/board/pi3/designs")
    assert resp.status_code == 502
    assert "daemon unreachable" in resp.json()["error"]


def test_passthrough_not_live(client, daemon):
    resp = client.post("/api/board/ttgf/demos/sync", headers=AUTH)
    assert resp.status_code == 503
    assert resp.json() == {"error": "not-live"}
    assert daemon.requests == []


# -- power -----------------------------------------------------------------


def test_power_503_when_poe_unconfigured(client):
    resp = client.get("/api/board/tt07/power")
    assert resp.status_code == 503
    assert resp.json() == {"error": "poe-unconfigured"}
    resp = client.post("/api/board/tt07/power", headers=AUTH, json={"action": "cycle"})
    assert resp.status_code == 503
    assert resp.json() == {"error": "poe-unconfigured"}


class FakePoe:
    """Stands in for the poe module boundary: records calls, holds state."""

    def __init__(self):
        self.state = "on"
        self.calls: list[tuple] = []

    async def get_admin_state(self, host, community, poe_oid, port):
        self.calls.append(("get", host, community, poe_oid, port))
        return self.state

    async def set_admin_state(self, host, community, poe_oid, port, on):
        self.calls.append(("set", host, community, poe_oid, port, on))
        self.state = "on" if on else "off"
        return self.state


@pytest.fixture
def fake_poe(monkeypatch):
    fake = FakePoe()
    monkeypatch.setattr("fpgas_online_gw.app.poe.get_admin_state", fake.get_admin_state)
    monkeypatch.setattr("fpgas_online_gw.app.poe.set_admin_state", fake.set_admin_state)
    monkeypatch.setattr("fpgas_online_gw.app.POWER_CYCLE_DELAY_S", 0.0)
    return fake


@pytest.fixture
def power_client(config_poe, secrets, daemon, redis_client, fake_poe):
    app = create_app(config_poe, secrets, daemon_transport=daemon.transport, redis_client=redis_client)
    with TestClient(app) as client:
        yield client


def test_power_get(power_client, fake_poe):
    body = power_client.get("/api/board/tt07/power").json()
    assert body == {"slug": "tt07", "switch": 1, "port": 7, "power": "on"}
    # owning switch 1 (10.1.5.23), community from secrets, port appended by poe.py
    assert fake_poe.calls == [("get", "10.1.5.23", "comm1", "1.3.6.1.2.1.105.1.1.1.3.1", 7)]


def test_power_post_requires_token(power_client):
    assert power_client.post("/api/board/tt07/power", json={"action": "off"}).status_code == 401


def test_power_off_rereads_state(power_client, fake_poe):
    body = power_client.post("/api/board/tt07/power", headers=AUTH, json={"action": "off"}).json()
    assert body == {"slug": "tt07", "switch": 1, "port": 7, "action": "off", "power": "off"}
    assert [c[0] for c in fake_poe.calls] == ["set", "get"]


def test_power_cycle_off_then_on(power_client, fake_poe):
    body = power_client.post("/api/board/fpga-1/power", headers=AUTH, json={"action": "cycle"}).json()
    assert body == {"slug": "fpga-1", "switch": 2, "port": 33, "action": "cycle", "power": "on"}
    assert [(c[0], c[-1]) for c in fake_poe.calls] == [("set", False), ("set", True), ("get", 33)]
    assert all(c[1] == "10.1.5.11" and c[2] == "comm2" for c in fake_poe.calls)  # switch 2


def test_power_bad_action(power_client):
    resp = power_client.post("/api/board/tt07/power", headers=AUTH, json={"action": "reboot"})
    assert resp.status_code == 400
    resp = power_client.post("/api/board/tt07/power", headers=AUTH, content=b"not json")
    assert resp.status_code == 400


def test_power_not_live(power_client, fake_poe):
    resp = power_client.get("/api/board/ttgf/power")
    assert resp.status_code == 503
    assert resp.json() == {"error": "not-live"}
    assert fake_poe.calls == []


# -- shell-url -------------------------------------------------------------


def test_shell_url_requires_token(client):
    assert client.get("/api/board/tt07/shell-url").status_code == 401


def test_shell_url(client):
    body = client.get("/api/board/tt07/shell-url", headers=AUTH).json()
    assert body == {"url": "/wssh/?hostname=10.21.1.7&username=pi&password=cGFzcw%3D%3D"}


def test_shell_url_without_password(config, daemon, redis_client, secrets):
    secrets = type(secrets)(tokens=secrets.tokens, poe_communities={}, pi_password_b64=None)
    app = create_app(config, secrets, daemon_transport=daemon.transport, redis_client=redis_client)
    with TestClient(app) as client:
        body = client.get("/api/board/pi3/shell-url", headers=AUTH).json()
    assert body == {"url": "/wssh/?hostname=10.21.0.103&username=pi"}


# -- pistat ingest + events WS --------------------------------------------


async def await_message(pubsub, timeout=2.0):
    # get_message returns at most one message per call, and the first call
    # consumes the subscribe confirmation: loop until the real event arrives.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
        if message is not None:
            return json.loads(message["data"])
    raise AssertionError("no event published")


async def test_pistat_publishes_event(config, secrets, daemon):
    redis_client = fakeredis.FakeAsyncRedis()
    app = create_app(config, secrets, daemon_transport=daemon.transport, redis_client=redis_client)
    pubsub = await events.subscribe(redis_client)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
        resp = await client.get("/pistat/stat/pi-sw1-p7/sshup/")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        event = await await_message(pubsub)
        assert event["kind"] == "pistat"
        assert event["detail"] == "sshup"
        assert event["hostname"] == "pi-sw1-p7"
        assert event["slug"] == "tt07"  # resolved via the derived hostname
        assert event["site_id"] == "welland"
        assert event["ts"]

        resp = await client.get("/pistat/stat/unknown-host/boot/")
        assert resp.status_code == 200  # unknown hostname still ingested
        event = await await_message(pubsub)
        assert event["hostname"] == "unknown-host"
        assert event["slug"] is None


async def test_internal_event_localhost(config, secrets, daemon):
    redis_client = fakeredis.FakeAsyncRedis()
    app = create_app(config, secrets, daemon_transport=daemon.transport, redis_client=redis_client)
    pubsub = await events.subscribe(redis_client)
    # httpx.ASGITransport presents client 127.0.0.1 by default = the hooks' view
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        resp = await client.post(
            "/internal/event",
            json={"kind": "dhcp", "hostname": "pi-sw1-p7", "detail": {"action": "add", "ip": "10.21.1.7"}},
        )
        assert resp.status_code == 200
        event = await await_message(pubsub)
        assert event["kind"] == "dhcp"
        assert event["slug"] == "tt07"
        assert event["detail"]["action"] == "add"

        assert (await client.post("/internal/event", json={"detail": "x"})).status_code == 400
        assert (await client.post("/internal/event", content=b"nope")).status_code == 400


def test_internal_event_rejects_non_local(client):
    # TestClient's scope client is ("testclient", 50000): not localhost
    resp = client.post("/internal/event", json={"kind": "dhcp", "detail": {}})
    assert resp.status_code == 403
    assert resp.json() == {"error": "localhost only"}


def test_events_ws_receives_published_events(client):
    with client.websocket_connect(f"/api/events?token={TOKEN}") as ws:
        client.get("/pistat/stat/pi-sw2-p33/camup/")
        event = ws.receive_json()
    assert event["kind"] == "pistat"
    assert event["detail"] == "camup"
    assert event["slug"] == "fpga-1"


def test_events_ws_accepts_bearer_header(client):
    with client.websocket_connect("/api/events", headers=AUTH) as ws:
        client.get("/pistat/stat/pi-sw1-p7/sshup/")
        assert ws.receive_json()["kind"] == "pistat"


@pytest.mark.parametrize("path", ["/api/events", "/api/events?token=wrong"])
def test_events_ws_requires_token(client, path):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(path):
            pass
    assert exc.value.code == 1008
