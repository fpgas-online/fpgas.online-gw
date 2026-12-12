"""Uploads through the real HTTP server, as a caller on a socket sees them, and to a real sshd when there is one."""

import getpass
import http.client
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from fpgas_online_gw import app as app_module
from fpgas_online_gw import upload
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import load_config
from tests.board import ADDRESSES
from tests.conftest import TOKEN
from tests.test_power import until
from tests.test_upload import FILE, PATH, board, lines, site  # noqa: F401 (fixtures)
from tests.test_upload_faults import OLD, old  # noqa: F401 (fixtures)

LARGE = 20_000_000  # more than the sockets between a caller and the service hold


@pytest.fixture
def served(site):  # noqa: F811
    """The TCP port of the real server; its largest file is LARGE."""
    site.gateway.write(uploads=site.gateway.settings["uploads"] | {"max_bytes": LARGE})
    server = uvicorn.Server(uvicorn.Config(create_app(load_config(site.gateway.gw_yaml)), port=0, access_log=False))
    thread = threading.Thread(target=server.run)
    thread.start()
    until(lambda: server.started)
    site.server = server
    yield server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    thread.join(20)
    assert not thread.is_alive()


def head(length, path=PATH + "x"):
    return (f"POST {path} HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {length}\r\n"
            "Connection: close\r\n\r\n").encode()


def post(port, body, path=PATH + "x", **headers):
    """As http.client does it: all of the body, then the answer is read."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    connection.request("POST", path, body, {"Authorization": f"Bearer {TOKEN}", "Connection": "close"} | headers)
    answer = connection.getresponse()
    return answer.status, answer.read().decode()


def test_a_large_file(served, board):  # noqa: F811
    body = os.urandom(LARGE)
    began = time.monotonic()
    assert post(served, body)[0] == 200
    # far from the 40 ms for each piece that a connection without TCP_NODELAY takes
    assert time.monotonic() - began < LARGE / upload.PIECE * 0.02
    assert board.files() == {"x": body}


@pytest.mark.parametrize("why, status", [("off", 502), ("too large", 413), ("a bad name", 400), ("no token", 401)])
def test_an_answer_before_the_end_of_the_body_is_not_lost(served, board, why, status):  # noqa: F811
    if why == "off":
        board.stop()
    body = b"x" * (LARGE + (why == "too large"))
    headers = {"Authorization": "Bearer wrong"} if why == "no token" else {}
    for _ in range(5):
        found, answer = post(served, body, PATH + ("%2e%2e" if why == "a bad name" else "x"), **headers)
        assert found == status
        assert '"error":' in answer


def test_a_caller_that_hangs_up_in_the_middle(served, board, old, lines):  # noqa: F811
    with socket.create_connection(("127.0.0.1", served)) as caller:
        caller.sendall(head(LARGE) + FILE)
        until(lambda: len(board.files()) == 2)
    until(lines)
    assert "result=hung-up" in lines()[0]
    assert board.files() == OLD


def test_a_caller_that_hangs_up_when_all_is_sent(site, served, board, old, lines):  # noqa: F811
    """The board has all of it, and waits to tell its size; then the caller goes."""
    asked, end = threading.Event(), threading.Event()
    board.before_stat = lambda: asked.set() or end.wait(10)
    with socket.create_connection(("127.0.0.1", served)) as caller:
        caller.sendall(head(1000) + b"x" * 1000)
        assert asked.wait(10)  # so the service has read all of the body, and the board has confirmed it
    until(lambda: not site.server.server_state.connections)  # the service has seen the caller go
    end.set()
    until(lines)
    assert "bytes=1000 result=hung-up" in lines()[0]
    assert board.files() == OLD


def test_a_body_that_is_longer_than_it_says(served, board):  # noqa: F811
    """HTTP ends a body at its Content-Length: what follows is not a part of the file."""
    with socket.create_connection(("127.0.0.1", served), timeout=20) as caller:
        caller.sendall(head(1000) + b"x" * 1500)
        assert b" 200 OK" in caller.recv(1000)
    assert board.files() == {"x": b"x" * 1000}


def test_a_body_without_an_end(served, board, old, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_module, "LINGER", 0.5)
    request = head(0).replace(b"Content-Length: 0", b"Transfer-Encoding: chunked")
    request = request.replace(b"Connection: close\r\n", b"")  # the caller would keep it
    with socket.create_connection(("127.0.0.1", served), timeout=20) as caller:
        caller.sendall(request)
        with pytest.raises(OSError):  # the service hangs up
            while True:
                caller.sendall(b"10000\r\n" + b"x" * 0x10000 + b"\r\n")
    until(lambda: board.files() == OLD)


def test_a_stop_lets_an_upload_end(site, served, board):  # noqa: F811
    end, answers = threading.Event(), []
    board.before_write = lambda offset, data: end.wait(10) and None
    caller = threading.Thread(target=lambda: answers.append(post(served, FILE)))
    caller.start()
    until(board.files)
    site.server.should_exit = True
    time.sleep(0.5)
    end.set()
    caller.join(20)
    assert answers[0][0] == 200
    assert board.files() == {"x": FILE}


@pytest.mark.skipif(not Path("/usr/sbin/sshd").exists(), reason="there is no sshd here")
def test_a_real_sshd(site, board, served, tmp_path, monkeypatch):  # noqa: F811
    """OpenSSH's server and its sftp, as on a board; only its user and port are others."""
    for name, key in (("host_key", board.host_key), ("login_key", board.accepts)):
        key.write_private_key_file(str(tmp_path / name))
    (tmp_path / "authorized_keys").write_text(f"{board.accepts.get_name()} {board.accepts.get_base64()}\n")
    with socket.create_server((ADDRESSES[0], 0)) as free:
        port = free.getsockname()[1]
    (tmp_path / "sshd_config").write_text(
        f"ListenAddress {ADDRESSES[0]}\nPort {port}\nHostKey {tmp_path}/host_key\nUsePAM no\nStrictModes no\n"
        f"AuthorizedKeysFile {tmp_path}/authorized_keys\nPidFile none\nPasswordAuthentication no\n"
        f"Subsystem sftp internal-sftp -d {board.home}\n")
    monkeypatch.setattr(upload, "PORT", port)
    monkeypatch.setattr(upload, "USER", getpass.getuser())
    said = tmp_path / "said"
    with open(said, "w") as f:
        sshd = subprocess.Popen([shutil.which("sshd", path="/usr/sbin"), "-D", "-e", "-f", tmp_path / "sshd_config"],
                                stderr=f)
    try:
        until(lambda: "listening on" in said.read_text() or sshd.poll() is not None)
        for body in (FILE, b"another"):  # the second one replaces the first
            assert post(served, body, PATH + "%24%28id%29%20x")[0] == 200, said.read_text()
            assert board.files() == {"$(id) x": body}
        (board.uploads / "dir" / "inner").mkdir(parents=True)
        status, answer = post(served, FILE, PATH + "dir")
        assert status == 502
        assert "Nothing of it is left on the board" in answer
        assert sorted(path.name for path in board.uploads.iterdir()) == ["$(id) x", "dir"]
    finally:
        sshd.terminate()
        sshd.wait(10)
