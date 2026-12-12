"""The real service in a process of its own, stopped and killed in the middle of a cycle. The poe package and its SNMP
library are the real ones too; only the net-snmp programs are scripts, which act on a directory instead of a switch."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from fpgas_online_gw import app, state
from tests.conftest import TOKEN
from tests.test_cli import free_port

ADMIN, DETECT = "1.3.6.1.2.1.105.1.1.1.3", "1.3.6.1.2.1.105.1.1.1.6"

# snmpset ... <host> <oid> i <1 or 2>. `slow` holds the seconds it takes before the switch does it.
SNMPSET = """#!/bin/sh
while [ $# -gt 3 ]; do shift; done
echo "${1##*.} $3" >> DIR/asked
[ -e DIR/slow ] && sleep "$(cat DIR/slow)"
echo "$3" > "DIR/port.${1##*.}"
echo "${1##*.} $3" >> DIR/done
echo ".$1 = INTEGER: $3"
"""

# snmpbulkwalk ... <host> <oid>
SNMPBULKWALK = f"""#!/bin/sh
while [ $# -gt 1 ]; do shift; done
case $1 in
{ADMIN}) for n in 1 2 3 4 5 6; do echo ".$1.1.$n = INTEGER: $(cat DIR/port.$n)"; done ;;
{DETECT}) for n in 1 2 3 4 5 6; do echo ".$1.1.$n = INTEGER: 2"; done ;;
*) echo ".$1 = No Such Object available on this agent at this OID" ;;
esac
"""

IP = """#!/bin/sh\necho '[{"addr_info": [{"local": "10.21.0.1"}]}]'\n"""


class Site:
    def __init__(self, gateway, directory):
        self.gateway = gateway
        self.directory = directory
        self.output = directory / "output"
        self.services = []
        self.port = free_port()
        gateway.write(port=self.port)
        for port in range(1, 7):
            (directory / f"port.{port}").write_text("1\n")
        programs = {"snmpset": SNMPSET, "snmpbulkwalk": SNMPBULKWALK, "snmpget": IP, "ping": IP, "ip": IP}
        for name, text in programs.items():
            (directory / name).write_text(text.replace("DIR", str(directory)))
            (directory / name).chmod(0o755)

    def slow(self, seconds):
        """The next writes take so long."""
        (self.directory / "slow").write_text(str(seconds))

    def writes(self, what="done"):
        """The writes that were asked of the switch, or that it has done: "4 2" is port 4 off."""
        path = self.directory / what
        return path.read_text().splitlines() if path.exists() else []

    def power(self, port=4):
        return {"1": "on", "2": "off"}[(self.directory / f"port.{port}").read_text().strip()]

    def noted(self):
        path = self.gateway.state / state.NAME
        return json.loads(path.read_text())["switch_on"] if path.exists() else []

    def until(self, what, seconds=15):
        deadline = time.monotonic() + seconds
        while not what():
            assert time.monotonic() < deadline, self.output.read_text()
            time.sleep(0.02)

    def start(self, off_seconds=0.5):
        before = self.output.read_text().count("running on") if self.output.exists() else 0
        with open(self.output, "a") as f:
            service = subprocess.Popen(
                [sys.executable, "-m", "tests.serve", str(off_seconds), "serve", "--config", self.gateway.gw_yaml],
                cwd=Path(__file__).parent.parent, stdout=f, stderr=f, start_new_session=True,
                env=os.environ | {"PATH": f"{self.directory}:{os.environ['PATH']}"})
        self.services.append(service)
        self.until(lambda: self.output.read_text().count("running on") > before or service.poll() is not None)
        assert service.poll() is None, self.output.read_text()
        return service

    def ask(self, action):
        """Ask for port 4, and give the open connection."""
        body = json.dumps({"action": action})
        caller = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        caller.sendall(f"POST /api/ports/1/4/power HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer {TOKEN}\r\n"
                       f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode())
        return caller

    def answer(self, caller):
        with caller:
            return b"".join(iter(lambda: caller.recv(65536), b"")).decode()


@pytest.fixture
def site(gateway, tmp_path):
    directory = tmp_path / "switch"
    directory.mkdir()
    site = Site(gateway, directory)
    yield site
    for service in site.services:
        if service.poll() is None:
            os.killpg(service.pid, signal.SIGKILL)
        service.wait()


def test_a_cycle(site):
    site.start()
    answer = site.answer(site.ask("cycle"))
    assert answer.startswith("HTTP/1.1 200 ")
    assert '"state":"on"' in answer
    assert site.writes() == ["4 2", "4 1"]
    assert site.answer(site.ask("off")).startswith("HTTP/1.1 429 ")
    assert "POST /api/ports/1/4/power 200 token=web action=cycle result=on" in site.output.read_text()
    assert TOKEN not in site.output.read_text()


def test_a_caller_that_hangs_up_does_not_stop_the_cycle(site):
    service = site.start()
    site.slow(0.5)
    caller = site.ask("cycle")
    site.until(lambda: site.writes("asked") == ["4 2"])
    caller.close()
    site.until(lambda: site.writes() == ["4 2", "4 1"])
    site.until(lambda: site.noted() == [])
    assert site.power() == "on"
    assert service.poll() is None


