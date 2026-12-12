"""Which ports there are, and their readings. The switches are fakes given to the poe package's own reader: everything
above the SNMP client is the real code."""

import dataclasses
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from netgear_switch.models import PoEDetect, PoEStatus, PortStatus
from snmp_switch import dashboard
from snmp_switch.switches import PoeNotABoardPort, PoeRequestError

from fpgas_online_gw import ports
from fpgas_online_gw.errors import BusyError, ConfigError, GatewayError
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


def test_no_value_is_older_than_its_time(switches, monkeypatch):
    read = Switch.get_ports  # the first of the reads
    began = []

    def get_ports(self):
        if self is switches[1]:
            began.append(datetime.now().astimezone())
        time.sleep(0.05)
        return read(self)

    monkeypatch.setattr(Switch, "get_ports", get_ports)
    assert datetime.fromisoformat(by_port(ports.Readings().all())[1, 1]["read_at"]) <= began[0]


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
    assert by_port(readings.all())[1, 1]["power"] == "on"
    switches[1].ports = RuntimeError("timeout")
    r = by_port(readings.all())[1, 1]
    assert r["error"] == "switch 1: not answering"
    assert (r["power"], r["link"]) == (None, None)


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


def test_callers_during_a_long_reading_take_that_reading(switches, monkeypatch):
    read = Switch.get_ports
    monkeypatch.setattr(ports, "KEEP_READING", 0.1)  # shorter than the reading
    monkeypatch.setattr(Switch, "get_ports", lambda self: time.sleep(0.4) or read(self))
    readings = ports.Readings()
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda _: readings.all(), range(6)))
    assert switches[1].reads == 1
    assert all(answer == answers[0] for answer in answers)
    assert answers[0][0]["error"] is None


def test_a_reading_is_kept_from_its_end(switches, monkeypatch):
    read = Switch.get_ports
    monkeypatch.setattr(ports, "KEEP_READING", 5)
    clock = [100.0]
    monkeypatch.setattr(ports.time, "monotonic", lambda: clock[0])

    def get_ports(self):
        clock[0] += 60
        return read(self)

    monkeypatch.setattr(Switch, "get_ports", get_ports)
    readings = ports.Readings()
    readings._read(1)
    readings._read(1)
    assert switches[1].reads == 1
    clock[0] += 5
    readings._read(1)
    assert switches[1].reads == 2


@pytest.fixture
def hang(monkeypatch):
    """Makes the switches of these indexes hang until the test ends."""
    end = threading.Event()
    read = ports.read_switch
    which = set()
    monkeypatch.setattr(ports, "WAIT", 0.3)
    monkeypatch.setattr(ports, "read_switch", lambda index: (index in which and end.wait(10)) or read(index))
    yield which.update
    end.set()


def test_a_switch_whose_reading_hangs_does_not_hide_the_other(switches, hang):
    hang({1})
    readings = ports.Readings()
    for _ in range(2):  # the second caller waits for the same reading, and no longer
        by = by_port(readings.all())
        assert by[1, 1]["error"] == "switch 1: its reading did not end within 0.3 seconds"
        assert (by[1, 1]["power"], by[1, 1]["link"]) == (None, None)
        assert datetime.fromisoformat(by[1, 1]["read_at"]).tzinfo is not None
        assert by[2, 1]["power"] == "on"


def test_after_one_wait_in_vain_nobody_waits_for_the_same_reading(switches, monkeypatch):
    read, end = ports.read_switch, threading.Event()
    reads = []

    def read_switch(index):
        reads.append(index)
        if reads.count(1) == 1 and index == 1:
            end.wait(10)
        return read(index)

    monkeypatch.setattr(ports, "read_switch", read_switch)
    monkeypatch.setattr(ports, "WAIT", 0.5)
    readings = ports.Readings()
    readings.all()  # waits in vain
    began = time.monotonic()
    for _ in range(5):
        by = by_port(readings.all())
        assert by[1, 1]["error"] == "switch 1: its reading did not end within 0.5 seconds"
        assert by[2, 1]["power"] == "on"
    assert time.monotonic() - began < 1.5  # five waits would be 2.5
    monkeypatch.setattr(ports, "WAIT", 5)
    running = readings._overdue[1]
    end.set()
    running.result(5)
    assert by_port(readings.all())[1, 1]["power"] == "on"  # the reading that ended brings the switch back
    assert reads.count(1) == 1
    monkeypatch.setattr(ports, "KEEP_READING", 0)
    monkeypatch.setattr(Switch, "get_hostname", lambda self: time.sleep(0.5 if self is switches[1] else 0))
    assert by_port(readings.all())[1, 1]["power"] == "on"  # and a later reading is waited for again
    assert reads.count(1) == 2


