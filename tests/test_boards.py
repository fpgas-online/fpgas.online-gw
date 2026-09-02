import pytest

from fpgas_online_gw import boards
from fpgas_online_gw.config import ConfigError, LegacyBoard

from .conftest import make_config


@pytest.fixture
def board_list(config):
    return boards.load_boards(config)


@pytest.fixture
def by_slug(board_list):
    return {b.slug: b for b in board_list}


def test_load_boards_order_and_slugs(board_list):
    # sorted by (sort_order, slug); legacy pi3 gets sort_order 100+port
    assert [b.slug for b in board_list] == ["tt07", "tt09", "ttgf", "fpga-1", "pi3"]


def test_vlan_board_fields(by_slug):
    tt07 = by_slug["tt07"]
    assert (tt07.kind, tt07.switch, tt07.port) == ("asic", 1, 7)
    assert tt07.hostname == "pi-sw1-p7"
    assert tt07.enabled and tt07.live and not tt07.legacy


def test_legacy_board_fields(by_slug):
    pi3 = by_slug["pi3"]
    assert pi3.legacy
    assert (pi3.kind, pi3.switch, pi3.port) == ("legacy", None, 3)
    assert pi3.hostname == "pi3"
    assert pi3.title == "Arty A7-35T"
    assert pi3.blurb == "shelf 2"
    assert pi3.live


def test_live_rules(by_slug):
    assert not by_slug["tt09"].live  # enabled: false
    assert not by_slug["ttgf"].live  # port: null
    assert by_slug["ttgf"].hostname is None


def test_addresses(by_slug):
    assert boards.address(by_slug["tt07"], "10.21") == "10.21.1.7"
    assert boards.address(by_slug["fpga-1"], "10.21") == "10.21.2.33"
    assert boards.address(by_slug["pi3"], "10.21") == "10.21.0.103"
    assert boards.address(by_slug["ttgf"], "10.21") is None


def test_ssh_ports(by_slug):
    assert boards.ssh_port(by_slug["tt07"]) == 10722  # <s><pp>22, zero-padded
    assert boards.ssh_port(by_slug["fpga-1"]) == 23322
    assert boards.ssh_port(by_slug["pi3"]) == 10322  # <100+p>22
    assert boards.ssh_port(by_slug["ttgf"]) is None


def test_public_entry_live(config, by_slug):
    entry = boards.public_entry(by_slug["tt07"], config)
    assert entry == {
        "site_id": "welland",
        "slug": "tt07",
        "kind": "asic",
        "switch": 1,
        "port": 7,
        "hostname": "pi-sw1-p7",
        "ip_hidden": True,
        "title": "Tiny Tapeout 7",
        "blurb": "TT07 (sky130) on a demo board",
        "description": "",
        "links": [],
        "enabled": True,
        "live": True,
        "stream_url": "https://gw.welland.fpgas.online/live/pi-sw1-p7.m3u8",
        "serial_ws_url": "wss://gw.welland.fpgas.online/ws/board/tt07/serial",
        "api_base": "https://gw.welland.fpgas.online/api/board/tt07",
        "ssh": {"host": "gw.welland.fpgas.online", "port": 10722},
    }


def test_public_entry_not_live(config, by_slug):
    entry = boards.public_entry(by_slug["ttgf"], config)
    assert entry["live"] is False
    assert entry["stream_url"] is None
    assert entry["serial_ws_url"] is None
    assert entry["ssh"] is None
    assert entry["api_base"] == "https://gw.welland.fpgas.online/api/board/ttgf"
    assert entry["links"] == [{"label": "ttgf0p2 chip page", "url": "https://tinytapeout.com/chips/ttgf0p2/"}]
    assert entry["ip_hidden"] is True
    assert "10.21" not in str(entry)  # no private address leaks


def test_http_public_base_gives_ws_urls(by_slug):
    config = make_config(public_base="http://gw.ci.test:8080")
    entry = boards.public_entry(by_slug["tt07"], config)
    assert entry["stream_url"] == "http://gw.ci.test:8080/live/pi-sw1-p7.m3u8"
    assert entry["serial_ws_url"] == "ws://gw.ci.test:8080/ws/board/tt07/serial"
    assert entry["ssh"]["host"] == "gw.ci.test"


def test_duplicate_slug_rejected(config):
    dup = make_config(legacy_boards=config.legacy_boards + (LegacyBoard(port=3),))
    with pytest.raises(ConfigError, match="duplicate board slug"):
        boards.load_boards(dup)


def test_missing_boards_file():
    with pytest.raises(ConfigError, match="cannot read boards file"):
        boards.load_boards(make_config(boards_file="/nonexistent/tt-boards.yaml"))


def test_boards_file_without_tt_boards_key(tmp_path):
    path = tmp_path / "tt-boards.yaml"
    path.write_text("boards: []\n")
    with pytest.raises(ConfigError, match="tt_boards"):
        boards.load_boards(make_config(boards_file=str(path)))


def test_board_entry_validation(tmp_path):
    path = tmp_path / "tt-boards.yaml"
    path.write_text("tt_boards:\n  - {kind: asic}\n")
    with pytest.raises(ConfigError, match="slug"):
        boards.load_boards(make_config(boards_file=str(path)))
    path.write_text('tt_boards:\n  - {slug: x, port: seven}\n')
    with pytest.raises(ConfigError, match="port"):
        boards.load_boards(make_config(boards_file=str(path)))
