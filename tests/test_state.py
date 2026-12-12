"""What outlives a restart: the list of ports to switch on, and the writes of an earlier run."""

import json
import subprocess
import time

import pytest

from fpgas_online_gw import state
from fpgas_online_gw.errors import ConfigError, GatewayError


def test_a_port_is_there_for_the_next_run_until_it_is_settled(tmp_path):
    first = state.ToSwitchOn(tmp_path)
    first.add((1, 4), needed=True)
    first.add((2, 1), needed=True)
    first.add((1, 4), needed=True)
    assert list(state.ToSwitchOn(tmp_path)) == [(1, 4), (2, 1)]
    first.remove((1, 4))
    first.remove((1, 3))  # was never there
    assert list(state.ToSwitchOn(tmp_path)) == [(2, 1)]
    assert (1, 4) not in first
    assert (2, 1) in first


def test_a_first_run(tmp_path):
    assert list(state.ToSwitchOn(tmp_path)) == []


@pytest.mark.parametrize("text", [
    "", "{", "[]", "{}", '{"switch_on": 5}', '{"switch_on": [1, 4]}', '{"switch_on": [[1]]}',
    '{"switch_on": [["1", 4]]}', '{"switch_on": [[true, 4]]}', '{"switch_on": [], "more": 1}', "\x00",
])
def test_a_file_that_is_not_ours_stops_the_start(tmp_path, text):
    (tmp_path / state.NAME).write_text(text)
    with pytest.raises(ConfigError, match=state.NAME) as caught:
        state.ToSwitchOn(tmp_path)
    assert "\n" not in str(caught.value)


def test_a_write_that_fails_says_so_and_notes_nothing(tmp_path, monkeypatch):
    ports = state.ToSwitchOn(tmp_path)
    ports.add((1, 1), needed=True)

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state.os, "replace", full)
    with pytest.raises(GatewayError, match="No space left on device"):
        ports.add((1, 4), needed=True)
    assert (1, 4) not in ports
    monkeypatch.undo()
    assert list(state.ToSwitchOn(tmp_path)) == [(1, 1)]  # the file from before is whole


def on_disk(directory):
    return json.loads((directory / state.NAME).read_text())["switch_on"]


@pytest.fixture
def full(monkeypatch):
    """Makes every write of the file fail, or work again."""
    real = state.os.replace

    def fail(*_):
        raise OSError(28, "No space left on device")

    return lambda is_full: monkeypatch.setattr(state.os, "replace", fail if is_full else real)


def test_a_file_that_was_not_written_is_written_by_the_next_change_even_of_a_port_that_is_not_there(tmp_path, full):
    ports = state.ToSwitchOn(tmp_path)
    ports.add((1, 4), needed=True)
    full(True)
    ports.remove((1, 4))  # the switch did what was asked: that is the answer
    assert (1, 4) not in ports
    assert (ports.outdated, on_disk(tmp_path)) == (True, [[1, 4]])
    full(False)
    ports.remove((1, 4))
    assert (ports.outdated, on_disk(tmp_path)) == (False, [])


def test_a_note_that_is_not_needed_is_kept_in_memory_until_it_can_be_written(tmp_path, full):
    ports = state.ToSwitchOn(tmp_path)
    full(True)
    ports.add((1, 4), needed=False)
    assert (1, 4) in ports
    with pytest.raises(GatewayError):
        ports.add((1, 4), needed=True)  # in memory is not enough for this one
    full(False)
    ports.store_again()
    assert (ports.outdated, on_disk(tmp_path)) == (False, [[1, 4]])


def test_a_fault_after_the_file_is_the_new_one_leaves_the_port_noted(tmp_path, monkeypatch):
    real, broken = state.os.fsync, [True]

    def fsync(fd):
        if broken[0] and state.os.path.isdir(f"/proc/self/fd/{fd}"):
            raise OSError(5, "Input/output error")
        real(fd)

    monkeypatch.setattr(state.os, "fsync", fsync)
    ports = state.ToSwitchOn(tmp_path)
    ports.add((1, 4), needed=True)
    assert (1, 4) in ports
    assert (ports.outdated, on_disk(tmp_path)) == (True, [[1, 4]])
    broken[0] = False
    ports.remove((1, 4))
    assert (ports.outdated, on_disk(tmp_path)) == (False, [])


def test_a_file_that_cannot_be_written_does_not_fill_the_log(tmp_path, full, monkeypatch, caplog):
    now = [1000.0]
    monkeypatch.setattr(state.time, "monotonic", lambda: now[0])
    ports = state.ToSwitchOn(tmp_path)
    full(True)
    ports.add((1, 4), needed=False)
    for wait, lines in [(0, 1), (599, 1), (1, 2), (599, 2)]:
        now[0] += wait
        ports.store_again()
        assert len([m for m in caplog.messages if "cannot be written" in m]) == lines
    full(False)
    ports.store_again()
    ports.store_again()
    assert len([m for m in caplog.messages if "up to date again" in m]) == 1
    full(True)
    ports.remove((1, 4))
    assert len([m for m in caplog.messages if "cannot be written" in m]) == 3  # a new fault, said at once


def test_one_service_for_a_directory(tmp_path):
    with state.only_one(tmp_path):
        with pytest.raises(ConfigError, match="another fpgas-gw"), state.only_one(tmp_path):
            pass
    with state.only_one(tmp_path):
        pass


def test_a_lock_that_cannot_be_opened(tmp_path):
    (tmp_path / "lock").mkdir()
    with pytest.raises(ConfigError, match="lock: cannot be opened"), state.only_one(tmp_path):
        pass


@pytest.fixture
def snmpset(tmp_path):
    """Starts a program named snmpset that runs for so many seconds."""
    program = tmp_path / "snmpset"
    program.write_text('#!/bin/sh\nexec 2>&1\nsleep "$1"\n:\n')
    program.chmod(0o755)
    started = []

    def start(seconds):
        started.append(subprocess.Popen([program, str(seconds)]))
        time.sleep(0.1)

    yield start
    for process in started:
        process.kill()
        process.wait()


def test_a_write_of_an_earlier_run_is_waited_for(snmpset):
    state.wait_for_earlier_writes(5)
    snmpset(8)
    began = time.monotonic()
    with pytest.raises(ConfigError, match="snmpset"):
        state.wait_for_earlier_writes(0.2)
    assert time.monotonic() - began < 4


def test_the_start_goes_on_when_the_earlier_write_has_ended(snmpset):
    snmpset(1)
    began = time.monotonic()
    state.wait_for_earlier_writes(10)
    assert 0.5 < time.monotonic() - began < 4
