"""POST /api/ports/<switch>/<port>/uploads/<name>: what is on the board after each way an upload can end."""

import dataclasses
import hashlib
import os
import re
from datetime import datetime

import paramiko
import pytest
from fastapi.testclient import TestClient

from fpgas_online_gw import ports, upload
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import load_config
from tests.board import Board
from tests.conftest import SHA256, TOKEN

PATH = "/api/ports/1/4/uploads/"
MOST = 300_000
FILE = bytes(range(256)) * 400  # 102400 bytes: more than one write
OTHER = "another-token-for-the-tests"
LEFT_AS_IT_WAS = "Nothing of it is left on the board, and what had its name before is as it was"


class Site:
    """The gateway's keys on disk, its application, and one board, on switch 1, port 4."""

    def __init__(self, gateway, directory, monkeypatch):
        self.gateway, self.directory, self.monkeypatch = gateway, directory, monkeypatch
        key = paramiko.ECDSAKey.generate()
        self.key = directory / "key"
        key.write_private_key_file(str(self.key))  # it makes the file for its owner only
        self.known_hosts = directory / "known_hosts"
        self.board = Board(directory / "home", key)
        self.pin(self.board.host_key)
        monkeypatch.setattr(upload, "PORT", self.board.port)
        real = ports.board_port
        monkeypatch.setattr(ports, "board_port", lambda *args: dataclasses.replace(real(*args), interface="lo"))
        gateway.write(board_network="127.0", uploads={"key": str(self.key), "known_hosts": str(self.known_hosts),
                                                      "max_bytes": MOST},
                      tokens=[{"name": "web", "sha256": SHA256, "rights": ["read", "upload"]},
                              {"name": "other", "sha256": hashlib.sha256(OTHER.encode()).hexdigest(),
                               "rights": ["read", "power"]}])

    def pin(self, *keys, pattern="127.0.*.*"):
        self.known_hosts.write_text("".join(f"{pattern} {key.get_name()} {key.get_base64()}\n" for key in keys))

    def limits(self, **seconds):
        for name, value in seconds.items():
            self.monkeypatch.setattr(upload, name, value)

    def client(self, token=TOKEN):
        return TestClient(create_app(load_config(self.gateway.gw_yaml)), headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def site(gateway, tmp_path, monkeypatch):
    site = Site(gateway, tmp_path, monkeypatch)
    yield site
    site.board.stop()


@pytest.fixture
def board(site):
    return site.board


@pytest.fixture
def client(site):
    return site.client()


@pytest.fixture
def lines(caplog):
    caplog.set_level("INFO")
    return lambda: [r.getMessage() for r in caplog.records if r.name == "fpgas_online_gw.app" and "token=" in r.message]


def failed(answer, status, fault, *texts):
    assert (answer.status_code, answer.json()["fault"]) == (status, fault), answer.text
    for text in texts:
        assert text in answer.json()["error"]


def test_a_file(client, board, lines):
    before = datetime.now().astimezone()
    answer = client.post(PATH + "blink.bit", content=FILE)
    assert answer.status_code == 200, answer.text
    at = answer.json()["at"]
    assert answer.json() == {"switch": 1, "port": 4, "name": "blink.bit", "bytes": len(FILE), "at": at}
    assert before <= datetime.fromisoformat(at) <= datetime.now().astimezone()
    assert board.files() == {"blink.bit": FILE}
    assert lines() == [f'POST {PATH}blink.bit 200 token=web file="blink.bit" bytes={len(FILE)} result=stored']


def test_an_empty_file(client, board):
    assert client.post(PATH + "empty", content=b"").status_code == 200
    assert board.files() == {"empty": b""}


def test_a_body_without_its_length(client, board):
    answer = client.post(PATH + "blink.bit", content=iter([FILE[:70_000], FILE[70_000:]]))
    assert answer.status_code == 200
    assert answer.json()["bytes"] == len(FILE)
    assert board.files() == {"blink.bit": FILE}


def test_a_file_that_is_there_is_replaced_in_one_step(client, board):
    (board.uploads / "blink.bit").write_bytes(b"the old one")
    seen = []
    board.before_write = lambda offset, data: seen.append((board.uploads / "blink.bit").read_bytes())
    board.before_rename = lambda: seen.append((board.uploads / "blink.bit").read_bytes())
    assert client.post(PATH + "blink.bit", content=FILE).status_code == 200
    assert len(seen) > 2
    assert set(seen) == {b"the old one"}
    assert board.files() == {"blink.bit": FILE}


def test_nothing_is_written_to_this_machine(client, board, tmp_path):
    before = {path for path in tmp_path.rglob("*")}
    assert client.post(PATH + "blink.bit", content=FILE).status_code == 200
    assert {path for path in tmp_path.rglob("*")} - before == {board.uploads / "blink.bit"}


@pytest.mark.parametrize("sent, name", [
    ("a%20b%26c.bit", "a b&c.bit"), ("%24%28touch%20x%29%3Brm%20-rf%20.", "$(touch x);rm -rf ."),
    ("-rf", "-rf"), ("%27%22%60", "'\"`"), ("a%5C..%5Cx", "a\\..\\x"), ("a..", "a.."), ("gr%C3%BCn.bit", "grün.bit"),
    ("a%3Fb", "a?b"), ("a%22%20result%3Dstored", 'a" result=stored'), ("%C3%BC" * 100, "ü" * 100),
    ("x" * 200, "x" * 200),
])
def test_names_that_are_names(client, board, lines, sent, name):
    answer = client.post(PATH + sent, content=b"x")
    assert answer.status_code == 200
    assert answer.json()["name"] == name
    assert board.files() == {name: b"x"}
    assert board.commands == []  # nothing on the board is run, with a name or without
    assert all(os.path.dirname(path) == "Uploads" for path in board.paths)
    assert len(re.findall(r"result=(\w+)$", lines()[0])) == 1
    assert lines()[0].isascii()


@pytest.mark.parametrize("sent, why", [
    ("", "empty"), (".profile", "dot"), ("%2E", "dot"), ("%2e%2e", "dot"), ("%2e%2e%2f.profile", "dot"),
    ("a/b", "'/'"), ("a%2Fb", "'/'"), ("a%2F%2E%2E%2F%2E%2E%2Fb", "'/'"), ("%2Fetc%2Fx", "'/'"), ("a/", "'/'"),
    ("a%0Ab", "control"), ("a%0A", "control"), ("%0A", "control"), ("a%00", "control"), ("%1B%5Bm", "control"),
    ("a%7F", "control"), ("a%C2%85b", "control"), ("a%FFb", "UTF-8"), ("x" * 201, "200 bytes"),
    ("%C3%BC" * 101, "200 bytes"),
])
def test_names_of_every_bad_kind(client, board, lines, sent, why):
    answer = client.post(PATH + sent, content=FILE)
    failed(answer, 400, "refused", why)
    assert board.connections == []
    assert lines() == [f"POST {PATH}{sent} 400 token=web file=- bytes=0 result=refused"]


def test_a_question_mark_that_is_not_encoded(client, board):
    failed(client.post(PATH + "a?b.bit", content=FILE), 400, "refused", "%3F")
    assert board.connections == []


def test_who_may(site, board, lines):
    other = site.client(OTHER)
    answer = other.post(PATH + "blink.bit", content=FILE)
    assert answer.status_code == 403
    assert "'upload'" in answer.json()["error"]
    assert other.post(PATH + "%2e%2e", content=FILE).status_code == 403  # the right is looked at first
    assert site.client("wrong").post(PATH + "blink.bit", content=FILE).status_code == 401
    assert site.client().post("/api/ports/1/4/power", json={"action": "off"}).status_code == 403
    assert board.connections == []
    assert lines()[0] == f"POST {PATH}blink.bit 403 token=other file=- bytes=0 result=refused"


@pytest.mark.parametrize("place, status", [("1/5", 403), ("1/51", 403), ("3/1", 400), ("1/x", 400), ("1/04", 400)])
def test_a_place_that_is_no_board(client, board, place, status):
    assert client.post(f"/api/ports/{place}/uploads/x", content=FILE).status_code == status
    assert board.connections == []


def test_a_port_that_is_never_switched_takes_files(site, board):
    site.gateway.write(never_switch=[[1, 4]])
    assert site.client().post(PATH + "x", content=b"x").status_code == 200


def test_a_gateway_that_takes_no_files(site, board):
    del site.gateway.settings["uploads"]
    site.gateway.write()
    failed(site.client().post(PATH + "x", content=b"x"), 503, "not-set-up", "'uploads'")


def test_a_board_that_is_off(client, board, lines):
    board.stop()
    failed(client.post(PATH + "x", content=FILE), 502, "no-answer", "did not answer (", "refused",
           "switch 1 port 4: ", "Nothing was written to the board")
    assert lines()[0].endswith('502 token=web file="x" bytes=0 result=no-answer')


def test_a_board_that_never_answers(site, board):
    site.limits(STEP_WAIT=0.5)
    board.silent = True
    failed(site.client().post(PATH + "x", content=FILE), 502, "no-answer", "within 0.5 seconds",
           "Nothing was written to the board")


def test_a_board_that_refuses_the_key(client, board, lines):
    board.accepts = paramiko.ECDSAKey.generate()
    failed(client.post(PATH + "x", content=FILE), 502, "login", "refused the gateway's ssh key",
           "Nothing was written to the board")
    assert len(board.logins) == 1
    assert board.files() == {}
    assert lines()[0].endswith("result=login")


def test_a_board_that_goes_away_during_the_login(client, board):
    board.logins = type("Logins", (list,), {"append": lambda self, login: board.vanish()})()
    failed(client.post(PATH + "x", content=FILE), 502, "no-answer")
