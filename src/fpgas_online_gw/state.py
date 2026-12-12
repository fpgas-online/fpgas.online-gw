"""What outlives the service's process: which ports it still has to switch on, and a write that it had begun."""

import contextlib
import fcntl
import json
import logging
import os
import threading
import time
from pathlib import Path

from fpgas_online_gw.errors import ConfigError, GatewayError

log = logging.getLogger(__name__)

NAME = "switch-on.json"
LOG_AGAIN = 600  # the least seconds between two log lines for a file that cannot be written

# The most seconds an snmpset of an earlier run can still be running: net-snmp waits 10 seconds for an answer, twice.
EARLIER_WRITE = 30


def _is_port(pair):
    return isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)


class ToSwitchOn:
    """The ports, as (switch, port), that must end switched on and that the switch has not confirmed so. Each change is
    in the file before the call ends: a service that is killed leaves the list to the next one. What counts is the list
    in memory. When the file cannot be written it is `outdated`, until a later write succeeds (store_again)."""

    def __init__(self, directory):
        self._path = directory / NAME
        self._lock = threading.Lock()
        try:
            data = json.loads(self._path.read_bytes())
        except FileNotFoundError:
            data = {"switch_on": []}
        except OSError as exc:
            raise ConfigError(f"{self._path}: cannot be read: {exc.strerror}") from None
        except ValueError:
            data = None
        if not (isinstance(data, dict) and data.keys() == {"switch_on"} and isinstance(data["switch_on"], list)
                and all(map(_is_port, data["switch_on"]))):
            raise ConfigError(f"{self._path}: not a file of this service. It lists the ports that may have been left "
                              "off: see that every board has its power, then delete it")
        self._ports = {tuple(pair) for pair in data["switch_on"]}
        self.outdated = False  # whether the file may differ from self._ports
        self._logged = None  # time.monotonic() of the last log line that said so

    def __iter__(self):
        return iter(sorted(self._ports))

    def __contains__(self, port):
        return port in self._ports

    def _write(self, ports):
        """OSError when the file does not hold `ports`."""
        new = self._path.with_suffix(".new")
        with open(new, "w", encoding="utf-8") as f:
            json.dump({"switch_on": sorted(ports)}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, self._path)  # from here the file holds `ports`
        self.outdated = False
        try:
            directory = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            # the file is the new one after a kill; whether it is after a power cut is not known, so it is written again
            return self._failed(exc)
        if self._logged is not None:
            self._logged = None
            log.warning("%s is up to date again", self._path)

    def _failed(self, exc):
        self.outdated = True
        if self._logged is None or time.monotonic() - self._logged >= LOG_AGAIN:
            self._logged = time.monotonic()
            log.error("%s cannot be written (%s). It is out of date: a restart now may switch on a port that was "
                      "switched off, or leave one off. Trying again", self._path, exc.strerror)

    def _store(self):
        try:
            self._write(self._ports)
        except OSError as exc:
            self._failed(exc)

    def add(self, port, needed):
        """Note a port. When the file cannot be written: GatewayError if the note is `needed` first, and then nothing
        has changed; else the port is noted in memory, and the file may be out of date."""
        with self._lock:
            if port in self._ports and not self.outdated:
                return
            if needed:
                try:
                    self._write(self._ports | {port})
                except OSError as exc:
                    raise GatewayError(f"{self._path} cannot be written ({exc.strerror}), so nothing was sent to the "
                                       "switch") from None
            self._ports = self._ports | {port}
            if not needed:
                self._store()

    def remove(self, port):
        """The switch has confirmed what was asked last."""
        with self._lock:
            if port in self._ports or self.outdated:
                self._ports = self._ports - {port}
                self._store()

    def store_again(self):
        """Write the file once more if it is out of date."""
        with self._lock:
            if self.outdated:
                self._store()


@contextlib.contextmanager
def only_one(directory):
    """ConfigError when another process holds the directory: two services would undo each other's switching."""
    try:
        lock = open(directory / "lock", "w")
    except OSError as exc:
        raise ConfigError(f"{directory / 'lock'}: cannot be opened: {exc.strerror}") from None
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigError(f"another fpgas-gw is running with 'state_dir' {directory}") from None
        yield


def _running_snmpsets():
    found = set()
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # it ended meanwhile
            name, _, rest = (process / "stat").read_text().partition("(")[2].rpartition(")")
            if name == "snmpset" and rest.split()[0] not in "ZX":  # not one that has ended
                found.add(process.name)
    return found


def wait_for_earlier_writes(most=EARLIER_WRITE):
    """Wait for every snmpset that runs now to end. When a service was killed, its snmpset may live on and still send
    "off", which would undo an "on" of this run. ConfigError when one does not end within `most` seconds."""
    earlier, deadline = _running_snmpsets(), time.monotonic() + most
    while earlier := earlier & _running_snmpsets():
        if time.monotonic() > deadline:
            raise ConfigError(f"an snmpset of an earlier run did not end within {most} seconds (process "
                              f"{', '.join(sorted(earlier))}): it may still switch a port off")
        time.sleep(0.1)
