import logging

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from fpgas_online_gw import ports, reach
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import load_config
from tests.conftest import TOKEN
from tests.test_ports import switches  # noqa: F401 (fixture)

AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def app(gateway):
    return create_app(load_config(gateway.gw_yaml))


@pytest.fixture
def client(app):
    return TestClient(app, headers=AUTH)


@pytest.fixture
def pinged(monkeypatch):
    """The addresses that were pinged; every one answers."""
    seen = []
    monkeypatch.setattr(reach, "answers", lambda address: seen.append(address) or True)
    return seen


def test_healthz_needs_no_token(app):
    answer = TestClient(app).get("/healthz")
    assert (answer.status_code, answer.json()) == (200, {"ok": True})


def paths(app):
    return [route.path for route in app.routes]


def test_everything_else_needs_a_token(app, switches, pinged):  # noqa: F811
    asked = [p.format(switch=1, port=1) for p in paths(app) if p != "/healthz"]
    assert len(asked) >= 3
    for path in [*asked, "/", "/healthz/", "/openapi.json", "/docs", "/no/such/path"]:
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            answer = TestClient(app, headers=headers).get(path)
            assert (path, answer.status_code) == (path, 401)
            assert answer.headers["WWW-Authenticate"] == "Bearer"
        assert TestClient(app).get(path, params={"token": TOKEN}).status_code == 401
    assert pinged == []
    assert switches[1].reads == 0


def test_a_route_added_later_needs_a_token_too(app):
    app.get("/later")(lambda: {"secret": 1})

    @app.websocket("/live")
    async def live(socket: WebSocket):
        await socket.accept()
        await socket.close()

    assert TestClient(app).get("/later").status_code == 401
    with pytest.raises(WebSocketDisconnect) as caught, TestClient(app).websocket_connect("/live"):
        pass
    assert caught.value.code == 1008
    with TestClient(app).websocket_connect("/live", headers=AUTH):
        pass


def test_one_token_is_taken_back_alone(gateway):
    other = {"name": "other", "sha256": "0" * 64}
    mine = gateway.settings["tokens"]
    gateway.write(tokens=[*mine, other])
    assert TestClient(create_app(load_config(gateway.gw_yaml)), headers=AUTH).get("/none").status_code == 404
    gateway.write(tokens=[other])
    assert TestClient(create_app(load_config(gateway.gw_yaml)), headers=AUTH).get("/none").status_code == 401


def test_the_log_has_the_tokens_name_and_never_a_token(app, client, pinged, caplog):
    caplog.set_level(logging.DEBUG)
    client.get("/api/ports/1/4/reachable", params={"token": TOKEN})
    TestClient(app, headers={"Authorization": "Bearer a-wrong-token"}).get("/a%0Ab")
    lines = [r.getMessage() for r in caplog.records if r.name == "fpgas_online_gw.app"]
    assert lines == ["GET /api/ports/1/4/reachable 200 token=web", "GET /a%0Ab 401 token=None"]
    ours = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("httpx"))  # the test's own client
    assert TOKEN not in ours
    assert "a-wrong-token" not in ours


def test_ports(client, switches):  # noqa: F811
    switches[2].ports = RuntimeError("timeout")
    answer = client.get("/api/ports")
    assert answer.status_code == 200
    by_port = {(p["switch"], p["port"]): p for p in answer.json()["ports"]}
    assert by_port[1, 1]["power"] == "on"
    assert by_port[2, 1]["error"] == "switch 2: not answering"


def test_reachable(client, pinged, monkeypatch):
    answer = client.get("/api/ports/1/4/reachable").json()
    assert (answer["switch"], answer["port"], answer["reachable"]) == (1, 4, True)
    assert answer["at"][10] == "T"
    assert pinged == ["10.21.1.4"]
    monkeypatch.setattr(reach, "answers", lambda address: False)
    assert client.get("/api/ports/1/4/reachable").json()["reachable"] is False


def test_a_ping_that_cannot_be_run_is_an_error(client, monkeypatch):
    def broken(address):
        raise reach.PingError("ping cannot be run: no such file")
    monkeypatch.setattr(reach, "answers", broken)
    answer = client.get("/api/ports/1/4/reachable")
    assert (answer.status_code, answer.json()) == (500, {"error": "ping cannot be run: no such file"})


def test_console(client, gateway):
    path = "/api/ports/1/4/console"
    assert client.get(path).json() == {"switch": 1, "port": 4, "state": "nothing_received", "lines": [],
                                       "older": False}
    rows = [f"2026-12-12T13:00:00+10:30 line {n}\n" for n in range(1500)]
    (gateway.console / "10.21.1.4.log").write_text("".join(rows))
    answer = client.get(path, params={"lines": 2}).json()
    assert answer["state"] == "received"
    assert [line["text"] for line in answer["lines"]] == ["line 1498", "line 1499"]
    assert len(client.get(path).json()["lines"]) == 300
    assert len(client.get(path, params={"lines": 1000}).json()["lines"]) == 1000
    (gateway.console / "10.21.1.4.log").write_text("not a line of the receiver\n")
    answer = client.get(path)
    assert answer.status_code == 500
    assert "line 1 from the end" in answer.json()["error"]


def test_console_without_a_receiver(gateway):
    gateway.write(netconsole_dir=None)
    client = TestClient(create_app(load_config(gateway.gw_yaml)), headers=AUTH)
    assert client.get("/api/ports/1/4/console").json() == {"switch": 1, "port": 4, "state": "not_set_up",
                                                           "lines": None, "older": False}


@pytest.mark.parametrize("lines", ["0", "-1", "1001", "99999", "x", "", "1.5", "+5", "٣"])
def test_a_bad_number_of_lines(client, lines):
    answer = client.get("/api/ports/1/4/console", params={"lines": lines})
    assert answer.status_code == 400
    assert "'lines'" in answer.json()["error"]


@pytest.mark.parametrize("what", ["reachable", "console"])
@pytest.mark.parametrize("place, status", [
    ("1/5", 403), ("1/6", 403), ("1/7", 403), ("3/1", 400), ("1/0", 400), ("1/x", 400), ("1/10.0.0.1", 400),
    ("example.org/1", 400), ("1/%2e%2e%2f4", 404), ("1/4%0a", 400),
])
def test_a_place_that_is_not_a_board_port(client, pinged, what, place, status):
    answer = client.get(f"/api/ports/{place}/{what}", params={"address": "10.0.0.1", "host": "example.org"})
    assert answer.status_code == status
    assert answer.json()["error"]
    assert pinged == []


def test_an_address_in_the_query_is_not_used(client, pinged):
    client.get("/api/ports/1/4/reachable", params={"address": "10.0.0.1"})
    assert pinged == ["10.21.1.4"]


@pytest.mark.parametrize("path", ["/api/ports", "/api/ports/1/4/reachable", "/api/ports/1/4/console"])
def test_a_switches_file_that_breaks_is_the_gateways_fault(client, gateway, path):
    gateway.switches_yml.unlink()
    answer = client.get(path)
    assert answer.status_code == 500
    assert "switches.yml" in answer.json()["error"]


def test_nothing_is_written(app):
    assert {m for route in app.routes for m in route.methods} <= {"GET", "HEAD"}


def test_the_readings_are_kept_between_requests(client, switches):  # noqa: F811
    client.get("/api/ports")
    client.get("/api/ports")
    assert switches[1].reads == 1
    assert ports.KEEP_READING > 0
