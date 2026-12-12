"""A gateway's files in a temporary directory: gw.yaml, switches.yml and the netconsole receiver's directory."""

import hashlib

import pytest
import yaml

TOKEN = "a-token-for-the-tests-only"
SHA256 = hashlib.sha256(TOKEN.encode()).hexdigest()

# switch 1: ports 1-6 are access ports, but 5 and 6 are trunks; switch 2: ports 1-2
SWITCHES = [
    {"index": 1, "model": "gsm7252ps", "mgmt_host": "192.0.2.1", "access_ports": 6, "gateway_trunk_port": 5,
     "downstream_trunk_ports": [6], "house_uplink_port": 51},
    {"index": 2, "model": "s3300", "mgmt_host": "192.0.2.2", "access_ports": 2, "gateway_trunk_port": 49,
     "downstream_trunk_ports": [], "house_uplink_port": 50},
]


class Gateway:
    """The files, and the two ways a test changes them."""

    def __init__(self, directory):
        self.console = directory / "netconsole"
        self.console.mkdir()
        self.state = directory / "state"
        self.state.mkdir()
        self.gw_yaml = directory / "gw.yaml"
        self.switches_yml = directory / "switches.yml"
        self.settings = {"port": 8090, "board_network": "10.21", "netconsole_dir": str(self.console),
                         "state_dir": str(self.state), "never_switch": [],
                         "tokens": [{"name": "web", "sha256": SHA256, "rights": ["read", "power"]}]}
        self.write()
        self.write_switches(SWITCHES)

    def write(self, **changes):
        """gw.yaml with these keys changed (added, if it has no such key)."""
        self.settings |= changes
        self.gw_yaml.write_text(yaml.safe_dump(self.settings))

    def write_switches(self, switches):
        self.switches_yml.write_text(yaml.safe_dump({"switches": switches}))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    files = Gateway(tmp_path)
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(files.switches_yml))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_1", "community-one")
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_2", "community-two")
    monkeypatch.delenv("FPGAS_SWITCH_COMMUNITY", raising=False)
    return files
