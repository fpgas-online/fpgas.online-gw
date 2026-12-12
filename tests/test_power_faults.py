"""What the service's own machine cannot do: write the state file, or start a thread."""

import threading

import pytest

from fpgas_online_gw import app, ports, power, state
from fpgas_online_gw.errors import GatewayError, NotConfirmedError
from tests.test_power import LOST, again, board, do, made, noted, service, switches, until  # noqa: F401 (fixtures)
from tests.test_state import full  # noqa: F401 (fixture)


def test_a_confirmed_off_holds_after_a_restart_though_a_write_of_the_file_failed(  # noqa: F811
        made, service, switches, noted, full):  # noqa: F811
    switches.before = lambda port, on: full(True)
    do(service, "on")  # noted, then not struck off
    service._held.clear()
    full(False)
    switches.before = lambda port, on: None
    do(service, "off")
    assert noted() == []
    service.finish()
    next_run = made()
    next_run.recover()
    until(lambda: not next_run._threads)
    assert switches.on[1, 4] is False


def test_the_file_is_written_in_the_background_until_that_succeeds(  # noqa: F811
        service, switches, noted, full, monkeypatch):  # noqa: F811
    monkeypatch.setattr(power, "STORE_PAUSE", 0.01)
    switches.before = lambda port, on: full(True)
    do(service, "on")
    assert noted() == [[1, 4]]
    real, calls = service._to_switch_on.store_again, []
    monkeypatch.setattr(service._to_switch_on, "store_again", lambda: (calls.append(1), real()))
    until(lambda: len(calls) >= 3)  # not given up after the first one that fails
    full(False)
    until(lambda: noted() == [] and not service._threads)
    full(True)
    do(service, "on", port=3)  # and the same a second time
    assert noted() == []
    full(False)
    until(lambda: not service._threads)
    assert not service._to_switch_on.outdated


def test_an_on_that_could_not_be_noted_is_noted_as_soon_as_the_file_can_be_written(  # noqa: F811
        service, switches, noted, full, monkeypatch):  # noqa: F811
    monkeypatch.setattr(power, "STORE_PAUSE", 0.01)
    full(True)
    switches.answers = [LOST]
    with pytest.raises(NotConfirmedError):
        do(service, "on")
    assert noted() == []
    full(False)
    until(lambda: noted() == [[1, 4]])


def test_an_answer_during_a_stop_promises_only_what_the_next_start_does(service, switches, full):  # noqa: F811
    def stopping(port, on):
        service._stopping.set()

    def stopping_with_an_old_file(port, on):
        service._stopping.set()
        full(True)
        service._to_switch_on.add((2, 1), needed=False)

    next_start = " The next start of the service switches it on."
    for before, promise in (stopping, next_start), (stopping_with_an_old_file, ""):
        service._stopping.clear()
        service._held.clear()
        switches.before, switches.answers = before, ["off", LOST, LOST, LOST]
        with pytest.raises(NotConfirmedError) as caught:
            do(service, "cycle")
        assert str(caught.value).endswith(f"tried 3 times.{promise} It can be tried again at once")


def test_the_stop_writes_the_file_once_more(service, switches, noted, full, caplog):  # noqa: F811
    switches.before = lambda port, on: full(True)
    do(service, "on")
    service.finish()
    assert "out of date at the end" in caplog.text
    assert noted() == [[1, 4]]
    full(False)
    service.finish()
    assert noted() == []


def test_a_full_disk_does_not_keep_a_port_off(service, switches, full, again, caplog):  # noqa: F811
    full(True)
    switches.answers = [LOST]
    with pytest.raises(NotConfirmedError, match="keeps trying to switch it on. It can"):  # no word of a restart
        do(service, "on")
    until(lambda: switches.writes == [(1, 4, "on")] * 2)  # and it is tried again
    assert "cannot be written" in caplog.text
    with pytest.raises(GatewayError, match="nothing was sent"):
        do(service, "cycle", port=3)
    assert len(switches.writes) == 2


@pytest.fixture
def threads(monkeypatch):
    """Lets the service start only so many threads more."""
    real, left = threading.Thread.start, [None]

    def start(thread):
        if left[0] is not None:
            left[0] -= 1
            if left[0] < 0:
                raise RuntimeError("can't start new thread")
        real(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    return lambda count: left.__setitem__(0, count)


def test_a_confirmed_off_is_done_without_a_thread_for_the_release(made, switches, threads, caplog):  # noqa: F811
    releasing = made(lease_release=True)
    threads(1)
    assert do(releasing, "off").state == "off"
    threads(1)
    assert do(releasing, "cycle", port=3).state == "on"
    assert "switch 1 port 4: no thread for the lease release: can't start new thread" in caplog.text
    threads(None)


def test_a_port_without_a_thread_for_its_tries_is_taken_up_by_the_next_request(  # noqa: F811
        service, switches, noted, again, threads, caplog):  # noqa: F811
    switches.answers = [LOST]
    threads(1)
    with pytest.raises(NotConfirmedError):
        do(service, "on")
    assert "switch 1 port 4: no thread for the tries to switch it on" in caplog.text
    threads(None)
    assert noted() == [[1, 4]]
    do(service, "off", 2, 1)  # any port's
    until(lambda: noted() == [] and not service._threads)
    assert switches.writes[-1] == (1, 4, "on")


def test_a_switchs_control_characters_do_not_reach_the_log(service, switches, caplog):  # noqa: F811
    switches.answers = [RuntimeError("a\x1b[2Jb\x00\x9b\u202ec\r\nd community-one")]
    with pytest.raises(NotConfirmedError):
        do(service, "off")
    assert "a[2Jbc d [community]" in caplog.text
    assert ports.without_community("a\tb") == "a b"


def test_the_limits_for_the_file():
    assert (power.STORE_PAUSE, state.LOG_AGAIN, app.BODY_WAIT) == (10, 600, 10)