def test_no_reading_in_time_at_all(switches, hang):
    hang({1, 2})
    began = time.monotonic()
    with pytest.raises(BusyError, match="did not end within 0.3 seconds"):
        ports.Readings().all()
    assert time.monotonic() - began < 2


def test_when_every_switch_hangs_the_next_caller_is_told_at_once(switches, hang, monkeypatch):
    hang({1, 2})
    readings = ports.Readings()
    with pytest.raises(BusyError):
        readings.all()
    monkeypatch.setattr(ports, "WAIT", 5)
    began = time.monotonic()
    with pytest.raises(BusyError):
        readings.all()
    assert time.monotonic() - began < 2


def test_a_switch_removed_during_the_reading_is_an_error_on_its_ports(switches, gateway, monkeypatch):
    read = ports.read_switch

    one_at_a_time = threading.Lock()

    def read_after_the_change(index):
        with one_at_a_time:  # no reader sees a half-written file
            gateway.write_switches(SWITCHES[:1])
            return read(index)

    monkeypatch.setattr(ports, "read_switch", read_after_the_change)
    readings = by_port(ports.Readings().all())
    assert readings[2, 1]["error"] == "switch 2: the reading failed (PoeRequestError)"
    assert readings[1, 1]["power"] == "on"


def test_an_unforeseen_fault_is_logged_without_its_text(switches, monkeypatch, caplog):
    def broken(index):
        raise RuntimeError(os.environ["FPGAS_SWITCH_COMMUNITY_1"])
    monkeypatch.setattr(ports, "read_switch", broken)
    assert by_port(ports.Readings().all())[1, 1]["error"] == "switch 1: the reading failed (RuntimeError)"
    assert "RuntimeError" in caplog.text
    assert "in broken" in caplog.text  # where it happened
    assert "community-one" not in caplog.text


def test_the_port_a_caller_names(gateway):
    assert ports.board_port("1", "4", "10.21") == ports.BoardPort(1, 4, "10.21.1.4", "v2104")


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


@pytest.mark.parametrize("view, field", [("PortView", "poe_admin_enabled"), ("SwitchView", "reachable")])
def test_a_poe_package_without_a_field_this_service_uses(gateway, monkeypatch, view, field):
    # an older package is the same class without the field
    whole = getattr(dashboard, view)
    older = dataclasses.make_dataclass(view, [f.name for f in dataclasses.fields(whole) if f.name != field])
    monkeypatch.setattr(ports, "_USED", {older if k is whole else k: v for k, v in ports._USED.items()})
    with pytest.raises(ConfigError, match=f"its {view} has no {field}.*pyproject.toml") as caught:
        ports.check()
    assert "\n" not in str(caught.value)


class Noting:
    """Stands for a view, and notes which of its fields are read."""

    def __init__(self, view, noted):
        self._view, self._noted = view, noted

    def __getattr__(self, name):
        self._noted.add(name)
        return getattr(self._view, name)


def test_the_fields_checked_are_the_fields_used():
    switch_fields, port_fields = {"ports"}, {"port"}  # these two are read in Readings.all
    for view in [dashboard.SwitchView(1, "s", "m", reachable, "", "now") for reachable in (True, False)]:
        for port in (dashboard.PortView(1, poe_admin_enabled=True), dashboard.PortView(1, oper_status=1)):
            ports._reading(Noting(view, switch_fields), 1, Noting(port, port_fields))
    assert ports._USED == {dashboard.SwitchView: switch_fields, dashboard.PortView: port_fields}


def test_no_switches_file_named(gateway, monkeypatch):
    monkeypatch.delenv("FPGAS_SWITCHES_CONFIG")
    with pytest.raises(ConfigError, match="FPGAS_SWITCHES_CONFIG"):
        ports.check()


