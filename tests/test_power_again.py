"""The service goes on switching on a port whose "on" the switch did not confirm."""

import math
import threading
import time

import pytest

from fpgas_online_gw import ports, power
from fpgas_online_gw.errors import HeldError, NotConfirmedError
from tests.test_power import LOST, again, board, do, made, noted, service, switches, until  # noqa: F401 (fixtures)


def fail(service, switches, action="cycle", more=0):  # noqa: F811
    switches.answers = (["off"] + [LOST] * 3 if action == "cycle" else [LOST]) + [LOST] * more
    with pytest.raises(NotConfirmedError, match="keeps trying to switch it on"):
        do(service, action)


class Gate:
    """Holds the next background "on" at the switch until it is opened."""

    def __init__(self, switches):  # noqa: F811
        self.reached, self.open = threading.Event(), threading.Event()
        switches.before = self.before

    def before(self, port, on):
        if on and not self.reached.is_set():
            self.reached.set()
            self.open.wait(10)


@pytest.mark.parametrize("action", ["cycle", "on"])
def test_it_goes_on_until_the_switch_confirms(service, switches, noted, again, action):  # noqa: F811
    fail(service, switches, action, more=5)
    until(lambda: noted() == [])
    until(lambda: not service._threads)
    assert [w[2] for w in switches.writes] == (["off"] + ["on"] * 9 if action == "cycle" else ["on"] * 7)
    with pytest.raises(HeldError):
        do(service, "off")  # held as after any "on"


def test_a_port_that_fails_again_later_is_tried_again(service, switches, noted, again):  # noqa: F811
    for _ in range(2):
        fail(service, switches)
        until(lambda: not service._threads)  # so the second needs a new thread
        assert noted() == []
        service._held.clear()
    assert switches.on[1, 4]


def test_a_port_has_one_thread_however_often_it_fails(service, switches):  # noqa: F811
    for _ in range(3):
        fail(service, switches)
    until(lambda: len(service._threads) == 1)


def test_an_off_that_nobody_confirmed_is_not_repeated(service, switches, noted, again):  # noqa: F811
    switches.answers = [LOST]
    with pytest.raises(NotConfirmedError) as caught:
        do(service, "off")
    assert "keeps trying" not in str(caught.value)
    until(lambda: not service._threads)
    assert switches.writes == [(1, 4, "off")]


@pytest.mark.parametrize("answer", ["the truth", LOST])
def test_an_off_that_arrives_while_a_retry_is_being_sent(service, switches, noted, again, answer):  # noqa: F811
    fail(service, switches)
    gate = Gate(switches)
    switches.answers = [answer]
    assert gate.reached.wait(10)
    held = []
    switches.before = lambda port, on: held.append(service._held[port].until)
    off = service.start(board(), "off")  # not a HeldError
    gate.open.set()
    assert off.result(10).state == "off"
    until(lambda: not service._threads)
    time.sleep(0.1)
    assert held == [math.inf]  # the "on" that was confirmed meanwhile has not put its own hold there
    assert switches.writes[-1] == (1, 4, "off")
    assert switches.on[1, 4] is False
    assert noted() == []


def test_an_off_that_is_confirmed_just_before_a_retry_is_sent(service, switches, noted, monkeypatch):  # noqa: F811
    """After the retry has looked whether the port is still noted, and before it has the switch."""
    fail(service, switches)

    def open_power(of):
        monkeypatch.setattr(ports, "open_power", switches.open)
        do(service, "off")
        return switches.open(of)

    monkeypatch.setattr(ports, "open_power", open_power)
    service._try_on(board())
    assert switches.writes[-1] == (1, 4, "off")
    assert switches.on[1, 4] is False


@pytest.mark.parametrize("port, sent", [((1, 4), False), ((1, 3), False), ((2, 1), True)])
def test_a_request_that_waits_for_the_switch_goes_before(service, switches, port, sent):  # noqa: F811
    fail(service, switches)
    before = len(switches.writes)
    service._held[port] = power._Hold(60, math.inf)  # taken, and its thread does not have the switch yet
    assert service._try_on(board()) == (sent, None)
    assert len(switches.writes) == before + sent


@pytest.mark.parametrize("action", ["on", "cycle"])
def test_a_request_goes_before_and_ends_the_retries(service, switches, noted, action):  # noqa: F811
    fail(service, switches)
    assert do(service, action).state == "on"
    assert noted() == []


def test_no_retry_is_sent_while_a_request_for_the_switch_waits(service, switches, noted, again):  # noqa: F811
    fail(service, switches)
    gate = Gate(switches)
    assert gate.reached.wait(10)
    sent = len(switches.writes)
    switches.answers = [LOST]  # for the retry that is held
    waiting = service.start(board(port=3), "cycle")
    gate.open.set()
    waiting.result(10)
    until(lambda: noted() == [])
    assert switches.writes[sent:sent + 2] == [(1, 3, "off"), (1, 3, "on")]


def test_a_stop_ends_the_retrying_and_the_note_stays(service, switches, noted):  # noqa: F811
    fail(service, switches)
    began = time.monotonic()
    service.finish()
    assert time.monotonic() - began < 5
    assert noted() == [[1, 4]]
    assert len(switches.writes) == 4


def test_a_fault_of_our_own_does_not_end_the_retrying(service, switches, noted, again, monkeypatch):  # noqa: F811
    fail(service, switches)
    tried = []

    def broken(board):
        tried.append(board)
        raise RuntimeError("the switches file is gone")

    monkeypatch.setattr(ports, "open_power", broken)
    until(lambda: len(tried) > 2)
    monkeypatch.setattr(ports, "open_power", switches.open)
    until(lambda: noted() == [])


def test_the_log_is_not_filled(service, switches, noted, again, monkeypatch, caplog):  # noqa: F811
    now = [1000.0]
    monkeypatch.setattr(power.time, "monotonic", lambda: now[0])
    fail(service, switches, more=100000)

    def failed():
        return [r for r in caplog.messages if "Trying every" in r]

    def tries(count):
        # with the real clock's sleep only: the other one stands still
        target = len(switches.writes) + count
        while len(switches.writes) < target:
            time.sleep(0.01)

    tries(5)
    assert len(failed()) == 1  # at once, and no more
    now[0] += 599
    tries(5)
    assert len(failed()) == 1
    now[0] += 1
    tries(5)
    assert len(failed()) == 2
    assert "community-one" not in caplog.text
    switches.answers = []
    while noted():
        time.sleep(0.01)
    while service._threads:
        time.sleep(0.01)
    assert [r for r in caplog.messages if "on again" in r] == ["switch 1 port 4: it is on again"]
    assert len([r for r in caplog.messages if "was not confirmed: " in r and "Trying" not in r]) == 3  # the request's
