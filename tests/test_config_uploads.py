"""The group `uploads` of gw.yaml: whatever is wrong in it or in its files stops the service."""

import os

import paramiko
import pytest

from fpgas_online_gw import upload
from fpgas_online_gw.config import load_config
from tests.test_config import refused

KEY, OTHER = paramiko.ECDSAKey.generate(), paramiko.ECDSAKey.generate()
LINE = f"{KEY.get_name()} {KEY.get_base64()}"


@pytest.fixture
def files(gateway, tmp_path):
    """Write the two files and the group; give the directory."""
    KEY.write_private_key_file(str(tmp_path / "key"))
    (tmp_path / "known_hosts").write_text(f"10.21.1.4 {LINE}\n")
    group = {"key": str(tmp_path / "key"), "known_hosts": str(tmp_path / "known_hosts"), "max_bytes": 1000}
    gateway.write(uploads=group)
    return tmp_path


def test_the_group(gateway, files):
    uploads = load_config(gateway.gw_yaml).uploads
    assert uploads.key == KEY
    assert uploads.max_bytes == 1000
    assert uploads.keys_of("10.21.1.4") == [KEY]
    assert uploads.keys_of("10.21.1.44") == []


@pytest.mark.parametrize("value", [None, [], "x", {}, {"key": "/x"}])
def test_a_group_that_is_not_whole(gateway, files, value):
    gateway.write(uploads=value)
    assert "must have the keys key, known_hosts and max_bytes" in refused(gateway)


@pytest.mark.parametrize("key, value", [
    ("key", None), ("key", "relative"), ("key", "/\0"), ("known_hosts", None), ("known_hosts", "relative"),
    ("max_bytes", 0), ("max_bytes", "1000"), ("max_bytes", True), ("max_bytes", 2**30 + 1), ("more", 1),
])
def test_a_bad_value(gateway, files, key, value):
    gateway.write(uploads=gateway.settings["uploads"] | {key: value})
    assert "'uploads'" in refused(gateway)


@pytest.mark.parametrize("name", ["key", "known_hosts"])
def test_a_file_that_is_missing(gateway, files, name):
    (files / name).unlink()
    assert f"{files / name}: cannot be read" in refused(gateway)


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
@pytest.mark.parametrize("name", ["key", "known_hosts"])
def test_a_file_that_is_closed_to_this_user(gateway, files, name):
    (files / name).chmod(0)
    assert f"{files / name}: cannot be read" in refused(gateway)


def test_a_key_that_everybody_may_read(gateway, files):
    (files / "key").chmod(0o640)
    load_config(gateway.gw_yaml)
    (files / "key").chmod(0o644)
    assert "every user of this machine" in refused(gateway)


@pytest.mark.parametrize("content", ["", "a secret that is no key", LINE])
def test_a_key_that_is_none(gateway, files, content):
    (files / "key").write_text(content)
    message = refused(gateway)
    assert "not a private ssh key" in message
    assert "secret" not in message


def test_a_key_with_a_passphrase(gateway, files):
    (files / "key").unlink()
    KEY.write_private_key_file(str(files / "key"), password="a passphrase")
    assert "without a passphrase" in refused(gateway)


@pytest.mark.parametrize("line", [
    "10.21.1.4", "10.21.1.4 ssh-ed25519", "10.21.1.4 ssh-ed25519 AAAA", "10.21.1.4 ssh-ed25519 !", LINE,
    f"10.21.1.4 ssh-unknown {KEY.get_base64()}", f"10.21.1.4 ssh-rsa {KEY.get_base64()}",
    # what paramiko would pass over, or never match
    f"@revoked 10.21.1.4 {LINE}", f"@cert-authority * {LINE}", f"|1|aaaa|bbbb {LINE}", f"[10.21.1.4]:22 {LINE}",
    f"*,!10.21.1.4 {LINE}", f"10.21.1.4, {LINE}",
    # no board has such an address
    f"pi4.example {LINE}", f"pi4.example,10.21.1.4 {LINE}", f"10.21.0.0/16 {LINE}", f"192.168.*.* {LINE}",
    f"10.21.1. {LINE}", f"10.21.1.04 {LINE}", f"10.21.0.1 {LINE}", f"10.21.1.4,10.21.1.04 {LINE}",
    f"10.21.20.1 {LINE}", f"10.21.1.100 {LINE}", f"10.21.1 {LINE}", f"fe80::1 {LINE}",
])
def test_a_line_of_the_known_hosts_that_is_wrong(gateway, files, line):
    (files / "known_hosts").write_text(f"# the boards\n\n10.21.1.5 {LINE}\n{line}\n")
    assert "known_hosts: line 4 " in refused(gateway)


@pytest.mark.parametrize("content", ["", "\n", f"# 10.21.1.4 {LINE}\n"])
def test_known_hosts_without_a_key(gateway, files, content):
    (files / "known_hosts").write_text(content)
    assert "has no host key" in refused(gateway)


@pytest.mark.parametrize("pattern", ["*", "10.*", "10.21.*", "10.21.?.?", "10.2?.19.99", "1?.21.*.4"])
def test_patterns_that_boards_match(gateway, files, pattern):
    (files / "known_hosts").write_text(f"{pattern} {LINE}\n")
    assert load_config(gateway.gw_yaml).uploads.host_keys == ((pattern, KEY),)


def test_a_byte_order_mark_is_passed_over(gateway, files):
    (files / "known_hosts").write_text(f"10.21.1.4 {LINE}\n", encoding="utf-8-sig")
    assert load_config(gateway.gw_yaml).uploads.keys_of("10.21.1.4") == [KEY]


def test_a_broken_certificate_beside_the_key(gateway, files):
    (files / "key-cert.pub").write_text("no certificate")
    assert f"{files / 'key'}-cert.pub" in refused(gateway)


def test_known_hosts_that_are_not_text(gateway, files):
    (files / "known_hosts").write_bytes(b"\xff\xfe\n")
    assert "is not text" in refused(gateway)


def test_which_lines_are_a_boards(files):
    (files / "known_hosts").write_text(f"10.21.1.*,10.21.2.1 {LINE} a comment\n"
                                       f"10.21.1.? {OTHER.get_name()} {OTHER.get_base64()}\n")
    settings = upload.Settings(KEY, upload.read_known_hosts(files / "known_hosts", "10.21"), 1)
    assert settings.keys_of("10.21.1.4") == [KEY, OTHER]
    assert settings.keys_of("10.21.1.40") == [KEY]
    assert settings.keys_of("10.21.2.1") == [KEY]
    assert settings.keys_of("10.21.2.2") == []
