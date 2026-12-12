"""POST /api/ports/<switch>/<port>/power: who may, what a body may hold, and what each end is answered."""

import asyncio
import hashlib
import json
import threading
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from fpgas_online_gw import app as app_module
from fpgas_online_gw import ports, state
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import load_config
from tests.conftest import SHA256, TOKEN
from tests.test_power import LOST, noted, switches, until  # noqa: F401 (fixtures)

PATH = "/api/ports/1/4/power"
READER = "another-token-for-the-tests"


@pytest.fixture
def app(gateway, switches):  # noqa: F811
    gateway.write(never_switch=[[1, 3]], tokens=[
        {"name": "web", "sha256": SHA256, "rights": ["read", "power"]},
        {"name": "status-page", "sha256": hashlib.sha256(READER.encode()).hexdigest(), "rights": ["read"]},
    ])
    return create_app(load_config(gateway.gw_yaml))


@pytest.fixture
def client(app):
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:  # with: the start and the stop too
        yield client


@pytest.fixture
def lines(caplog):
    caplog.set_level("INFO")
    return lambda: [r.getMessage() for r in caplog.records if r.name == "fpgas_online_gw.app" and "token=" in r.message]


@pytest.mark.parametrize("action, ends, hold", [("on", "on", 60), ("off", "off", 10), ("cycle", "on", 60)])
def test_an_answer(client, switches, lines, action, ends, hold):  # noqa: F811
    before = datetime.now().astimezone()
    answer = client.post(PATH, json={"action": action})
    assert answer.status_code == 200
    at = answer.json()["at"]
    assert answer.json() == {"switch": 1, "port": 4, "action": action, "state": ends, "at": at, "next_in": hold}
    assert before <= datetime.fromisoformat(at) <= datetime.now().astimezone()
    assert lines() == [f"POST {PATH} 200 token=web action={action} result={ends}"]


def test_a_held_port(client, switches, lines):  # noqa: F811
    client.post(PATH, json={"action": "off"})
    answer = client.post(PATH, json={"action": "on"})
    assert answer.status_code == 429
    assert answer.headers["Retry-After"] == "10"
    assert "switched a moment ago; try again in 10 seconds" in answer.json()["error"]
    assert switches.writes == [(1, 4, "off")]
    assert lines()[1] == f"POST {PATH} 429 token=web action=on result=held"


def test_a_switch_that_does_not_confirm(client, switches, lines):  # noqa: F811
    switches.answers = [LOST]
    answer = client.post(PATH, json={"action": "off"})
    assert answer.status_code == 502
    assert "did not confirm 'off'" in answer.json()["error"]
    switches.answers = ["off", LOST, LOST, LOST]
    answer = client.post(PATH, json={"action": "cycle"})
    assert answer.status_code == 502
    assert "may be off" in answer.json()["error"]
    assert client.post(PATH, json={"action": "cycle"}).status_code == 200  # at once
    assert [line.split("result=")[1] for line in lines()] == ["not-confirmed", "not-confirmed", "on"]


def test_a_read_token_may_not(app, switches, lines):  # noqa: F811
    client = TestClient(app, headers={"Authorization": f"Bearer {READER}"})
    assert client.get("/api/ports/1/4/console").status_code == 200
    for path, body in [(PATH, '{"action": "on"}'), (PATH, "nonsense"), ("/api/ports/1/5/power", '{"action": "on"}')]:
        answer = client.post(path, content=body)
        assert answer.status_code == 403
        assert "may not switch a port" in answer.json()["error"]
    assert switches.writes == []
    assert lines()[1] == f"POST {PATH} 403 token=status-page action=- result=refused"


def test_no_token_may_not(app, switches):  # noqa: F811
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert TestClient(app, headers=headers).post(PATH, json={"action": "on"}).status_code == 401
    assert switches.writes == []


def test_every_route_that_changes_something_needs_the_right(app):
    client = TestClient(app, headers={"Authorization": f"Bearer {READER}"})
    changing = [route for route in app.routes if route.methods - {"GET", "HEAD"}]
    assert [(route.path, route.methods) for route in changing] == [
        ("/api/ports/{switch}/{port}/power", {"POST"}), ("/api/ports/{switch}/{port}/uploads/{name:rest}", {"POST"})]
    for path in ("power", "uploads/x"):
        assert client.post(f"/api/ports/1/4/{path}", json={"action": "on"}).status_code == 403


