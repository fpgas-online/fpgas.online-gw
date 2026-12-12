"""The switches' access ports: which there are, the address of the board on one, and what the switches say of them.

All that speaks to a switch or knows its ports is the poe package's (snmp_switch), used outside Django: it reads the
switches file that FPGAS_SWITCHES_CONFIG names, and an SNMP community per switch from FPGAS_SWITCH_COMMUNITY_<index>.
"""

import concurrent.futures
import dataclasses
import logging
import os
import time
import traceback
from dataclasses import dataclass
from datetime import datetime

import yaml
from netgear_switch import get_model
from netgear_switch.errors import UnknownModelError
from snmp_switch.dashboard import PortView, SwitchView, read_switch
from snmp_switch.poller import board_ports
from snmp_switch.switches import CONFIG_ENV, PoeConfigError, configured_specs, requested_port, switch_community
from switch_setup.plan import vlan_id

from fpgas_online_gw.errors import BusyError, ConfigError
from fpgas_online_gw.shared import Shared

log = logging.getLogger(__name__)

# Seconds, from its end, for which a reading of a switch is given again before the switch is asked anew.
KEEP_READING = 15
# The most seconds a caller waits for readings that are under way.
WAIT = 20

MOST_SWITCHES = 19

# IF-MIB ifOperStatus. Every other code (testing, dormant, not present, ...) is a fault, as on the site's dashboard.
_LINKS = {1: "up", 2: "down"}

# what _reading takes from the poe package
_USED = {
    SwitchView: {"index", "reachable", "error", "read_at", "ports"},
    PortView: {"port", "link_up", "oper_status", "poe_admin_enabled", "poe_state", "poe_watts"},
}


@dataclass(frozen=True)
class BoardPort:
    switch: int
    port: int
    address: str  # of the board on it
    interface: str  # the gateway's, for this port alone


def _whole(value, most):
    return type(value) is int and 1 <= value <= most


def _check_spec(spec):
    # beyond these a port's VLAN (2000 + 100 x switch + port) would be another switch's, or none
    if not _whole(spec.index, MOST_SWITCHES) or not _whole(spec.access_ports, 99):
        raise ConfigError(f"every index must be a whole number from 1 to {MOST_SWITCHES}, and every access_ports one "
                          "from 1 to 99")
    # is_access_port compares these with the port: one of another type would never be equal, so never be refused
    if not all(_whole(port, 999) for port in
               (spec.gateway_trunk_port, spec.house_uplink_port, *spec.downstream_trunk_ports)):
        raise ConfigError(f"switch {spec.index}: every trunk and uplink port must be a whole number")
    if not isinstance(spec.mgmt_host, str) or not spec.mgmt_host:
        raise ConfigError(f"switch {spec.index}: mgmt_host must be a name or an address")
    try:
        get_model(spec.model)
    except (UnknownModelError, TypeError):
        raise ConfigError(f"switch {spec.index}: unknown model {spec.model!r}") from None


def _specs():
    """The switches of the switches file, or ConfigError. Read each time, as the poe package does."""
    if not os.environ.get(CONFIG_ENV):
        raise ConfigError(f"{CONFIG_ENV} is not set: it must name the switches file")
    try:
        specs = configured_specs()
        if not specs:
            raise ConfigError("no switch in it")
        for spec in specs:
            _check_spec(spec)
        if len({spec.index for spec in specs}) != len(specs):
            raise ConfigError("two switches have the same index")
    except OSError as exc:
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: cannot be read: {exc.strerror}") from None
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: not text, or a date that is none
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: not valid YAML: {' '.join(str(exc).split())}") from None
    except (KeyError, TypeError) as exc:
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: not a switches file: {type(exc).__name__}: {exc}") from None
    except ConfigError as exc:
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: {exc}") from None
    return sorted(specs, key=lambda spec: spec.index)


def check():
    """ConfigError when the poe package is not one this service can use, the switches file is not right, or a switch
    has no SNMP community."""
    for view, used in _USED.items():
        if missing := sorted(used - {field.name for field in dataclasses.fields(view)}):
            raise ConfigError(f"the installed fpgas-online-poe does not fit this service: its {view.__name__} has no "
                              f"{', '.join(missing)}. Install the commit that this service's pyproject.toml names")
    for spec in _specs():
        try:
            switch_community(spec)
        except PoeConfigError as exc:
            raise ConfigError(str(exc)) from None


