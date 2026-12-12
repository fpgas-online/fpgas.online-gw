import hashlib
import os

import pytest

from fpgas_online_gw.config import ConfigError, load_config
from tests.conftest import SHA256, TOKEN


def refused(gateway):
    with pytest.raises(ConfigError) as caught:
        load_config(gateway.gw_yaml)
    message = str(caught.value)
    assert "\n" not in message
    assert str(gateway.gw_yaml) in message
    return message


def test_a_whole_file(gateway):
    config = load_config(gateway.gw_yaml)
    assert config.port == 8090
    assert config.board_network == "10.21"
    assert config.netconsole_dir == gateway.console
    assert config.tokens == {"web": bytes.fromhex(SHA256)}
    assert config.power_tokens == {"web"}
    assert config.state_dir == gateway.state
    assert config.never_switch == frozenset()
    assert config.lease_release is False
    assert config.uploads is None
    assert config.upload_tokens == frozenset()


def test_a_token_that_only_reads(gateway):
    gateway.write(tokens=[{"name": "web", "sha256": SHA256, "rights": ["read"]}])
    config = load_config(gateway.gw_yaml)
    assert list(config.tokens) == ["web"]
    assert config.power_tokens == frozenset()


def test_a_token_that_sends_files(gateway):
    for rights in (["read", "upload"], ["read", "power", "upload"]):
        gateway.write(tokens=[{"name": "web", "sha256": SHA256, "rights": rights}])
        config = load_config(gateway.gw_yaml)
        assert config.upload_tokens == {"web"}
        assert config.power_tokens == ({"web"} if "power" in rights else set())


def test_ports_never_to_switch(gateway):
    gateway.write(never_switch=[[1, 4], [2, 1]])
    assert load_config(gateway.gw_yaml).never_switch == {(1, 4), (2, 1)}


@pytest.mark.parametrize("value", [
    None, {}, 5, [1, 4], [[1]], [[1, 4, 5]], [["1", 4]], [[1, True]], [[1, 0]], [[1, 4.0]], [[1, 4], [1, 4]],
])
def test_a_bad_never_switch(gateway, value):
    gateway.write(never_switch=value)
    assert "'never_switch'" in refused(gateway)


def test_the_lease_release_may_be_missing(gateway):
    for value in (True, False):
        gateway.write(lease_release=value)
        assert load_config(gateway.gw_yaml).lease_release is value
    for value in (None, "yes", 1):
        gateway.write(lease_release=value)
        assert "'lease_release'" in refused(gateway)


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_state_directory_that_may_not_be_written(gateway):
    gateway.state.chmod(0o555)
    try:
        assert "may not be written" in refused(gateway)
    finally:
        gateway.state.chmod(0o755)


def test_a_state_directory_that_is_not_there(gateway):
    gateway.state.rmdir()
    assert "'state_dir'" in refused(gateway)


def test_no_receiver_is_said_with_null(gateway):
    gateway.write(netconsole_dir=None)
    assert load_config(gateway.gw_yaml).netconsole_dir is None


def test_a_missing_file(gateway):
    gateway.gw_yaml.unlink()
    assert "cannot be read" in refused(gateway)


@pytest.mark.parametrize("text", ["tokens: [", "", "- a list", "\x00", "port: 2026-13-45", "? [a]\n: b"])
def test_a_broken_file(gateway, text):
    gateway.gw_yaml.write_text(text)
    refused(gateway)


def test_a_file_that_is_not_text(gateway):
    gateway.gw_yaml.write_bytes(b"port: \xff\xfe")
    refused(gateway)


@pytest.mark.parametrize("key", ["port", "board_network", "netconsole_dir", "state_dir", "never_switch",
                                 "tokens"])
def test_every_key_is_needed(gateway, key):
    del gateway.settings[key]
    gateway.write()
    assert key in refused(gateway)


def test_an_unknown_key(gateway):
    gateway.write(netconsole_dri="/x")
    assert "netconsole_dri" in refused(gateway)


