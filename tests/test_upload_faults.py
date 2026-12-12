"""Uploads that go wrong at the board, at the caller, or in the number of them."""

import asyncio
import threading
import time

import paramiko
import pytest

from fpgas_online_gw import app as app_module
from fpgas_online_gw import upload
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import load_config
from tests.conftest import TOKEN
from tests.test_power import until
from tests.test_upload import (  # noqa: F401 (fixtures)
    FILE,
    LEFT_AS_IT_WAS,
    MOST,
    PATH,
    board,
    client,
    failed,
    lines,
    site,
)

OLD = {"x": b"the old one"}


@pytest.fixture
def old(board):  # noqa: F811
    (board.uploads / "x").write_bytes(OLD["x"])


@pytest.mark.parametrize("pinned", ["another", "another kind", "another board", "a wrong one of two"])
def test_a_host_key_that_is_not_pinned(site, board, lines, pinned):  # noqa: F811
    other = paramiko.ECDSAKey.generate()
    if pinned == "another":
        site.pin(other)
    elif pinned == "another kind":
        site.pin(paramiko.RSAKey.generate(2048))
    elif pinned == "another board":
        site.pin(board.host_key, pattern="127.0.1.5")
    else:
        site.pin(other, paramiko.ECDSAKey.generate())
    failed(site.client().post(PATH + "x", content=FILE), 502, "host-key", "Nothing was written to the board")
    assert board.logins == []
    assert board.paths == []
    assert site.known_hosts.read_text().count("\n") == (2 if "two" in pinned else 1)  # nothing was learned
    assert lines()[0].endswith("bytes=0 result=host-key")
    if pinned == "another board":
        assert board.connections == []


def test_one_of_two_pinned_host_keys(site, board):  # noqa: F811
    site.pin(paramiko.ECDSAKey.generate(), board.host_key)
    assert site.client().post(PATH + "x", content=FILE).status_code == 200


def test_the_kind_of_host_key_that_is_pinned_is_asked_for(site, board):  # noqa: F811
    rsa = paramiko.RSAKey.generate(2048)
    board.more_host_keys.append(rsa)  # the board has both; ssh prefers the other
    site.pin(rsa)
    assert site.client().post(PATH + "x", content=FILE).status_code == 200


def test_a_board_that_goes_away_in_the_middle(client, board, old):  # noqa: F811
    board.before_write = lambda offset, data: board.vanish() if offset else None
    answer = client.post(PATH + "x", content=FILE)
    failed(answer, 502, "transfer", "the board had confirmed 32768 bytes", "What had its name before is as it was",
           "may be left on the board as Uploads/.fpgas-gw-")
    files = board.files()
    assert files.pop("x") == OLD["x"]
    left, = files
    assert f"Uploads/{left}" in answer.json()["error"]


def test_a_board_that_hangs_in_the_middle(site, board, old, lines):  # noqa: F811
    site.limits(STEP_WAIT=0.5, REMOVE_WAIT=0.3)
    end = threading.Event()
    board.before_write = lambda offset, data: end.wait(10) and None if offset else None
    began = time.monotonic()
    answer = site.client().post(PATH + "x", content=FILE)
    assert time.monotonic() - began < 5
    failed(answer, 502, "transfer", "32768 bytes", "nothing more for 0.5 seconds", "may be left on the board as")
    assert lines()[0].endswith("bytes=32768 result=transfer")
    end.set()  # it comes back: what it still does must not touch the name
    time.sleep(0.3)
    assert board.files()["x"] == OLD["x"]


def test_a_board_that_hangs_for_a_moment(site, board, old):  # noqa: F811
    site.limits(STEP_WAIT=0.5, REMOVE_WAIT=5)
    board.before_write = lambda offset, data: time.sleep(1) if offset else None
    failed(site.client().post(PATH + "x", content=FILE), 502, "transfer", LEFT_AS_IT_WAS)
    assert board.files() == OLD


def test_a_full_disk(client, board, old):  # noqa: F811
    board.before_write = lambda offset, data: paramiko.SFTPServer.convert_errno(28) if offset else None
    failed(client.post(PATH + "x", content=FILE), 502, "transfer", "32768 bytes", "the transfer failed (",
           LEFT_AS_IT_WAS)
    assert board.files() == OLD


def test_a_board_that_has_less_than_it_confirmed(client, board, old):  # noqa: F811
    board.size_is_off_by = -1
    failed(client.post(PATH + "x", content=FILE), 502, "transfer", "102399 bytes of the file's 102400", LEFT_AS_IT_WAS)
    assert board.files() == OLD


def test_a_board_without_the_directory(client, board):  # noqa: F811
    board.uploads.rmdir()
    failed(client.post(PATH + "x", content=FILE), 502, "transfer", "0 bytes", "Nothing of it is left")


