"""gw.yaml, the gateway's configuration file. Every key is needed, and no other is accepted.

The switches are not in it: the poe package reads them from the file FPGAS_SWITCHES_CONFIG names (see ports.py).
A value of `tokens` is never repeated in a message: someone may have put a token there by mistake."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from fpgas_online_gw.console import directory_fault
from fpgas_online_gw.errors import ConfigError

KEYS = {"port", "board_network", "netconsole_dir", "tokens"}
TOKEN_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OF_NOTHING = hashlib.sha256(b"").hexdigest()
_TWO_NUMBERS = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})")


@dataclass(frozen=True)
class Config:
    port: int  # the TCP port on 127.0.0.1
    board_network: str  # the first two numbers of every board's address
    netconsole_dir: Path | None  # None: the gateway has no netconsole receiver
    tokens: dict[str, bytes]  # {name: SHA-256}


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


def _netconsole_dir(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        raise ConfigError("'netconsole_dir' must be an absolute path, or null when there is no netconsole receiver")
    if fault := directory_fault(value):
        raise ConfigError(f"'netconsole_dir': {fault}")
    return Path(value)


def _tokens(value):
    if not isinstance(value, list) or not value:
        raise ConfigError("'tokens' must be a list of at least one {name, sha256}")
    tokens = {}
    for number, entry in enumerate(value, 1):
        if not isinstance(entry, dict) or set(entry) != {"name", "sha256"}:
            raise ConfigError(f"'tokens' entry {number} must have the keys name and sha256, and no other")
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
        tokens[name] = bytes.fromhex(digest)
    return tokens


def load_config(path):
    """The Config in the file `path`, or ConfigError naming the file and what is wrong."""
    try:
        data = _read(path)
        if not isinstance(data, dict):
            raise ConfigError("must be a list of 'key: value' lines")
        if unknown := sorted(repr(key) for key in data.keys() - KEYS):
            raise ConfigError(f"unknown key: {', '.join(unknown)}")
        if missing := sorted(KEYS - data.keys()):
            raise ConfigError(f"missing key: {', '.join(missing)}")
        return Config(port=_port(data["port"]), board_network=_board_network(data["board_network"]),
                      netconsole_dir=_netconsole_dir(data["netconsole_dir"]), tokens=_tokens(data["tokens"]))
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from None
