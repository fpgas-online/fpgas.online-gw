import threading

import pytest

from fpgas_online_gw.errors import BusyError
from fpgas_online_gw.shared import Shared


@pytest.fixture
def gate():
    """Jobs wait for it; opened at the end, so no thread is left."""
    event = threading.Event()
    yield event
    event.set()


def test_a_caller_meanwhile_gets_the_same_job(gate):
    shared, runs = Shared(5), []

    def job():
        gate.wait(5)
        runs.append(1)
        return len(runs)

    futures = [shared.start("a", job) for _ in range(6)]
    gate.set()
    assert [f.result(5) for f in futures] == [1] * 6


def test_nothing_is_kept_after_a_job():
    shared = Shared(1)
    assert shared.start("a", lambda: 1).result(5) == 1
    assert shared.start("a", lambda: 2).result(5) == 2
    assert shared.start("b", lambda: 3).result(5) == 3


def test_too_many_at_once(gate):
    shared = Shared(2)
    first = shared.start("a", gate.wait)
    shared.start("b", gate.wait)
    with pytest.raises(BusyError, match="2 are running"):
        shared.start("c", gate.wait)
    assert shared.start("a", gate.wait) is first  # no new job


def test_a_fault_goes_to_the_caller_and_makes_room():
    shared = Shared(1)
    with pytest.raises(ZeroDivisionError):
        shared.start("a", lambda: 1 / 0).result(5)
    assert shared.start("a", lambda: 1).result(5) == 1
