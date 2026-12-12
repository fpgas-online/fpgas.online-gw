"""gw.yaml, the gateway's configuration file. Every key but `lease_release` is needed, and no other is accepted.

The switches are not in it: the poe package reads them from the file FPGAS_SWITCHES_CONFIG names (see ports.py).
A value of `tokens` is never repeated in a message: someone may have put a token there by mistake."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from fpgas_online_gw.console import directory_fault
from fpgas_online_gw.errors import ConfigError

KEYS = {"port", "board_network", "netconsole_dir", "state_dir", "never_switch", "tokens"}
MAY_BE_MISSING = {"lease_release"}
RIGHTS = (["read"], ["read", "power"])
TOKEN_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OF_NOTHING = hashlib.sha256(b"").hexdigest()
_TWO_NUMBERS = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})")


@dataclass(frozen=True)
class Config:
    port: int  # the TCP port on 127.0.0.1
    board_network: str  # the first two numbers of every board's address
    netconsole_dir: Path | None  # None: the gateway has no netconsole receiver
    state_dir: Path  # where the service notes the ports it must switch on after a restart
    never_switch: frozenset[tuple[int, int]]  # (switch, port): the service refuses to switch these
    lease_release: bool  # whether a port's DHCP leases are released when it was switched off
    tokens: dict[str, bytes]  # {name: SHA-256}
    power_tokens: frozenset[str]  # the names of those that may switch ports; every token may read


class _Loader(yaml.SafeLoader):
    """Refuses a key given twice; YAML's own loader takes the last one and says nothing."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise ConfigError(f"a key is given twice (line {key_node.start_mark.line + 1})")
            seen.add(key)
        return mapping


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.load(f, _Loader)
    except yaml.MarkedYAMLError as exc:
        where = f" (line {exc.problem_mark.line + 1})" if exc.problem_mark else ""
        raise ConfigError(f"not valid YAML{where}") from None
    except (yaml.YAMLError, ValueError):  # ValueError: not text, or a date that is none
        raise ConfigError("not valid YAML: it holds bytes that are not text, or a value that cannot be") from None
    except OSError as exc:
        raise ConfigError(f"cannot be read: {exc.strerror}") from None


def _port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ConfigError("'port' must be a whole number from 1 to 65535")
    return value


def _board_network(value):
    match = _TWO_NUMBERS.fullmatch(value) if isinstance(value, str) else None
    # no leading zero: some programs read 010 as 8
    if not match or any(int(n) > 255 or str(int(n)) != n for n in match.groups()):
        raise ConfigError("'board_network' must be the first two numbers of the boards' addresses, in quotes, as "
                          "\"10.21\"")
    return value


def _is_absolute(value):
    return isinstance(value, str) and value.startswith("/") and "\0" not in value


def _netconsole_dir(value):
    if value is None:
        return None
    if not _is_absolute(value):
        raise ConfigError("'netconsole_dir' must be an absolute path, or null when there is no netconsole receiver")
    if fault := directory_fault(value):
        raise ConfigError(f"'netconsole_dir': {fault}")
    return Path(value)


def _state_dir(value):
    if not _is_absolute(value):
        raise ConfigError("'state_dir' must be an absolute path")
    if fault := directory_fault(value):
        raise ConfigError(f"'state_dir': {fault}")
    if not os.access(value, os.W_OK):
        raise ConfigError(f"'state_dir': {value} may not be written by this service's user")
    return Path(value)


def _never_switch(value):
    # whether each is an access port is checked in ports.check: that needs the switches file
    if not isinstance(value, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and all(type(n) is int and n >= 1 for n in pair)
            for pair in value):
        raise ConfigError("'never_switch' must be a list of [switch, port], two whole numbers, or [] for none")
    if len({tuple(pair) for pair in value}) != len(value):
        raise ConfigError("'never_switch' has the same port twice")
    return frozenset(tuple(pair) for pair in value)


def _lease_release(value):
    if type(value) is not bool:
        raise ConfigError("'lease_release' must be true or false")
    return value


def _tokens(value):
    """(Config.tokens, Config.power_tokens)"""
    if not isinstance(value, list) or not value:
        raise ConfigError("'tokens' must be a list of at least one {name, sha256, rights}")
    tokens, power = {}, set()
    for number, entry in enumerate(value, 1):
        if not isinstance(entry, dict) or set(entry) != {"name", "sha256", "rights"}:
            raise ConfigError(f"'tokens' entry {number} must have the keys name, sha256 and rights, and no other")
        name, digest = entry["name"], entry["sha256"]
        if not isinstance(name, str) or not TOKEN_NAME.fullmatch(name):
            raise ConfigError(f"'tokens' entry {number}: the name must be small letters, digits and '-'")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ConfigError(f"'tokens' entry {number}: sha256 must be 64 small hexadecimal digits")
        if digest == _OF_NOTHING:
            raise ConfigError(f"'tokens' entry {number}: sha256 is that of an empty text: there was no token "
                              "when it was made")
        if name in tokens or bytes.fromhex(digest) in tokens.values():
            raise ConfigError(f"'tokens' entry {number} has the name or the sha256 of an earlier one")
        if entry["rights"] not in RIGHTS:
            raise ConfigError(f"'tokens' entry {number}: rights must be [read] or [read, power]")
        tokens[name] = bytes.fromhex(digest)
        if "power" in entry["rights"]:
            power.add(name)
    return tokens, frozenset(power)


def load_config(path):
    """The Config in the file `path`, or ConfigError naming the file and what is wrong."""
    try:
        data = _read(path)
        if not isinstance(data, dict):
            raise ConfigError("must be a list of 'key: value' lines")
        if unknown := sorted(repr(key) for key in data.keys() - KEYS - MAY_BE_MISSING):
            raise ConfigError(f"unknown key: {', '.join(unknown)}")
        if missing := sorted(KEYS - data.keys()):
            raise ConfigError(f"missing key: {', '.join(missing)}")
        tokens, power_tokens = _tokens(data["tokens"])
        return Config(port=_port(data["port"]), board_network=_board_network(data["board_network"]),
                      netconsole_dir=_netconsole_dir(data["netconsole_dir"]), state_dir=_state_dir(data["state_dir"]),
                      never_switch=_never_switch(data["never_switch"]),
                      lease_release=_lease_release(data.get("lease_release", False)),
                      tokens=tokens, power_tokens=power_tokens)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from None