def test_a_directory_that_has_the_name(client, board):  # noqa: F811
    (board.uploads / "x" / "inner").mkdir(parents=True)
    failed(client.post(PATH + "x", content=FILE), 502, "transfer", LEFT_AS_IT_WAS)
    assert [path.name for path in board.uploads.iterdir()] == ["x"]


def test_a_rename_that_nobody_answered(site, board, old):  # noqa: F811
    board.before_rename = board.vanish
    failed(site.client().post(PATH + "x", content=FILE), 502, "transfer",
           "The board has the whole file or what was there before under that name")


def test_a_rename_that_was_answered_too_late(site, board, old):  # noqa: F811
    site.limits(STEP_WAIT=0.5, REMOVE_WAIT=5)
    board.before_rename = lambda: time.sleep(1)
    failed(site.client().post(PATH + "x", content=FILE), 502, "transfer",
           "The whole file is on the board all the same, under its name")
    assert board.files() == {"x": FILE}


def test_the_limit_of_the_whole(site, board, old, lines):  # noqa: F811
    site.limits(WHOLE_WAIT=1)
    board.before_write = lambda offset, data: time.sleep(0.4)
    failed(site.client().post(PATH + "x", content=FILE), 504, "too-long", "not ended after 1 seconds", LEFT_AS_IT_WAS)
    assert board.files() == OLD
    assert lines()[0].endswith("result=too-long")


def test_the_times_add_up_to_less_than_the_callers_nginx_waits():
    assert upload.WHOLE_WAIT + upload.REMOVE_WAIT + upload.CLOSE_WAIT < 60


def test_a_file_that_is_too_large(client, board, old):  # noqa: F811
    assert client.post(PATH + "y", content=b"x" * MOST).status_code == 200
    (board.uploads / "y").unlink()
    board.connections.clear()
    failed(client.post(PATH + "x", content=b"x" * (MOST + 1)), 413, "too-large", f"more than {MOST} bytes")
    assert board.connections == []  # it was refused by its length
    failed(client.post(PATH + "x", content=iter([b"x" * 200_000] * 5)), 413, "too-large", LEFT_AS_IT_WAS)
    assert board.files() == OLD


class Caller:
    """A request given to the application message by message, as the HTTP server does."""

    def __init__(self, site, length=None, path=PATH + "x"):  # noqa: F811
        self.app = create_app(load_config(site.gateway.gw_yaml))
        headers = [(b"authorization", f"Bearer {TOKEN}".encode())]
        headers += [(b"content-length", str(length).encode())] if length is not None else []
        self.scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                      "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                      "headers": headers, "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 2)}
        self.sent = []

    def send(self, *messages):
        """The answer's status. Each message is a part of the body, None for the end, "gone" for a caller that hangs
        up, or a function to wait for; after the last one nothing more comes."""
        async def run():
            left = list(messages)

            async def receive():
                while left and callable(left[0]):
                    await asyncio.to_thread(left.pop(0))
                if not left:
                    await asyncio.sleep(60)
                message = left[0] if left[0] == "gone" else left.pop(0)
                if message == "gone":
                    return {"type": "http.disconnect"}
                return {"type": "http.request", "body": message or b"", "more_body": message is not None}

            async def send(message):
                self.sent.append(message)

            await self.app(self.scope, receive, send)
            return self.sent[0]["status"]
        return asyncio.run(run())


@pytest.mark.parametrize("parts", [[], [FILE], [FILE, None]])
def test_a_caller_that_hangs_up(site, board, old, lines, parts):  # noqa: F811
    assert Caller(site, len(FILE) if None in parts else None).send(*parts, "gone") == 400
    assert board.files() == OLD
    assert lines()[0].endswith(f"bytes={len(FILE) if parts else 0} result=hung-up")


@pytest.mark.parametrize("said", [len(FILE) - 1, len(FILE) + 1])
def test_a_body_of_another_length_than_it_says(site, board, old, lines, said):  # noqa: F811
    assert Caller(site, said).send(FILE, None) == 400
    assert board.files() == OLD
    assert lines()[0].endswith("result=refused")


def test_a_length_that_is_no_number(site, board):  # noqa: F811
    assert Caller(site, "-5").send(FILE, None) == 400
    assert board.connections == []


def test_a_body_that_stops_arriving(site, board, old, lines, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_module, "LINGER", 0.1)
    site.limits(STEP_WAIT=1)
    caller = Caller(site)
    assert caller.send(FILE) == 408
    assert b"nothing more of the body arrived for 1 seconds" in caller.sent[1]["body"]
    assert board.files() == OLD
    assert lines()[0].endswith("408 token=web file=\"x\" bytes=102400 result=body-late")


