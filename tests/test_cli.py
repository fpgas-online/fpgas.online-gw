import hashlib
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import paramiko
import pytest
import yaml

from fpgas_online_gw import cli
from fpgas_online_gw.app import create_app
from fpgas_online_gw.config import load_config
from fpgas_online_gw.errors import ConfigError
from tests.conftest import TOKEN

README = (Path(__file__).parent.parent / "README.md").read_text()


@pytest.fixture
def started(monkeypatch):
    """The calls that would have started the server."""
    calls = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **options: calls.append(options))
    monkeypatch.setattr(cli.shutil, "which", lambda program: f"/usr/bin/{program}")
    monkeypatch.setattr(cli.reach, "check_network", lambda network: None)
    return calls


def stopped_with(capsys, gateway, started):
    assert cli.main(["serve", "--config", str(gateway.gw_yaml)]) == 1
    assert started == []
    printed = capsys.readouterr()
    assert printed.out == ""
    assert re.fullmatch(r"fpgas-gw: [^\n]+\n", printed.err)
    return printed.err


def test_a_good_configuration_starts(gateway, started):
    assert cli.main(["serve", "--config", str(gateway.gw_yaml)]) == 0
    assert started == [{"host": "127.0.0.1", "port": 8090, "access_log": False}]


def test_there_is_no_way_to_listen_elsewhere(gateway, started):
    with pytest.raises(SystemExit):
        cli.main(["serve", "--config", str(gateway.gw_yaml), "--host", "0.0.0.0"])
    assert started == []


def test_a_wrong_configuration_stops(gateway, started, capsys):
    gateway.write(tokens=[])
    assert "tokens" in stopped_with(capsys, gateway, started)


def test_a_wrong_switches_file_stops(gateway, started, capsys):
    gateway.switches_yml.write_text("switches: [")
    assert "switches.yml" in stopped_with(capsys, gateway, started)


def test_a_missing_community_stops(gateway, started, capsys, monkeypatch):
    monkeypatch.delenv("FPGAS_SWITCH_COMMUNITY_1")
    assert "FPGAS_SWITCH_COMMUNITY_1" in stopped_with(capsys, gateway, started)


@pytest.mark.parametrize("program", ["ip", "ping", "snmpget", "snmpbulkwalk", "snmpset"])
def test_a_missing_program_stops(gateway, started, capsys, monkeypatch, program):
    monkeypatch.setattr(cli.shutil, "which", lambda p: None if p == program else p)
    assert program in stopped_with(capsys, gateway, started)


def test_a_machine_that_is_not_on_the_boards_network_stops(gateway, started, capsys, monkeypatch):
    def elsewhere(network):
        raise ConfigError(f"no address in {network}")
    monkeypatch.setattr(cli.reach, "check_network", elsewhere)
    assert "no address in 10.21" in stopped_with(capsys, gateway, started)


def test_a_port_never_to_switch_that_is_a_trunk_stops(gateway, started, capsys):
    gateway.write(never_switch=[[1, 5]])
    assert "'never_switch': switch 1 port 5" in stopped_with(capsys, gateway, started)


def test_a_lease_release_without_its_script_stops(gateway, started, capsys, monkeypatch, tmp_path):
    gateway.write(lease_release=True)
    monkeypatch.setattr(cli.release, "SUDO", str(gateway.gw_yaml))
    monkeypatch.setattr(cli.release, "SCRIPT", str(tmp_path / "fpgas-release-port-lease"))
    assert "fpgas-release-port-lease" in stopped_with(capsys, gateway, started)
    (tmp_path / "fpgas-release-port-lease").touch()
    assert cli.main(["serve", "--config", str(gateway.gw_yaml)]) == 0


def test_an_upload_key_that_is_missing_stops(gateway, started, capsys, tmp_path):
    gateway.write(uploads={"key": str(tmp_path / "none"), "known_hosts": str(tmp_path / "none"), "max_bytes": 1})
    assert "'uploads': " in stopped_with(capsys, gateway, started)


def test_a_broken_state_file_stops(gateway, started, capsys):
    (gateway.state / cli.state.NAME).write_text("{")
    assert "see that every board has its power" in stopped_with(capsys, gateway, started)


def test_a_second_service_stops(gateway, started, capsys):
    with cli.state.only_one(gateway.state):
        assert "another fpgas-gw" in stopped_with(capsys, gateway, started)


