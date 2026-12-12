"""Does the computer on a port answer a ping?"""

import ipaddress
import json
import subprocess
from datetime import datetime

from fpgas_online_gw.errors import BusyError, ConfigError, GatewayError
from fpgas_online_gw.shared import Shared

# Three requests, 0.2 s apart (the least an ordinary user may ask for), then at most 1 s of waiting: one lost packet is
# not a computer that is off.
PING = ["ping", "-4", "-n", "-q", "-c", "3", "-i", "0.2", "-W", "1"]
TIMEOUT = 10
MOST_PINGS = 8  # ports pinged at once


class PingError(GatewayError):
    """The ping could not be run, so it says nothing about the computer."""


def _run(command):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except OSError as exc:
        raise PingError(f"{command[0]} cannot be run: {exc.strerror}") from None
    except subprocess.TimeoutExpired:
        raise PingError(f"{command[0]} did not end within {TIMEOUT} seconds") from None


def answers(address, interface):
    """True when `address` answered, False when it did not; PingError when ping itself failed. ping's exit status is 0
    for an answer, 1 for none, and anything else for a fault of its own.

    The ping leaves through `interface` or not at all. Without that, a missing interface would send it the default way,
    out of the site, where it finds no answer or a stranger's. The gateway's address would not do instead of the
    interface: every port's interface has the same one."""
    done = _run([*PING, "-I", interface, address])
    if done.returncode not in (0, 1):
        raise PingError(f"ping failed (exit status {done.returncode}): {' '.join(done.stderr.split())}")
    return done.returncode == 0


class Pings:
    """One ping for each port at a time, shared by the callers that come meanwhile. One per process."""

    def __init__(self):
        self._shared = Shared(MOST_PINGS)

    def answers(self, board):
        """(answers() for a ports.BoardPort, when its ping began); BusyError when too many other ports are being
        pinged."""
        def job():
            began = datetime.now().astimezone()
            return answers(board.address, board.interface), began

        try:
            future = self._shared.start((board.switch, board.port), job)
        except BusyError as exc:
            raise BusyError(f"pings: {exc}") from None
        return future.result()  # it ends: _run has a time limit


def check_network(board_network):
    """ConfigError unless this machine has an address in the boards' network."""
    try:
        done = _run(["ip", "-j", "-4", "address"])
    except PingError as exc:
        raise ConfigError(str(exc)) from None
    if done.returncode != 0:
        raise ConfigError(f"ip failed (exit status {done.returncode}): {' '.join(done.stderr.split())}")
    network = ipaddress.ip_network(f"{board_network}.0.0/16")
    try:
        links = json.loads(done.stdout)
    except ValueError:
        raise ConfigError("ip did not answer with JSON") from None
    addresses = [info["local"] for link in links for info in link.get("addr_info", []) if "local" in info]
    if not any(ipaddress.ip_address(address) in network for address in addresses):
        raise ConfigError(f"this machine has no address in the boards' network {network} ('board_network')")