@pytest.mark.parametrize("text", ["switches: [", "", "switches: []", "switches: [{index: 1}]", "other: 1",
                                  "switches: 2026-13-45"])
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
    {"index": 0}, {"index": 20}, {"index": "1"}, {"index": 2}, {"access_ports": 0}, {"access_ports": 100},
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


def test_never_switch_takes_access_ports_only(gateway):
    ports.check({(1, 4), (2, 2)})
    for wrong in [(1, 5), (1, 6), (1, 7), (1, 51), (3, 1)]:
        with pytest.raises(ConfigError, match=f"'never_switch': switch {wrong[0]} port {wrong[1]} is not"):
            ports.check({(1, 4), wrong})


def test_the_switch_of_a_port_is_known_before_the_first_write(gateway, monkeypatch):
    switch = Switch()
    switch.set_poe = lambda port, on: switch.poe.__setitem__(port - 1, power(port, on, PoEDetect.SEARCHING))
    monkeypatch.setattr("snmp_switch.switches.library_switch", lambda spec: switch)
    opened = ports.open_power(ports.board_port("1", "4", "10.21"))
    gateway.switches_yml.unlink()  # between "off" and "on"
    assert (opened.set(False), opened.set(True)) == ("off", "on")


def test_a_switch_added_without_its_community_is_the_gateways_fault(gateway, monkeypatch):
    monkeypatch.delenv("FPGAS_SWITCH_COMMUNITY_1")
    with pytest.raises(GatewayError, match="FPGAS_SWITCH_COMMUNITY_1"):
        ports.open_power(ports.board_port("1", "4", "10.21"))


def test_a_kept_reading_is_not_given_after_a_write(switches):
    readings = ports.Readings()
    assert by_port(readings.all())[1, 4]["power"] == "on"
    switches[1].poe[3] = power(4, False, PoEDetect.DISABLED)
    written_at = datetime.now().astimezone()
    readings.written(1)
    reading = by_port(readings.all())[1, 4]
    assert reading["power"] == "off"
    assert datetime.fromisoformat(reading["read_at"]) >= written_at
    readings.all()
    assert (switches[1].reads, switches[2].reads) == (2, 1)  # and the new one is kept; the other switch's still is


def test_a_reading_under_way_during_a_write_is_not_given_to_a_caller_after_it(switches, monkeypatch):
    read, reading, written = ports.read_switch, threading.Event(), threading.Event()
    running = []

    def read_switch(index):
        running.append(index)
        assert running.count(1) == 1 or index != 1 or written.is_set()
        view = read(index)
        if index == 1 and not written.is_set():
            reading.set()
            written.wait(10)
            time.sleep(0.3)  # still under way when the caller after the write comes
        return view

    monkeypatch.setattr(ports, "read_switch", read_switch)
    readings = ports.Readings()
    with ThreadPoolExecutor(1) as pool:
        before = pool.submit(readings.all)
        assert reading.wait(10)
        switches[1].poe[3] = power(4, False, PoEDetect.DISABLED)
        at = datetime.now().astimezone()
        readings.written(1)
        written.set()
        after = by_port(readings.all())[1, 4]
        assert after["power"] == "off"
        assert datetime.fromisoformat(after["read_at"]) >= at
        # the caller from before the write waits for one reading only, and its time says that it is from before
        old = by_port(before.result(10))[1, 4]
        assert old["power"] == "on"
        assert datetime.fromisoformat(old["read_at"]) < at
    assert running.count(1) == 2


def test_the_second_reading_does_not_make_the_wait_longer(switches, monkeypatch):
    read = ports.read_switch
    monkeypatch.setattr(ports, "read_switch", lambda index: time.sleep(0.6 if index == 1 else 0) or read(index))
    monkeypatch.setattr(ports, "WAIT", 0.9)
    readings = ports.Readings()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(readings.all)
        time.sleep(0.1)
        readings.written(1)
        began = time.monotonic()
        by = by_port(readings.all())  # 0.5 s for the old reading, then 0.6 s for the new one
        assert time.monotonic() - began < 1.1
    assert "did not end" in by[1, 4]["error"]
    assert by[2, 1]["power"] == "on"
