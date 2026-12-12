"""Which ports there are, and their readings. The switches are fakes given to the poe package's own reader: everything
above the SNMP client is the real code."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from netgear_switch.models import PoEDetect, PoEStatus, PortStatus
from snmp_switch import dashboard
from snmp_switch.switches import PoeNotABoardPort, PoeRequestError

from fpgas_online_gw import ports
from fpgas_online_gw.errors import ConfigError
from tests.conftest import SWITCHES


def link(port, code, up=None):
    return PortStatus(port=port, name=None, admin_enabled=True, link_up=code == 1 if up is None else up,
                      speed_mbps=None, oper_status=code)


def power(port, on, detect):
    return PoEStatus(port=port, admin_enabled=on, detect=detect,
                     power_mw=3400 if detect == PoEDetect.DELIVERING else 0)


class Switch:
    """What netgear_switch's SyncSwitch answers; a failure is an exception, as from the library."""

    def __init__(self):
        self.reads = 0
        self.ports = [link(p, 1 if p == 1 else 2) for p in range(1, 7)]
        self.poe = [power(p, p != 2, PoEDetect.DELIVERING if p == 1 else PoEDetect.DISABLED) for p in range(1, 7)]

    def _give(self, value):
        if isinstance(value, Exception):
            raise value
        return value

    def get_ports(self):
        self.reads += 1
        return self._give(self.ports)

    def get_poe(self):
        return self._give(self.poe)

    def get_hostname(self):
        return "a-switch"

    def get_lldp(self):
        raise RuntimeError("this switch has no LLDP")

    def get_stats(self):
        return []

    get_macs = get_pvids = get_vlans = get_stats


@pytest.fixture
def switches(gateway, monkeypatch):
    fakes = {1: Switch(), 2: Switch()}
    monkeypatch.setattr(dashboard, "library_switch", lambda spec, snmp_client=None: fakes[spec.index])
    return fakes


def by_port(readings):
    return {(r["switch"], r["port"]): r for r in readings}


def test_every_access_port_and_no_trunk(switches):
    assert list(by_port(ports.Readings().all())) == [(1, 1), (1, 2), (1, 3), (1, 4), (2, 1), (2, 2)]


def test_a_reading(switches):
    readings = by_port(ports.Readings().all())
    read_at = readings[1, 1]["read_at"]
    assert datetime.fromisoformat(read_at).tzinfo is not None
    assert readings[1, 1] == {"switch": 1, "port": 1, "power": "on", "power_state": "delivering", "power_watts": 3.4,
                              "link": "up", "read_at": read_at, "error": None}
    assert readings[1, 2] == {"switch": 1, "port": 2, "power": "off", "power_state": "disabled", "power_watts": 0.0,
                              "link": "down", "read_at": read_at, "error": None}


def test_the_time_is_when_the_values_were_read_not_when_the_reading_began(switches, monkeypatch):
    read = Switch.get_poe
    got = {}

    def get_poe(self):
        got[self] = datetime.now().astimezone()
        return read(self)

    monkeypatch.setattr(Switch, "get_poe", get_poe)
    assert datetime.fromisoformat(by_port(ports.Readings().all())[1, 1]["read_at"]) >= got[switches[1]]


def test_a_link_that_is_neither_up_nor_down_is_a_fault(switches):
    switches[1].ports[2] = link(3, 7)
    assert by_port(ports.Readings().all())[1, 3]["link"] == "fault"


def test_a_switch_that_does_not_say_the_code_still_says_up_or_down(switches):
    switches[1].ports = [link(p, None, up=p == 1) for p in range(1, 7)]
    readings = by_port(ports.Readings().all())
    assert (readings[1, 1]["link"], readings[1, 2]["link"]) == ("up", "down")


def test_a_switch_that_does_not_answer_is_an_error_for_its_ports_only(switches):
    switches[1].ports = RuntimeError("timeout")
    readings = by_port(ports.Readings().all())
    assert len(readings) == 6
    for port in (1, 2, 3, 4):
        r = readings[1, port]
        assert r["error"] == "switch 1: not answering"
        assert (r["power"], r["power_state"], r["power_watts"], r["link"]) == (None, None, None, None)
    assert readings[2, 1]["power"] == "on"
    assert readings[2, 1]["error"] is None


def test_a_switch_that_stops_answering_does_not_keep_its_old_values(switches, monkeypatch):
    monkeypatch.setattr(ports, "KEEP_READING", 0)
    readings = ports.Readings()
    before = by_port(readings.all())[1, 1]
    assert before["power"] == "on"
    switches[1].ports = RuntimeError("timeout")
    r = by_port(readings.all())[1, 1]
    assert r["error"].startswith("switch 1: not answering since ")
    assert (r["power"], r["link"]) == (None, None)
    assert r["read_at"] > before["read_at"]


