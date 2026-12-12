import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from fpgas_online_gw import reach
from fpgas_online_gw.errors import BusyError, ConfigError
from fpgas_online_gw.ports import BoardPort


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
    assert reach.answers("10.21.1.4", "v2104") is True
    assert (tmp_path / "args").read_text().split()[-3:] == ["-I", "v2104", "10.21.1.4"]


@pytest.mark.skipif(shutil.which("ping") is None, reason="this machine has no ping")
def test_the_real_ping_makes_a_missing_interface_an_error_not_no_answer():
    # nothing is sent: ping stops when it cannot bind
    with pytest.raises(reach.PingError, match="no-such-if"):
        reach.answers("192.0.2.1", "no-such-if")


def test_no_answer(ping):
    ping("exit 1")
    assert reach.answers("10.21.1.4", "v2104") is False


@pytest.mark.parametrize("script", ["echo 'ping: connect: Network is unreachable' >&2; exit 2", "kill -9 $$"])
def test_a_ping_that_fails_is_not_no_answer(ping, script):
    ping(script)
    with pytest.raises(reach.PingError, match="exit status"):
        reach.answers("10.21.1.4", "v2104")


def test_the_reason_ping_gives_is_passed_on(ping):
    ping("echo 'ping: connect: Network is unreachable' >&2; exit 2")
    with pytest.raises(reach.PingError, match="Network is unreachable"):
        reach.answers("10.21.1.4", "v2104")


def test_no_ping_program(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(reach.PingError, match="cannot be run"):
        reach.answers("10.21.1.4", "v2104")


def test_a_ping_that_hangs(ping, monkeypatch):
    monkeypatch.setattr(reach, "TIMEOUT", 0.2)
    ping("exec sleep 5")
    with pytest.raises(reach.PingError, match="did not end"):
        reach.answers("10.21.1.4", "v2104")


def board(port):
    return BoardPort(1, port, f"10.21.1.{port}", f"v21{port:02}")


@pytest.fixture
def slow_ping(monkeypatch):
    """answers() waits for `gate`, notes the address, and says yes."""
    class Slow:
        def __call__(self, address, interface):
            self.seen.append((address, interface))
            self.gate.wait(5)
            return True

    slow = Slow()
    slow.gate, slow.seen = threading.Event(), []
    monkeypatch.setattr(reach, "answers", slow)
    yield slow
    slow.gate.set()


def until(condition):
    for _ in range(500):
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("did not happen within 5 seconds")


def test_callers_of_one_port_share_its_ping(slow_ping):
    pings = reach.Pings()
    with ThreadPoolExecutor(5) as pool:
        answers = [pool.submit(pings.answers, board(4)) for _ in range(5)]
        until(lambda: slow_ping.seen)
        time.sleep(0.2)  # the other callers come
        ended = datetime.now().astimezone()
        slow_ping.gate.set()
        results = {a.result(5) for a in answers}
    assert slow_ping.seen == [("10.21.1.4", "v2104")]
    ((answered, began),) = results
    assert answered is True
    assert began < ended  # the time is the ping's start
    pings.answers(board(4))
    assert len(slow_ping.seen) == 2  # an answer is not kept


def test_eight_ports_at_once_and_no_more(slow_ping):
    pings = reach.Pings()
    with ThreadPoolExecutor(8) as pool:
        running = [pool.submit(pings.answers, board(port)) for port in range(1, 9)]
        until(lambda: len(slow_ping.seen) == 8)
        with pytest.raises(BusyError, match="pings: 8 are running"):
            pings.answers(board(9))
        slow_ping.gate.set()
        assert all(r.result(5)[0] for r in running)
    assert pings.answers(board(9))[0] is True


@pytest.fixture
def ip(tmp_path, monkeypatch):
    """Puts a program called ip, with this shell script, in place of the real one."""
    def install(script):
        program = tmp_path / "ip"
        program.write_text(f"#!/bin/sh\n{script}\n")
        program.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    return install


def links(*addresses):
    return json.dumps([{"ifname": "x"}, *({"ifname": "y", "addr_info": [{"family": "inet", "local": a}]}
                                          for a in addresses)])


def test_a_machine_on_the_boards_network(ip):
    ip(f"echo '{links('127.0.0.1', '10.21.0.1')}'")
    reach.check_network("10.21")


@pytest.mark.parametrize("addresses", [[], ["127.0.0.1", "10.22.0.1", "110.21.0.1"]])
def test_a_machine_that_is_not(ip, addresses):
    ip(f"echo '{links(*addresses)}'")
    with pytest.raises(ConfigError, match="no address in the boards' network 10.21.0.0/16"):
        reach.check_network("10.21")


@pytest.mark.parametrize("script", ["echo 'no permission' >&2; exit 1", "echo not json"])
def test_an_ip_program_that_fails(ip, script):
    ip(script)
    with pytest.raises(ConfigError, match="^ip "):
        reach.check_network("10.21")