def test_the_body_is_taken_only_as_fast_as_the_board_takes_it(site, board):  # noqa: F811
    """It is never held whole: the next part is asked for when the board has confirmed the one before."""
    stored = []

    def look():
        stored.append(sum(len(data) for data in board.files().values()))

    parts = [part for _ in range(5) for part in (look, b"x" * 50_000)]
    assert Caller(site).send(*parts, look, None) == 200
    assert stored == [0, 50_000, 100_000, 150_000, 200_000, 250_000]


def test_one_upload_to_a_port_and_four_in_all(site, board, lines):  # noqa: F811
    begun, end = [], threading.Event()
    board.before_write = lambda offset, data: begun.append(1) or (end.wait(20) and None)
    client = site.client()  # noqa: F811
    with client:
        answers = []
        threads = [threading.Thread(target=lambda port=port: answers.append(
            client.post(f"/api/ports/{port}/uploads/x", content=FILE))) for port in ("1/1", "1/2", "1/3", "1/4")]
        for number, thread in enumerate(threads[:3], 1):
            thread.start()
            until(lambda: len(begun) == number)
        failed(client.post("/api/ports/1/2/uploads/y", content=FILE), 409, "under-way", "switch 1 port 2")
        threads[3].start()
        until(lambda: len(begun) == 4)
        answer = client.post("/api/ports/2/1/uploads/y", content=FILE)
        assert answer.status_code == 503
        assert "4 uploads are running" in answer.json()["error"]
        end.set()
        for thread in threads:
            thread.join(20)
        assert [answer.status_code for answer in answers] == [200] * 4
        assert client.post("/api/ports/1/2/uploads/y", content=FILE).status_code == 200  # the port is free again
    assert [line.split("result=")[1] for line in lines()] == ["under-way", "busy", *["stored"] * 5]


def test_the_port_is_free_after_a_failure(site, board):  # noqa: F811
    board.before_write = lambda offset, data: board.vanish()
    client = site.client()  # noqa: F811
    for _ in range(6):
        failed(client.post(PATH + "x", content=FILE), 502, "transfer")
    board.before_write = None
    assert client.post(PATH + "x", content=FILE).status_code == 200


def test_a_board_that_sends_without_end(site, board):  # noqa: F811
    """A visitor may be root on a board. What it sends must not fill this machine's memory."""
    board.silent = True
    sent = []

    def flood():
        until(lambda: board.connections)
        # a packet that says it has 2 GiB; its length fits the cipher's blocks, so paramiko goes on and reads it
        board.connections[0].sendall(b"SSH-2.0-x\r\n" + (2**31 - 4).to_bytes(4, "big"))
        try:
            while len(sent) < 100:
                board.connections[0].sendall(b"x" * 2**20)
                sent.append(1)
        except OSError:
            pass

    thread = threading.Thread(target=flood)
    thread.start()
    failed(site.client().post(PATH + "x", content=FILE), 502, "no-answer", "sent more than")
    thread.join(20)
    assert not thread.is_alive()
    assert len(sent) < 40


def test_an_interface_that_is_missing(site, board, monkeypatch):  # noqa: F811
    monkeypatch.undo()  # the port's own interface, v2104, is not on this machine
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(site.gateway.switches_yml))
    failed(site.client().post(PATH + "x", content=FILE), 500, "gateway", "v2104", "Nothing was written")


def test_the_port_is_free_while_the_board_still_hangs(site, board):  # noqa: F811
    site.limits(STEP_WAIT=0.5)
    board.silent = True
    with site.client() as client:  # noqa: F811
        for _ in range(3):
            failed(client.post(PATH + "x", content=FILE), 502, "no-answer")


def test_the_port_is_free_when_paramikos_reading_thread_has_died(site, board, monkeypatch):  # noqa: F811
    site.limits(STEP_WAIT=0.5)
    monkeypatch.setattr(paramiko.Transport, "run", lambda transport: None)
    board.silent = True
    with site.client() as client:  # noqa: F811
        for _ in range(3):
            failed(client.post(PATH + "x", content=FILE), 502, "no-answer")


def test_a_missing_thread(site, board, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    real = threading.Thread.start

    def none(thread):
        if "ThreadPoolExecutor" in thread.name:
            raise RuntimeError("can't start new thread")
        real(thread)

    app = create_app(load_config(site.gateway.gw_yaml))
    client = TestClient(app, raise_server_exceptions=False, headers={"Authorization": f"Bearer {TOKEN}"})  # noqa: F811
    monkeypatch.setattr(threading.Thread, "start", none)
    assert client.post(PATH + "x", content=FILE).status_code == 500
    monkeypatch.setattr(threading.Thread, "start", real)
    assert client.post(PATH + "x", content=FILE).status_code == 200


def test_the_connection_is_closed_at_the_end(client, board):  # noqa: F811
    assert client.post(PATH + "x", content=FILE).status_code == 200
    until(lambda: board.connections[0].fileno() == -1)  # the board closes its end when ours is closed