def board_port(switch, port, board_network):
    """The BoardPort that two texts of a request name. The poe package's own check: PoeRequestError for anything but two
    whole numbers, the first a configured switch's; PoeNotABoardPort for a port that is not an access port."""
    _specs()  # a file that is not right is the gateway's fault, not the caller's
    ref = requested_port({"switch": switch, "port": port})
    # fpgas.online-infra's vlan_ports role makes one interface for each port, named for its VLAN
    return BoardPort(ref.switch, ref.port, f"{board_network}.{ref.switch}.{ref.port}",
                     f"v{vlan_id(ref.switch, ref.port)}")


def _now():
    return datetime.now().astimezone().isoformat()


def _no_reading(switch, port, read_at, error):
    return {"switch": switch, "port": port, "power": None, "power_state": None, "power_watts": None, "link": None,
            "read_at": read_at, "error": f"switch {switch}: {error}"}


def _reading(view, number, port):
    """What `view` (a SwitchView) says of port `number`; `port` is its PortView, or None. The time is the start of the
    switch's reading: a value may be newer than its time, never older."""
    reading = _no_reading(view.index, number, view.read_at, view.error)
    if not view.reachable:
        return reading
    if port is None:
        return reading | {"error": f"switch {view.index} does not list this port"}
    if port.oper_status is None:
        reading["link"] = "up" if port.link_up else "down"
    else:
        reading["link"] = _LINKS.get(port.oper_status, "fault")
    if port.poe_admin_enabled is None:
        why = f" ({view.error})" if view.error else ""
        return reading | {"error": f"switch {view.index} gave no power state for this port{why}"}
    return reading | {"power": "on" if port.poe_admin_enabled else "off", "power_state": port.poe_state,
                      "power_watts": port.poe_watts, "error": None}


class Readings:
    """The switches' readings, shared by all callers. One per process.

    Each switch is read on its own. A caller that comes during a reading gets that reading, and waits for it at most
    WAIT. Once a caller has waited that long in vain, nobody waits for the same reading again: until it ends, its
    switch is an error at once, so a switch that hangs does not hold every caller, each with a thread, for WAIT."""

    def __init__(self):
        self._shared = Shared(MOST_SWITCHES)
        self._kept = {}  # {switch: (when it ended, SwitchView)}
        self._overdue = {}  # {switch: the Future of the last reading that a caller waited WAIT for in vain}

    def _read(self, index):
        # runs for one caller at a time for each switch
        if index in self._kept and time.monotonic() - self._kept[index][0] < KEEP_READING:
            return self._kept[index][1]
        view = read_switch(index)
        self._kept[index] = (time.monotonic(), view)
        return view

    def all(self):
        """A reading of every access port of every switch. A switch that fails, or whose reading takes longer than WAIT,
        is an error on its own ports; BusyError when no switch's reading ended in time."""
        asked_at = _now()
        specs = _specs()
        futures = {spec.index: self._shared.start(spec.index, lambda index=spec.index: self._read(index))
                   for spec in specs}
        concurrent.futures.wait([future for index, future in futures.items() if self._overdue.get(index) is not future],
                                timeout=WAIT)
        ended = {future for future in futures.values() if future.done()}
        self._overdue.update((index, future) for index, future in futures.items() if future not in ended)
        if not ended:
            raise BusyError(f"the switches are being read, and that did not end within {WAIT} seconds")
        readings = []
        for spec in specs:
            future, error, view = futures[spec.index], None, None
            if future not in ended:
                error = f"its reading did not end within {WAIT} seconds"
            elif fault := future.exception():
                # without the exception's text: nobody has checked that it holds no community
                log.error("switch %s: the reading failed: %s\n%s", spec.index, type(fault).__name__,
                          "".join(traceback.format_tb(fault.__traceback__)))
                error = f"the reading failed ({type(fault).__name__})"
            else:
                view = future.result()
            if error:
                readings += [_no_reading(spec.index, number, asked_at, error) for number in board_ports(spec)]
                continue
            seen = {port.port: port for port in view.ports}
            readings += [_reading(view, number, seen.get(number)) for number in board_ports(spec)]
        return readings