@pytest.mark.parametrize("hangs_up", [False, True])
@pytest.mark.parametrize("to_the_group", [False, True])
def test_a_sigterm_in_the_middle_of_a_cycle(site, hangs_up, to_the_group):
    """To the group: systemd sends it to the snmpset as well, unless the unit says KillMode=mixed."""
    service = site.start()
    site.slow(0.5)
    caller = site.ask("cycle")
    site.until(lambda: site.writes("asked") == ["4 2"])
    if hangs_up:
        caller.close()
    (os.killpg if to_the_group else os.kill)(service.pid, signal.SIGTERM)
    service.wait(20)
    assert site.power() == "on"
    assert site.writes()[-1] == "4 1"
    assert site.noted() == []
    if not hangs_up:
        # a killed "off" is one that was not confirmed
        assert site.answer(caller).startswith("HTTP/1.1 502 " if to_the_group else "HTTP/1.1 200 ")


def test_a_kill_when_the_port_is_off(site):
    service = site.start(off_seconds=60)
    site.ask("cycle").close()
    site.until(lambda: site.writes() == ["4 2"])
    service.kill()
    service.wait()
    assert site.power() == "off"
    assert site.noted() == [[1, 4]]
    site.start()
    site.until(lambda: site.noted() == [])
    assert site.power() == "on"
    assert "switch 1 port 4: the last run ended before the switch had confirmed it on" in site.output.read_text()
    assert site.answer(site.ask("off")).startswith("HTTP/1.1 429 ")  # held as after any "on"


@pytest.mark.parametrize("action", ["cycle", "off"])
def test_a_kill_whose_snmpset_lives_on(site, action):
    """The "off" of the killed service arrives while the next one is already there: it must not be the last word."""
    service = site.start()
    site.slow(1.5)
    site.ask(action).close()
    site.until(lambda: site.writes("asked") == ["4 2"])
    service.kill()
    service.wait()
    site.slow(0)
    assert site.power() == "on"
    site.start()
    assert site.writes()[0] == "4 2"  # the start has waited for it
    if action == "cycle":
        site.until(lambda: site.noted() == [])
        assert site.power() == "on"
    else:
        assert (site.power(), site.noted()) == ("off", [])  # it was asked to be off


def test_a_kill_in_the_middle_of_an_on(site):
    (site.directory / "port.4").write_text("2\n")
    service = site.start()
    site.slow(5)
    site.ask("on").close()
    site.until(lambda: site.writes("asked") == ["4 1"])
    os.killpg(service.pid, signal.SIGKILL)  # with its snmpset, so the switch never hears of it
    service.wait()
    site.slow(0)
    assert site.power() == "off"
    site.start()
    site.until(lambda: site.noted() == [])
    assert site.power() == "on"


def test_a_cycle_whose_on_fails_is_ended_by_the_running_service(site):
    site.start(off_seconds=3)
    site.ask("cycle").close()
    site.until(lambda: site.writes() == ["4 2"])
    program = site.directory / "snmpset"
    whole = program.read_text()
    broken = site.directory / "broken"
    broken.write_text("#!/bin/sh\necho 'Timeout: No Response' >&2\nexit 1\n")
    broken.chmod(0o755)
    broken.replace(program)
    site.until(lambda: "502 token=web action=cycle result=not-confirmed" in site.output.read_text())
    assert (site.power(), site.noted()) == ("off", [[1, 4]])
    broken.write_text(whole)
    broken.chmod(0o755)
    broken.replace(program)
    site.until(lambda: site.noted() == [])  # the pause is 10 seconds
    assert site.power() == "on"


def test_a_body_that_never_arrives_does_not_hold_the_stop(site):
    service = site.start()
    caller = socket.create_connection(("127.0.0.1", site.port), timeout=20)
    with caller:
        caller.sendall(f"POST /api/ports/1/4/power HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer {TOKEN}\r\n"
                       'Content-Length: 16\r\n\r\n{"act'.encode())
        time.sleep(0.5)
        service.send_signal(signal.SIGTERM)
        service.wait(app.BODY_WAIT + 8)
        assert b"HTTP/1.1 408 " in caller.recv(65536)
    assert site.writes() == []


def test_a_caller_that_hangs_up_in_its_body_is_no_fault_of_the_service(site):
    site.start()
    with socket.create_connection(("127.0.0.1", site.port), timeout=20) as caller:
        caller.sendall(f"POST /api/ports/1/4/power HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer {TOKEN}\r\n"
                       'Content-Length: 16\r\n\r\n{"act'.encode())
        time.sleep(0.3)
    site.until(lambda: "400 token=web action=- result=refused" in site.output.read_text())
    assert "Traceback" not in site.output.read_text()
    assert site.writes() == []


def test_the_service_answers_while_it_switches_on_what_was_left(site):
    (site.gateway.state / state.NAME).write_text('{"switch_on": [[1, 4]]}')
    site.slow(1)
    site.start()
    with urllib.request.urlopen(f"http://127.0.0.1:{site.port}/healthz", timeout=5) as answer:
        assert answer.status == 200
    assert site.noted() == [[1, 4]]
    site.until(lambda: site.noted() == [])
