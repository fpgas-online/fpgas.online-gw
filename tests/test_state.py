"""What outlives a restart: the list of ports to switch on, and the writes of an earlier run."""

import json
import subprocess
import time

import pytest

from fpgas_online_gw import state
from fpgas_online_gw.errors import ConfigError, GatewayError


def test_a_port_is_there_for_the_next_run_until_it_is_settled(tmp_path):
    first = state.ToSwitchOn(tmp_path)
    first.add((1, 4))
    first.add((2, 1))
    first.add((1, 4))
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
    ports.add((1, 1))

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state.os, "replace", full)
    with pytest.raises(GatewayError, match="No space left on device"):
        ports.add((1, 4))
    assert (1, 4) not in ports
    monkeypatch.undo()
    assert list(state.ToSwitchOn(tmp_path)) == [(1, 1)]  # the file from before is whole


def test_a_port_that_cannot_be_struck_off_is_logged_and_goes_with_the_next_write(tmp_path, monkeypatch, caplog):
    ports = state.ToSwitchOn(tmp_path)
    ports.add((1, 1))

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state.os, "replace", full)
    ports.remove((1, 1))  # the switch did what was asked: that is the answer
    assert "switch 1 port 1" in caplog.text
    monkeypatch.undo()
    ports.add((1, 2))
    assert json.loads((tmp_path / state.NAME).read_text()) == {"switch_on": [[1, 2]]}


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
    snmpset(0.7)
    began = time.monotonic()
    with pytest.raises(ConfigError, match="snmpset"):
        state.wait_for_earlier_writes(0.2)
    assert time.monotonic() - began < 0.5


def test_the_start_goes_on_when_the_earlier_write_has_ended(snmpset):
    snmpset(0.5)
    began = time.monotonic()
    state.wait_for_earlier_writes(5)
    assert 0.2 < time.monotonic() - began < 2