@pytest.mark.parametrize("key, value", [
    ("port", "8090"), ("port", True), ("port", 0), ("port", 65536),
    # unquoted, YAML reads 10.20 as the number 10.2
    ("board_network", 10.21), ("board_network", "10"), ("board_network", "10.21.0"), ("board_network", "10.256"),
    ("board_network", "10.21\n"),
    ("board_network", "10.021"), ("board_network", "example.org"),
    ("netconsole_dir", ""), ("netconsole_dir", "relative/dir"), ("netconsole_dir", 5), ("netconsole_dir", "/\0"),
    ("state_dir", None), ("state_dir", ""), ("state_dir", "relative/dir"), ("state_dir", 5), ("state_dir", "/\0"),
])
def test_a_bad_value(gateway, key, value):
    gateway.write(**{key: value})
    assert key in refused(gateway)


def test_a_console_directory_that_is_not_there(gateway):
    gateway.console.rmdir()
    assert str(gateway.console) in refused(gateway)


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
@pytest.mark.parametrize("closed", ["console", "its parent"])
def test_a_console_directory_closed_to_this_user(gateway, closed):
    directory = gateway.console / "inner"
    directory.mkdir()
    gateway.write(netconsole_dir=str(directory))
    shut = directory if closed == "console" else gateway.console
    shut.chmod(0)
    try:
        assert str(directory) in refused(gateway)
    finally:
        shut.chmod(0o755)


def test_a_console_directory_that_is_a_file(gateway):
    gateway.write(netconsole_dir=str(gateway.gw_yaml))
    assert "is not a directory" in refused(gateway)


@pytest.mark.parametrize("again", ["port: 2", f'tokens: [{{name: "other", sha256: "{"0" * 64}"}}]', '"port": 2'])
def test_a_key_given_twice(gateway, again):
    with open(gateway.gw_yaml, "a") as f:
        f.write(f"{again}\n")
    assert "a key is given twice (line " in refused(gateway)


def test_a_key_given_twice_in_a_token(gateway):
    text = gateway.gw_yaml.read_text()
    gateway.gw_yaml.write_text(text + "  name: other\n")
    assert "a key is given twice" in refused(gateway)


def test_the_sha256_of_nothing(gateway):
    gateway.write(tokens=[entry(sha256=hashlib.sha256(b"").hexdigest())])
    assert "empty text" in refused(gateway)


def entry(**changes):
    return {"name": "web", "sha256": SHA256, "rights": ["read"]} | changes


@pytest.mark.parametrize("tokens", [
    [], None, {"web": SHA256}, ["web"],
    [{"name": "web"}], [{"sha256": SHA256}], [{"name": "web", "sha256": SHA256}],
    [entry(until="2027")],
    [entry(name="")], [entry(name="We b")], [entry(name=5)],
    [entry(sha256=SHA256[:-1])], [entry(sha256=SHA256.upper())], [entry(sha256=5)],
    [entry(), entry(sha256="0" * 64)],
    [entry(), entry(name="other")],
    [entry(rights=None)], [entry(rights=[])], [entry(rights="read")], [entry(rights=["power"])],
    [entry(rights=["upload"])], [entry(rights=["read", "upload", "power"])],
    [entry(rights=["read", "write"])], [entry(rights=["read", "read"])], [entry(rights=[["read"]])],
])
def test_bad_tokens(gateway, tokens):
    gateway.write(tokens=tokens)
    assert "tokens" in refused(gateway)


@pytest.mark.parametrize("tokens", [
    [entry(sha256=TOKEN)], [{"name": "web", TOKEN: "x"}], [entry(name=TOKEN + " ")], [entry(rights=[TOKEN])],
    [TOKEN],
])
def test_a_token_put_in_the_file_by_mistake_is_not_repeated(gateway, tokens):
    gateway.write(tokens=tokens)
    assert TOKEN not in refused(gateway)


def test_broken_yaml_names_the_line_and_repeats_nothing(gateway):
    gateway.gw_yaml.write_text(f"port: 8090\ntokens: *{TOKEN}\n")
    message = refused(gateway)
    assert "line 2" in message
    assert TOKEN not in message
