"""Switching a port's power. The switch is a fake in the place of the poe package's LibraryPort; test_restart.py uses
the real one."""

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from fpgas_online_gw import ports, power, state
from fpgas_online_gw.config import load_config
from fpgas_online_gw.errors import (
    BusyError,
    ConfigError,
    GatewayError,
    HeldError,
    NotConfirmedError,
    RefusedError,
)

LOST = RuntimeError("no answer, community-one")


class Switches:
    """Every port's power, and what was written. `answers` are given to the next writes instead of the truth: an
    exception, "on", "off" or None."""

    def __init__(self, files):
        self.files = files
        self.on = {}
        self.writes = []
        self.answers = []
        self.noted = []  # the ports in the state file at each write
        self.before = lambda port, on: None

    def open(self, board):
        key = (board.switch, board.port)

        class Port:
            def set(_, on):
                self.writes.append((*key, "on" if on else "off"))
                self.noted.append(self.files())
                self.before(key, on)
                self.on[key] = on
                answer = self.answers.pop(0) if self.answers else "the truth"
                if isinstance(answer, Exception):
                    raise answer
                return ("on" if on else "off") if answer == "the truth" else answer

        return Port()


@pytest.fixture
def noted(gateway):
    """The ports in the state file now."""
    path = gateway.state / state.NAME
    return lambda: json.loads(path.read_text())["switch_on"] if path.exists() else []


@pytest.fixture
def switches(noted, monkeypatch):
    fake = Switches(noted)
    monkeypatch.setattr(ports, "open_power", fake.open)
    for pause in ("OFF_SECONDS", "ON_PAUSE", "BUSY_PAUSE"):
        monkeypatch.setattr(power, pause, 0.01)
    monkeypatch.setattr(power, "AGAIN_PAUSE", 1000)  # `again` makes it short
    return fake


@pytest.fixture
def again(monkeypatch):
    monkeypatch.setattr(power, "AGAIN_PAUSE", 0.01)


@pytest.fixture
def made(gateway, switches):
    """Makes the service's Power; each one is stopped at the end."""
    all_made = []

    def make(**settings):
        gateway.write(**settings)
        config = load_config(gateway.gw_yaml)
        all_made.append(power.Power(config, ports.Readings()))
        return all_made[-1]

    yield make
    for each in all_made:
        each.finish()


@pytest.fixture
def service(made):
    return made()


def board(switch=1, port=4):
    return ports.BoardPort(switch, port, f"10.21.{switch}.{port}", f"v2{switch}{port:02}")


def do(service, action, switch=1, port=4):
    return service.start(board(switch, port), action).result(10)