def test_a_write_of_an_earlier_run_is_waited_for_before_the_start(gateway, started, monkeypatch):
    monkeypatch.setattr(cli.state, "wait_for_earlier_writes", lambda: started.append("waited"))
    assert cli.main(["serve", "--config", str(gateway.gw_yaml)]) == 0
    assert started[0] == "waited"
    assert len(started) == 2


def test_a_poe_package_that_does_not_fit_stops(gateway, started, capsys, monkeypatch):
    monkeypatch.setitem(cli.ports._USED, cli.ports.PortView, {"port", "a_new_field"})
    assert "a_new_field" in stopped_with(capsys, gateway, started)


@pytest.mark.parametrize("option, rights", [
    ([], ["read"]), (["--power"], ["read", "power"]), (["--upload"], ["read", "upload"]),
    (["--upload", "--power"], ["read", "power", "upload"]),
])
def test_a_token_and_its_line_for_the_file(gateway, capsys, option, rights):
    assert cli.main(["token", "web-2", *option]) == 0
    printed = capsys.readouterr().out
    token = re.search(r"^  (\S{43,})$", printed, re.M)[1]
    assert printed.count(token) == 1
    entry = yaml.safe_load(re.search(r"^  - \{.*\}$", printed, re.M)[0])
    assert entry == [{"name": "web-2", "sha256": hashlib.sha256(token.encode()).hexdigest(), "rights": rights}]
    gateway.write(tokens=entry)
    assert list(load_config(gateway.gw_yaml).tokens) == ["web-2"]


def test_a_name_the_file_would_refuse(capsys):
    assert cli.main(["token", "Web 2"]) == 1
    assert capsys.readouterr().out == ""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_real_service_answers_on_127_0_0_1_only_and_logs_no_token(gateway, tmp_path):
    port = free_port()
    gateway.write(port=port)
    for program in cli.PROGRAMS:  # the service looks for them, and asks ip for this machine's addresses
        (tmp_path / program).write_text("""#!/bin/sh\necho '[{"addr_info": [{"local": "10.21.0.1"}]}]'\n""")
        (tmp_path / program).chmod(0o755)
    output = tmp_path / "output"
    with open(output, "w") as f:
        service = subprocess.Popen([sys.executable, "-m", "fpgas_online_gw.cli", "serve", "--config", gateway.gw_yaml],
                                   stdout=f, stderr=f, env=os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    try:
        for _ in range(100):
            if "running on" in output.read_text():
                break
            assert service.poll() is None, output.read_text()
            time.sleep(0.1)
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/ports/1/4/console?token={TOKEN}",
                                         headers={"Authorization": f"Bearer {TOKEN}"})
        with urllib.request.urlopen(request, timeout=5) as answer:
            assert answer.status == 200
        # all of 127/8 is this machine: a service on every address would answer here too
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.2", port), timeout=5)
    finally:
        service.terminate()
        service.wait(timeout=10)
    assert "GET /api/ports/1/4/console 200 token=web" in output.read_text()
    assert TOKEN not in output.read_text()


def test_the_readmes_configuration_file_is_one_the_service_takes(tmp_path):
    example = re.search(r"```yaml\n(.*?)```", README, re.S)[1]
    path = tmp_path / "gw.yaml"
    for directory in ("/var/log/netconsole", "/var/lib/fpgas-gw"):
        assert directory in example
        example = example.replace(directory, str(tmp_path))
    key = paramiko.ECDSAKey.generate()
    key.write_private_key_file(str(tmp_path / "board-key"))
    (tmp_path / "boards-known-hosts").write_text(f"10.21.*.* {key.get_name()} {key.get_base64()}\n")
    assert example.count("/etc/fpgas-online/board") == 2
    path.write_text(example.replace("/etc/fpgas-online/board", f"{tmp_path}/board"))
    config = load_config(path)
    assert config.upload_tokens < set(config.tokens)
    assert config.uploads.max_bytes == 64 * 2**20
    assert config.power_tokens < set(config.tokens)  # one of each kind
    assert config.lease_release


def test_the_readme_names_every_endpoint(gateway):
    for route in create_app(load_config(gateway.gw_yaml)).routes:
        method, = route.methods - {"HEAD"}
        path = route.path.replace(":rest", "").replace("{", "<").replace("}", ">")
        assert f"### `{method} {path}" in README
