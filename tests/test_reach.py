import pytest

from fpgas_online_gw import reach


@pytest.fixture
def ping(tmp_path, monkeypatch):
    """Puts a program called ping, with this shell script, in place of the real one."""
    def install(script):
        program = tmp_path / "ping"
        program.write_text(f"#!/bin/sh\n{script}\n")
        program.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    return install


def test_an_answer(ping, tmp_path):
    ping(f'echo "$@" > {tmp_path}/args')
    assert reach.answers("10.21.1.4") is True
    assert (tmp_path / "args").read_text().split()[-1] == "10.21.1.4"


def test_no_answer(ping):
    ping("exit 1")
    assert reach.answers("10.21.1.4") is False


@pytest.mark.parametrize("script", ["echo 'ping: connect: Network is unreachable' >&2; exit 2", "kill -9 $$"])
def test_a_ping_that_fails_is_not_no_answer(ping, script):
    ping(script)
    with pytest.raises(reach.PingError, match="exit status"):
        reach.answers("10.21.1.4")


def test_the_reason_ping_gives_is_passed_on(ping):
    ping("echo 'ping: connect: Network is unreachable' >&2; exit 2")
    with pytest.raises(reach.PingError, match="Network is unreachable"):
        reach.answers("10.21.1.4")


def test_no_ping_program(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(reach.PingError, match="cannot be run"):
        reach.answers("10.21.1.4")


def test_a_ping_that_hangs(ping, monkeypatch):
    monkeypatch.setattr(reach, "TIMEOUT", 0.2)
    ping("exec sleep 5")
    with pytest.raises(reach.PingError, match="did not end"):
        reach.answers("10.21.1.4")
