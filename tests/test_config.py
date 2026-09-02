from pathlib import Path

import pytest

from fpgas_online_gw.config import ConfigError, load_config, load_secrets

DATA_DIR = Path(__file__).parent / "data"

FULL = """
site: {id: welland, name: "Welland", location: "Welland, South Australia", timezone: "Australia/Adelaide"}
public_base: https://gw.welland.fpgas.online
pi_network: "10.21"
boards_file: /etc/fpgas-online/tt-boards.yaml
legacy_boards:
  - {port: 3, model: "Arty A7-35T", loc: "shelf 2"}
daemon_port: 8765
redis_url: redis://127.0.0.1:6379/0
poe:
  switches:
    - {index: 1, model: gsm7252ps, mgmt_host: "10.1.5.23", poe_oid: "1.3.6.1.2.1.105.1.1.1.3.1"}
    - {index: 2, model: s3300, mgmt_host: "10.1.5.11", poe_oid: "1.3.6.1.2.1.105.1.1.1.3.1"}
"""

MINIMAL = """
site: {id: welland, name: "Welland"}
public_base: https://gw.welland.fpgas.online/
boards_file: /etc/fpgas-online/tt-boards.yaml
"""


def write(tmp_path, text, name="gw.yaml"):
    path = tmp_path / name
    path.write_text(text)
    return str(path)


def test_load_full_config(tmp_path):
    cfg = load_config(write(tmp_path, FULL))
    assert cfg.site.id == "welland"
    assert cfg.site.name == "Welland"
    assert cfg.site.timezone == "Australia/Adelaide"
    assert cfg.public_base == "https://gw.welland.fpgas.online"
    assert cfg.pi_network == "10.21"
    assert cfg.daemon_port == 8765
    assert len(cfg.legacy_boards) == 1
    assert cfg.legacy_boards[0].port == 3
    assert cfg.legacy_boards[0].model == "Arty A7-35T"
    assert [sw.index for sw in cfg.poe_switches] == [1, 2]
    assert cfg.poe_switch(2).mgmt_host == "10.1.5.11"
    assert cfg.poe_switch(9) is None


def test_defaults_and_trailing_slash(tmp_path):
    cfg = load_config(write(tmp_path, MINIMAL))
    assert cfg.public_base == "https://gw.welland.fpgas.online"  # slash stripped
    assert cfg.pi_network == "10.21"
    assert cfg.daemon_port == 8765
    assert cfg.redis_url == "redis://127.0.0.1:6379/0"
    assert cfg.legacy_boards == ()
    assert cfg.poe_switches == ()


@pytest.mark.parametrize(
    "mangle,needle",
    [
        (lambda t: t.replace('id: welland, ', ""), "id"),
        (lambda t: t.replace("public_base: https://gw.welland.fpgas.online/\n", ""), "public_base"),
        (lambda t: t.replace("https://gw.welland.fpgas.online/", "gw.welland.fpgas.online"), "public_base"),
        (lambda t: t.replace("boards_file: /etc/fpgas-online/tt-boards.yaml\n", ""), "boards_file"),
        (lambda t: t + 'pi_network: "10.21.0"\n', "pi_network"),
        (lambda t: t + "daemon_port: eight\n", "daemon_port"),
        (lambda t: t + "legacy_boards: [{model: no-port}]\n", "port"),
        (lambda t: t + "poe: {switches: [{index: 1, model: s3300}]}\n", "mgmt_host"),
        (lambda t: t + "poe: {switches: nope}\n", "switches"),
    ],
)
def test_invalid_config_raises(tmp_path, mangle, needle):
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, mangle(MINIMAL)))
    assert needle in str(exc.value)


def test_duplicate_poe_switch_index(tmp_path):
    text = MINIMAL + (
        "poe:\n  switches:\n"
        '    - {index: 1, model: a, mgmt_host: h, poe_oid: "1.2.3"}\n'
        '    - {index: 1, model: b, mgmt_host: h, poe_oid: "1.2.3"}\n'
    )
    with pytest.raises(ConfigError, match="duplicate switch index"):
        load_config(write(tmp_path, text))


def test_missing_file():
    with pytest.raises(ConfigError, match="cannot read"):
        load_config("/nonexistent/gw.yaml")


def test_non_mapping_top_level(tmp_path):
    with pytest.raises(ConfigError, match="mapping"):
        load_config(write(tmp_path, "- just\n- a list\n"))


def test_example_files_load():
    """The README's example config files must stay valid."""
    cfg = load_config(str(DATA_DIR / "gw.yaml"))
    assert cfg.site.id == "welland"
    assert [sw.index for sw in cfg.poe_switches] == [1, 2]
    secrets = load_secrets(str(DATA_DIR / "gw-secrets.yaml"))
    assert secrets.tokens == {"web": "dev-only-token"}
    assert secrets.poe_communities == {1: "dev-community-1", 2: "dev-community-2"}


def test_load_secrets(tmp_path):
    path = write(
        tmp_path,
        "tokens:\n"
        "  - {name: web, token: web-token}\n"
        "  - {name: all, token: all-token}\n"
        "poe_communities: {1: comm1, 2: comm2}\n"
        "pi_password_b64: cGFzcw==\n",
        name="gw-secrets.yaml",
    )
    secrets = load_secrets(path)
    assert secrets.tokens == {"web": "web-token", "all": "all-token"}
    assert secrets.poe_communities == {1: "comm1", 2: "comm2"}
    assert secrets.pi_password_b64 == "cGFzcw=="


def test_load_secrets_defaults(tmp_path):
    secrets = load_secrets(write(tmp_path, "{}\n", name="gw-secrets.yaml"))
    assert secrets.tokens == {}
    assert secrets.poe_communities == {}
    assert secrets.pi_password_b64 is None


@pytest.mark.parametrize(
    "text,needle",
    [
        ("tokens: {web: t}\n", "tokens"),
        ("tokens: [{name: web}]\n", "token"),
        ("tokens: [{name: web, token: t}, {name: web, token: u}]\n", "duplicate"),
        ("poe_communities: {sw1: comm}\n", "switch index"),
        ("poe_communities: {1: 42}\n", "non-empty string"),
        ("pi_password_b64: [1]\n", "pi_password_b64"),
    ],
)
def test_invalid_secrets_raises(tmp_path, text, needle):
    with pytest.raises(ConfigError) as exc:
        load_secrets(write(tmp_path, text, name="gw-secrets.yaml"))
    assert needle in str(exc.value)
