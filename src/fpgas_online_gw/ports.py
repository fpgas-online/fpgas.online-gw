"""The switches' access ports: which there are, the address of the board on one, and what the switches say of them.

All that speaks to a switch or knows its ports is the poe package's (snmp_switch), used outside Django: it reads the
switches file that FPGAS_SWITCHES_CONFIG names, and an SNMP community per switch from FPGAS_SWITCH_COMMUNITY_<index>.
"""

import os
import threading
import uuid
from dataclasses import dataclass

import yaml
from django.core.cache.backends.locmem import LocMemCache
from netgear_switch import get_model
from netgear_switch.errors import UnknownModelError
from snmp_switch.dashboard import cached_read_all
from snmp_switch.poller import board_ports
from snmp_switch.switches import CONFIG_ENV, PoeConfigError, configured_specs, requested_port, switch_community

from fpgas_online_gw.errors import ConfigError

# Seconds for which a reading of a switch is given again before the switch is asked anew.
KEEP_READING = 15

# IF-MIB ifOperStatus. Every other code (testing, dormant, not present, ...) is a fault, as on the site's dashboard.
_LINKS = {1: "up", 2: "down"}


@dataclass(frozen=True)
class BoardPort:
    switch: int
    port: int
    address: str  # of the board on it

    def __str__(self):
        return f"switch {self.switch} port {self.port}"


def _whole(value, most):
    return type(value) is int and 1 <= value <= most


def _check_spec(spec):
    # the switch's index and the port are each one number of a board's address
    if not _whole(spec.index, 254) or not _whole(spec.access_ports, 254):
        raise ConfigError("every index and every access_ports must be a whole number from 1 to 254")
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
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: not valid YAML: {' '.join(str(exc).split())}") from None
    except (KeyError, TypeError) as exc:
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: not a switches file: {type(exc).__name__}: {exc}") from None
    except ConfigError as exc:
        raise ConfigError(f"{os.environ[CONFIG_ENV]}: {exc}") from None
    return sorted(specs, key=lambda spec: spec.index)


def check():
    """ConfigError when the switches file is not right or a switch has no SNMP community."""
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
    return BoardPort(ref.switch, ref.port, f"{board_network}.{ref.switch}.{ref.port}")


def _reading(view, number, port):
    """What `view` (the poe package's SwitchView) says of port `number`; `port` is its PortView, or None."""
    reading = {"switch": view.index, "port": number, "power": None, "power_state": None, "power_watts": None,
               "link": None, "read_at": view.read_at, "error": None}
    if not view.reachable:  # view.ports may hold the values of an earlier reading: they are not given as today's
        return reading | {"error": f"switch {view.index}: {view.error}"}
    reading["read_at"] = view.good_at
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
                      "power_watts": port.poe_watts}


class Readings:
    """The switches' readings, shared by all callers. One per process."""

    def __init__(self):
        # the poe package wants a Django cache; this one lives in the process and needs no Django settings
        self._cache = LocMemCache(uuid.uuid4().hex, {})
        # a caller that comes while the switches are being read waits for that reading: without this the poe package
        # gives it the one before, however old, or none
        self._lock = threading.Lock()

    def all(self):
        """A reading of every access port of every switch. A switch that fails is an error on its own ports."""
        specs = _specs()
        with self._lock:
            views = {view.index: view for view in cached_read_all(self._cache, ttl=KEEP_READING)}
        readings = []
        for spec in specs:
            seen = {port.port: port for port in views[spec.index].ports}
            readings += [_reading(views[spec.index], number, seen.get(number)) for number in board_ports(spec)]
        return readings
