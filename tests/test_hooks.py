"""Hook console scripts: dhcp-script event mapping + fail-silent contract,
netconsole datagram -> event mapping, CLI parser defaults."""

from __future__ import annotations

import json

from fpgas_online_gw import cli, dhcp_script, netconsole

# -- fpgas-gw-dhcp-script --------------------------------------------------


def test_dhcp_build_event():
    env = {
        "DNSMASQ_INTERFACE": "eth-local.2107",
        "DNSMASQ_LEASE_LENGTH": "3600",
        "PATH": "/usr/bin",  # non-DNSMASQ env must not leak into the event
    }
    event = dhcp_script.build_event(["add", "b8:27:eb:00:00:01", "10.21.1.7", "pi-sw1-p7"], env)
    assert event == {
        "kind": "dhcp",
        "hostname": "pi-sw1-p7",
        "detail": {
            "action": "add",
            "mac": "b8:27:eb:00:00:01",
            "ip": "10.21.1.7",
            "hostname": "pi-sw1-p7",
            "dnsmasq_interface": "eth-local.2107",
            "dnsmasq_lease_length": "3600",
        },
    }


def test_dhcp_build_event_no_hostname():
    event = dhcp_script.build_event(["del", "aa:bb:cc:dd:ee:ff", "10.21.2.33"], {})
    assert event["hostname"] is None
    assert event["detail"]["action"] == "del"


def test_dhcp_main_posts_event(monkeypatch):
    posted = {}

    def fake_post(event, gateway_url=dhcp_script.GATEWAY_URL):
        posted["event"] = event
        posted["url"] = gateway_url

    monkeypatch.setattr(dhcp_script, "post_event", fake_post)
    assert dhcp_script.main(["old", "b8:27:eb:00:00:01", "10.21.1.7", "pi-sw1-p7"]) == 0
    assert posted["event"]["kind"] == "dhcp"
    assert posted["url"] == "http://127.0.0.1:8090"


def test_dhcp_main_fail_silent(monkeypatch, capsys):
    def boom(event, gateway_url=None):
        raise OSError("connection refused")

    monkeypatch.setattr(dhcp_script, "post_event", boom)
    assert dhcp_script.main(["add", "mac", "ip"]) == 0  # dnsmasq must never see a failure
    assert "dropping event" in capsys.readouterr().err


def test_dhcp_main_bad_argv(capsys):
    assert dhcp_script.main(["add"]) == 0
    assert "expected" in capsys.readouterr().err


def test_dhcp_post_event_wire_format(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data)
        captured["content_type"] = request.get_header("Content-type")
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(dhcp_script.urllib.request, "urlopen", fake_urlopen)
    dhcp_script.post_event({"kind": "dhcp", "detail": {}}, "http://127.0.0.1:8090")
    assert captured["url"] == "http://127.0.0.1:8090/internal/event"
    assert captured["body"] == {"kind": "dhcp", "detail": {}}
    assert captured["content_type"] == "application/json"
    assert captured["timeout"] == dhcp_script.TIMEOUT_S


# -- fpgas-gw-netconsole ---------------------------------------------------


def test_netconsole_build_event_maps_hostname():
    mapping = {"10.21.1.7": "pi-sw1-p7"}
    event = netconsole.build_event("10.21.1.7", b"[  12.3] Kernel panic\r\n", mapping)
    assert event == {
        "kind": "netconsole",
        "hostname": "pi-sw1-p7",
        "detail": {"src": "10.21.1.7", "line": "[  12.3] Kernel panic"},
    }
    assert netconsole.build_event("10.9.9.9", b"\xffhuh", mapping)["hostname"] is None


def test_netconsole_parser_defaults():
    args = netconsole.build_parser().parse_args([])
    assert args.listen_port == 6666
    assert args.gateway_url == "http://127.0.0.1:8090"
    assert args.config == "/etc/fpgas-online/gw.yaml"


def test_netconsole_bad_config_exits_1(tmp_path, capsys):
    missing = str(tmp_path / "nope.yaml")
    assert netconsole.main(["--config", missing]) == 1
    assert "fpgas-gw-netconsole" in capsys.readouterr().err


# -- fpgas-gw --------------------------------------------------------------


def test_cli_parser_defaults():
    args = cli.build_parser().parse_args([])
    assert args.config == "/etc/fpgas-online/gw.yaml"
    assert args.secrets == "/etc/fpgas-online/gw-secrets.yaml"
    assert (args.host, args.port) == ("127.0.0.1", 8090)


def test_cli_bad_config_exits_1(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "nope.yaml")]) == 1
    assert "fpgas-gw" in capsys.readouterr().err