@pytest.mark.parametrize("action, written, ends, hold", [
    ("on", ["on"], "on", 60), ("off", ["off"], "off", 10), ("cycle", ["off", "on"], "on", 60),
])
def test_what_is_written_and_answered(service, switches, action, written, ends, hold):
    began = datetime.now().astimezone()
    done = do(service, action)
    assert switches.writes == [(1, 4, w) for w in written]
    assert (done.state, done.next_in) == (ends, hold)
    assert began <= datetime.fromisoformat(done.at) <= datetime.now().astimezone()


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(power.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.parametrize("first, hold", [("off", 10), ("on", 60), ("cycle", 60)])
@pytest.mark.parametrize("second", ["on", "off", "cycle"])
def test_the_hold(service, switches, clock, first, hold, second):
    do(service, first)
    written = list(switches.writes)
    clock[0] += 0.5
    with pytest.raises(HeldError) as caught:
        do(service, second)
    assert caught.value.wait == hold
    clock[0] += hold - 1
    with pytest.raises(HeldError) as caught:
        do(service, second)
    assert caught.value.wait == 1
    assert switches.writes == written
    do(service, second, port=3)  # another port is free
    clock[0] += 0.5
    do(service, second)


def test_the_hold_begins_when_the_switch_confirmed(service, switches, clock):
    switches.before = lambda port, on: clock.__setitem__(0, clock[0] + 100)  # a write takes longer than any hold
    do(service, "off")
    with pytest.raises(HeldError) as caught:
        do(service, "on")
    assert caught.value.wait == 10


def test_of_two_at_once_one_goes_ahead(service, switches, clock):
    reached, end, together = threading.Event(), threading.Event(), threading.Barrier(20)

    def before(port, on):
        reached.set()
        end.wait(10)

    switches.before = before

    def ask(_):
        together.wait(10)
        try:
            return service.start(board(), "cycle")
        except HeldError as exc:
            return exc

    with ThreadPoolExecutor(20) as pool:
        answers = list(pool.map(ask, range(20)))
    assert reached.wait(10)
    clock[0] += 1000  # longer than any hold, and the cycle still runs
    with pytest.raises(HeldError) as caught:
        service.start(board(), "off")
    assert caught.value.wait == 60
    end.set()
    started = [a for a in answers if not isinstance(a, HeldError)]
    assert len(started) == 1
    assert {a.wait for a in answers if isinstance(a, HeldError)} == {60}
    started[0].result(10)
    assert switches.writes == [(1, 4, "off"), (1, 4, "on")]


@pytest.mark.parametrize("action", ["on", "off"])
@pytest.mark.parametrize("answer", [LOST, None, "the other"])
def test_a_write_the_switch_did_not_confirm_is_an_error_and_holds_nothing(service, switches, action, answer, caplog):
    switches.answers = [{"on": "off", "off": "on"}[action] if answer == "the other" else answer]
    with pytest.raises(NotConfirmedError, match=f"switch 1 port 4: the switch did not confirm '{action}'") as caught:
        do(service, action)
    assert "community-one" not in str(caught.value) + caplog.text
    assert switches.writes == [(1, 4, action)]
    assert do(service, action).state == action  # at once


def test_the_log_says_why_without_the_community(service, switches, caplog):
    switches.answers = [LOST]
    with pytest.raises(NotConfirmedError):
        do(service, "off")
    assert "switch 1 port 4: 'off' was not confirmed: RuntimeError: no answer, [community]" in caplog.text


@pytest.mark.parametrize("lost", [LOST, None, "off"])
def test_a_cycle_whose_on_is_lost_twice_still_ends_on(service, switches, noted, lost):
    switches.answers = ["off", lost, lost]
    done = do(service, "cycle")
    assert (done.state, done.next_in) == ("on", 60)
    assert switches.writes == [(1, 4, "off")] + [(1, 4, "on")] * 3
    assert noted() == []


@pytest.mark.parametrize("off", ["off", LOST])
def test_a_cycle_whose_on_is_lost_three_times(service, switches, noted, off):
    switches.answers = [off, LOST, None, "off"]
    with pytest.raises(NotConfirmedError, match="may be off.*keeps trying to switch it on.*tried again at once"):
        do(service, "cycle")
    assert switches.writes == [(1, 4, "off")] + [(1, 4, "on")] * 3
    assert noted() == [[1, 4]]  # a restart would switch it on
    assert do(service, "on").state == "on"  # at once
    assert noted() == []


@pytest.mark.parametrize("off", [LOST, None, "on"])
def test_a_cycle_whose_off_is_not_confirmed_is_not_reported_as_done_and_ends_on(service, switches, noted, off):
    switches.answers = [off, LOST]
    with pytest.raises(NotConfirmedError, match="so it is not known whether it was power cycled. It is on") as caught:
        do(service, "cycle")
    assert "may be off" not in str(caught.value)
    assert switches.writes == [(1, 4, "off"), (1, 4, "on"), (1, 4, "on")]
    assert switches.on[1, 4]
    assert noted() == []
    do(service, "cycle")  # at once


def test_the_next_run_is_told_before_anything_is_sent(service, switches, noted):
    do(service, "cycle")
    do(service, "on", port=3)
    do(service, "off", port=2)
    assert list(zip(switches.writes, switches.noted)) == [
        ((1, 4, "off"), [[1, 4]]), ((1, 4, "on"), [[1, 4]]), ((1, 3, "on"), [[1, 3]]), ((1, 2, "off"), []),
    ]
    assert noted() == []


def test_a_confirmed_off_is_the_last_word(service, switches, noted):
    switches.answers = ["off", LOST, LOST, LOST]
    with pytest.raises(NotConfirmedError):
        do(service, "cycle")
    do(service, "off")
    assert noted() == []


def test_without_the_note_nothing_is_sent(service, switches, monkeypatch):
    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(state.os, "replace", full)
    with pytest.raises(GatewayError, match="nothing was sent"):
        do(service, "cycle")
    assert switches.writes == []
    monkeypatch.undo()
    monkeypatch.setattr(ports, "open_power", switches.open)
    do(service, "cycle")  # at once


def test_one_write_at_a_time_for_each_switch(service, switches):
    writing, together = [0], []
    other = threading.Event()
    lock = threading.Lock()

    def before(port, on):
        if port[0] == 2:
            return other.set()
        assert other.wait(10)  # the two switches do not wait for each other
        with lock:
            writing[0] += 1
            together.append(writing[0])
        time.sleep(0.02)
        with lock:
            writing[0] -= 1

    switches.before = before
    futures = [service.start(board(s, p), "cycle") for s, p in [(1, 1), (1, 2), (1, 3), (2, 1)]]
    for future in futures:
        assert future.result(20).state == "on"
    assert together == [1] * 6
    ones = [w for w in switches.writes if w[0] == 1]
    assert [a[:2] == b[:2] for a, b in zip(ones[::2], ones[1::2])] == [True] * 3  # nothing between a port's off and on


def test_a_port_waits_for_its_switch_only_so_long(service, switches, monkeypatch):
    monkeypatch.setattr(power, "QUEUE", 0.2)
    reached, end = threading.Event(), threading.Event()
    switches.before = lambda port, on: reached.set() or end.wait(10)
    first = service.start(board(1, 1), "cycle")
    assert reached.wait(10)
    with pytest.raises(BusyError, match="nothing was sent"):
        do(service, "cycle")
    end.set()
    first.result(10)
    assert (1, 4, "off") not in switches.writes
    do(service, "cycle")  # at once


@pytest.mark.parametrize("action", ["on", "off", "cycle"])
def test_a_port_never_to_switch(made, switches, action):
    service = made(never_switch=[[1, 4]])
    with pytest.raises(RefusedError, match="switch 1 port 4.*never_switch"):
        do(service, action)
    assert switches.writes == []
    do(service, action, port=3)


def test_the_readings_hear_of_every_write(service, switches, monkeypatch):
    heard = []
    monkeypatch.setattr(service._readings, "written", lambda index: heard.append((index, len(switches.writes))))
    switches.answers = [LOST, None]
    do_not_care = pytest.raises(NotConfirmedError)
    with do_not_care:
        do(service, "cycle", 2, 1)
    assert heard == [(2, 1), (2, 2), (2, 3)]


@pytest.fixture
def released(monkeypatch, tmp_path):
    """The calls of sudo so far, once `count` of them have come."""
    calls = tmp_path / "calls"
    sudo = tmp_path / "sudo"
    sudo.write_text(f'#!/bin/sh\necho "called with $@" >> {calls}\n')
    sudo.chmod(0o755)
    monkeypatch.setattr(power.release, "SUDO", str(sudo))
    return lambda: calls.read_text().splitlines() if calls.exists() else []


def test_the_leases_are_released_after_a_confirmed_off_only(made, switches, released):
    service = made(lease_release=True)
    do(service, "off")
    do(service, "cycle", port=3)
    do(service, "on", port=2)
    for answers in (["off", LOST, LOST, LOST], [LOST]):
        switches.answers = answers
        with pytest.raises(NotConfirmedError):
            do(service, "cycle", 2, 1)
    switches.answers = [LOST]
    with pytest.raises(NotConfirmedError):
        do(service, "off", 2, 2)
    service.finish()  # waits for the releases too
    script = "called with -n /usr/local/sbin/fpgas-release-port-lease"
    assert sorted(released()) == [f"{script} v2103 --cause power-cycle", f"{script} v2104 --cause power-off",
                                  f"{script} v2201 --cause power-cycle"]


def test_without_the_key_no_lease_is_released(service, switches, released):
    do(service, "off")
    do(service, "cycle", port=3)
    service.finish()
    assert released() == []


def test_a_release_that_hangs_or_fails_changes_no_answer(made, switches, monkeypatch, tmp_path, caplog):
    service = made(lease_release=True)
    sudo = tmp_path / "sudo"
    sudo.write_text("#!/bin/sh\nsleep 2\nexit 3\n")
    sudo.chmod(0o755)
    monkeypatch.setattr(power.release, "SUDO", str(sudo))
    began = time.monotonic()
    assert do(service, "off").state == "off"
    assert time.monotonic() - began < 1.5
    monkeypatch.setattr(power.release, "SUDO", str(tmp_path / "none"))
    assert do(service, "off", port=3).state == "off"
    service.finish()
    assert "switch 1 port 4: the lease release ended with status 3" in caplog.text
    assert "switch 1 port 3: the lease release did not start" in caplog.text


def test_the_stop_waits_for_the_cycles_under_way_and_takes_no_new_one(service, switches):
    reached, end = threading.Event(), threading.Event()
    switches.before = lambda port, on: reached.set() or end.wait(10)
    cycle = service.start(board(), "cycle")
    assert reached.wait(10)
    with ThreadPoolExecutor(1) as pool:
        stopped = pool.submit(service.finish)
        time.sleep(0.2)
        assert not stopped.done()
        with pytest.raises(BusyError, match="stopping.*nothing was sent"):
            service.start(board(port=3), "on")
        end.set()
        stopped.result(10)
    assert cycle.done()
    assert switches.writes == [(1, 4, "off"), (1, 4, "on")]


def leave(gateway, *left):
    (gateway.state / state.NAME).write_text(json.dumps({"switch_on": left}))


def until(what):
    deadline = time.monotonic() + 10
    while not what():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_new_run_switches_on_what_the_last_one_left(gateway, made, switches, noted, again):
    leave(gateway, [1, 4], [2, 1])
    switches.answers = [LOST] * 9  # more than one request would try
    service = made()
    assert switches.writes == []
    service.recover()
    until(lambda: noted() == [])
    assert (switches.on[1, 4], switches.on[2, 1]) == (True, True)
    assert {w[2] for w in switches.writes} == {"on"}
    until(lambda: not service._threads)
    with pytest.raises(HeldError):
        do(service, "off")  # it has just been switched on


def test_an_off_that_came_first_is_not_undone(gateway, made, switches, noted, monkeypatch):
    monkeypatch.setattr(power, "AGAIN_PAUSE", 0.3)
    leave(gateway, [1, 4])
    switches.answers = [LOST]
    service = made()
    service.recover()
    until(lambda: switches.writes)
    do(service, "off")
    until(lambda: not service._threads)
    assert switches.on[1, 4] is False
    assert switches.writes == [(1, 4, "on"), (1, 4, "off")]


def test_a_stop_does_not_wait_for_a_switch_that_does_not_answer(gateway, made, switches, noted):
    leave(gateway, [1, 4])
    switches.answers = [LOST]
    service = made()
    service.recover()
    until(lambda: switches.writes)
    began = time.monotonic()
    service.finish()
    assert time.monotonic() - began < 5
    assert noted() == [[1, 4]]


@pytest.mark.parametrize("left, settings", [([1, 5], {}), ([3, 1], {}), ([1, 4], {"never_switch": [[1, 4]]})])
def test_a_port_left_that_may_not_be_switched_any_more_stops_the_start(gateway, made, left, settings):
    leave(gateway, left)
    with pytest.raises(ConfigError, match=f"switch {left[0]} port {left[1]}.*switch-on.json"):
        made(**settings)


def test_the_pauses_are_the_sites(gateway):
    assert (power.ON_TRIES, power.ON_PAUSE, power.OFF_SECONDS) == (3, 1, 0.5)
    assert (power.AGAIN_PAUSE, power.LOG_AGAIN) == (10, 600)
    assert power.HOLDS == {"off": 10, "on": 60, "cycle": 60}


def test_a_fault_of_our_own_gives_the_port_back(service, monkeypatch, caplog):
    caplog.set_level(logging.ERROR)

    def broken(board):
        raise GatewayError("the switches file is gone")
    monkeypatch.setattr(ports, "open_power", broken)
    for _ in range(2):
        with pytest.raises(GatewayError, match="is gone"):
            do(service, "cycle")


def test_the_community_is_in_the_test(gateway):
    assert os.environ["FPGAS_SWITCH_COMMUNITY_1"] in str(LOST)