@pytest.mark.parametrize("body", [
    b"", b"on", b'"on"', b"null", b"[]", b"{}", b"{", b'{"action": "reset"}', b'{"action": "ON"}', b'{"action": true}',
    b'{"action": null}', b'{"action": ["on"]}', b'{"action": "on", "address": "10.0.0.1"}', b'{"on": true}',
    b'{"action": "on", "action": "off"}', b'[["action", "on"]]', b"\xff\xfe", b"[" * 5000,
    b'{"action": "on"}' + b" " * 5000,
])
def test_a_body_that_is_not_one_action(client, switches, lines, body):  # noqa: F811
    answer = client.post(PATH, content=body, headers={"Content-Type": "application/json"})
    assert answer.status_code == 400
    assert '{"action": "on"}' in answer.json()["error"]
    assert switches.writes == []
    assert lines() == [f"POST {PATH} 400 token=web action=- result=refused"]


@pytest.mark.parametrize("place, status, reason", [
    ("1/5", 403, "not a port a board can be on"), ("1/51", 403, "not a port a board can be on"),
    ("1/3", 403, "never_switch"), ("3/1", 400, ""), ("1/0", 400, ""), ("1/x", 400, ""), ("example.org/1", 400, ""),
])
def test_a_place_that_is_not_switched(client, switches, lines, place, status, reason):  # noqa: F811
    answer = client.post(f"/api/ports/{place}/power", json={"action": "cycle"}, params={"action": "on"})
    assert answer.status_code == status
    assert reason in answer.json()["error"]
    assert switches.writes == []
    assert lines() == [f"POST /api/ports/{place}/power {status} token=web action=cycle result=refused"]


def test_the_state_file_cannot_be_written(client, switches, lines, monkeypatch):  # noqa: F811
    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(state.os, "replace", full)
    answer = client.post(PATH, json={"action": "cycle"})
    assert answer.status_code == 500
    assert "nothing was sent" in answer.json()["error"]
    assert lines()[-1].endswith("action=cycle result=error")


def test_a_switch_that_takes_too_long(client, switches, lines, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(app_module, "POWER_WAIT", 0.2)
    end = threading.Event()
    switches.before = lambda port, on: end.wait(10)
    answer = client.post(PATH, json={"action": "cycle"})
    assert answer.status_code == 504
    assert "goes on" in answer.json()["error"]
    assert "may be off" in answer.json()["error"]
    assert client.post(PATH, json={"action": "on"}).status_code == 429  # it is still being switched
    end.set()
    until(lambda: "switch 1 port 4: the cycle nobody waited for has ended: on" in caplog.text)
    assert switches.writes == [(1, 4, "off"), (1, 4, "on")]
    assert lines()[0].endswith("504 token=web action=cycle result=under-way")


def test_waiting_for_a_switch_takes_no_thread_of_the_server(client, switches, monkeypatch):  # noqa: F811
    end = threading.Event()
    switches.before = lambda port, on: end.wait(10)
    asked = []
    real = asyncio.wait

    async def wait(*args, **kwargs):
        asked.append(threading.current_thread())
        return await real(*args, **kwargs)

    monkeypatch.setattr(app_module.asyncio, "wait", wait)
    poster = threading.Thread(target=client.post, args=(PATH,), kwargs={"json": {"action": "cycle"}})
    poster.start()
    until(lambda: asked)
    assert client.get("/healthz").status_code == 200
    end.set()
    poster.join(10)


def test_a_reading_after_a_write_is_from_after_it(client, switches, monkeypatch):  # noqa: F811
    from snmp_switch.dashboard import PortView, SwitchView

    def read(index):
        return SwitchView(index, "s", "m", True, "", datetime.now().astimezone().isoformat(),
                          [PortView(4, oper_status=1, poe_admin_enabled=switches.on.get((index, 4), True))])

    monkeypatch.setattr(ports, "read_switch", read)

    def reading():
        return next(p for p in client.get("/api/ports").json()["ports"] if (p["switch"], p["port"]) == (1, 4))

    assert reading()["power"] == "on"
    at = client.post(PATH, json={"action": "off"}).json()["at"]
    assert reading()["power"] == "off"
    assert datetime.fromisoformat(reading()["read_at"]) >= datetime.fromisoformat(at)


def test_the_start_switches_on_and_the_stop_waits(gateway, app, switches):  # noqa: F811
    (gateway.state / state.NAME).write_text(json.dumps({"switch_on": [[2, 1]]}))
    app = create_app(load_config(gateway.gw_yaml))
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}):
        until(lambda: switches.writes == [(2, 1, "on")])
        switches.before = lambda port, on: time.sleep(0.3)
    # out of the with: the service has stopped
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        assert client.post(PATH, json={"action": "on"}).status_code == 503
