"""Does the computer on a port answer a ping?"""

import subprocess

from fpgas_online_gw.errors import GatewayError

# Three requests, 0.2 s apart (the least an ordinary user may ask for), then at most 1 s of waiting: one lost packet is
# not a computer that is off.
PING = ["ping", "-4", "-n", "-q", "-c", "3", "-i", "0.2", "-W", "1"]
TIMEOUT = 10


class PingError(GatewayError):
    """The ping could not be run, so it says nothing about the computer."""


def answers(address):
    """True when `address` answered, False when it did not; PingError when ping itself failed. ping's exit status is 0
    for an answer, 1 for none, and anything else for a fault of its own (no route, no permission)."""
    try:
        done = subprocess.run([*PING, address], capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except OSError as exc:
        raise PingError(f"ping cannot be run: {exc.strerror}") from None
    except subprocess.TimeoutExpired:
        raise PingError(f"ping did not end within {TIMEOUT} seconds") from None
    if done.returncode not in (0, 1):
        raise PingError(f"ping failed (exit status {done.returncode}): {' '.join(done.stderr.split())}")
    return done.returncode == 0