def test_power_that_was_not_read_is_an_error_and_the_link_stays(switches):
    switches[1].poe = RuntimeError("odd answer")
    r = by_port(ports.Readings().all())[1, 1]
    assert r["power"] is None
    assert "no power state" in r["error"]
    assert "PoE not read" in r["error"]
    assert r["link"] == "up"


def test_a_port_the_switch_does_not_list_is_an_error(switches):
    del switches[1].ports[3]
    r = by_port(ports.Readings().all())[1, 4]
    assert r["link"] is None
    assert r["error"] == "switch 1 does not list this port"


def test_callers_share_a_reading(switches):
    readings = ports.Readings()
    assert readings.all() == readings.all()
    assert switches[1].reads == 1
    ports.Readings().all()  # another service's store is its own
    assert switches[1].reads == 2


def test_a_caller_during_the_first_reading_waits_for_it(switches, monkeypatch):
    read = Switch.get_ports
    monkeypatch.setattr(Switch, "get_ports", lambda self: time.sleep(0.2) or read(self))
    readings = ports.Readings()
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(lambda _: readings.all(), range(2))
    assert first == second
    assert all(r["error"] is None for r in second)


def test_the_port_a_caller_names(gateway):
    assert ports.board_port("1", "4", "10.21") == ports.BoardPort(1, 4, "10.21.1.4")


@pytest.mark.parametrize("port", ["5", "6", "7", "51"])
def test_a_trunk_an_uplink_or_a_port_outside_is_not_a_board_port(gateway, port):
    with pytest.raises(PoeNotABoardPort):
        ports.board_port("1", port, "10.21")


@pytest.mark.parametrize("switch, port", [
    ("3", "1"), ("0", "1"), ("1", "0"), ("1", "-1"), ("1", "+1"), ("1", "01"), ("1", "1.0"), ("1", " 1"), ("1", "1\n"),
    ("1", "١"), ("1", "1000"), ("1", ""), ("", "1"), ("10.0.0.1", "1"), ("1", "../2"), ("localhost", "1"),
])
def test_anything_but_two_whole_numbers_of_a_known_switch_is_refused(gateway, switch, port):
    with pytest.raises(PoeRequestError):
        ports.board_port(switch, port, "10.21")


def test_the_settings_are_good(gateway):
    ports.check()


def test_no_switches_file_named(gateway, monkeypatch):
    monkeypatch.delenv("FPGAS_SWITCHES_CONFIG")
    with pytest.raises(ConfigError, match="FPGAS_SWITCHES_CONFIG"):
        ports.check()


@pytest.mark.parametrize("text", ["switches: [", "", "switches: []", "switches: [{index: 1}]", "other: 1"])
def test_a_broken_switches_file(gateway, text):
    gateway.switches_yml.write_text(text)
    with pytest.raises(ConfigError, match="switches.yml") as caught:
        ports.check()
    assert "\n" not in str(caught.value)


def test_a_missing_switches_file(gateway):
    gateway.switches_yml.unlink()
    with pytest.raises(ConfigError, match="switches.yml"):
        ports.check()


@pytest.mark.parametrize("change", [
    {"index": 0}, {"index": 255}, {"index": "1"}, {"index": 2}, {"access_ports": 0}, {"access_ports": 255},
    {"access_ports": "6"}, {"gateway_trunk_port": "5"}, {"house_uplink_port": None}, {"downstream_trunk_ports": ["6"]},
    {"downstream_trunk_ports": None}, {"model": "no-such-model"}, {"mgmt_host": None},
])
def test_a_wrong_switch_in_the_file(gateway, change):
    gateway.write_switches([SWITCHES[0] | change, SWITCHES[1]])
    with pytest.raises(ConfigError, match="switches.yml"):
        ports.check()


def test_a_switch_without_its_community(gateway, monkeypatch):
    monkeypatch.delenv("FPGAS_SWITCH_COMMUNITY_2")
    with pytest.raises(ConfigError, match="FPGAS_SWITCH_COMMUNITY_2"):
        ports.check()


def test_a_file_that_breaks_while_the_service_runs_is_a_fault_not_a_refusal(gateway):
    gateway.switches_yml.write_text("switches: [")
    with pytest.raises(ConfigError):
        ports.board_port("1", "1", "10.21")
    with pytest.raises(ConfigError):
        ports.Readings().all()
