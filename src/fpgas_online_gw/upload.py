"""Sending a visitor's file to the board on a port, over ssh, as it arrives.

The file is written under a name of the service's own, its size is checked on the board, and only then it is given its
real name. So a name that the visitor can see holds a whole file or what was there before.

The steps at the board run in a thread of the upload's own, because paramiko waits without a limit in places. Every
limit is outside that thread. A step that takes too long is ended by cutting the connection."""

import base64
import fnmatch
import logging
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import paramiko

from fpgas_online_gw.errors import ConfigError, UploadError

log = logging.getLogger(__name__)
# paramiko logs each login, and several lines with a traceback for a board that is off. What matters of that is in this
# service's own lines.
logging.getLogger("paramiko").setLevel(logging.CRITICAL)

USER = "pi"
PORT = 22
DIRECTORY = "Uploads"  # in USER's home directory; fpgas.online-infra makes it

# The caller's nginx gives up after 60 seconds, and its error page says nothing of the board. So every end, the removal
# of what was written included, comes before that: WHOLE_WAIT + REMOVE_WAIT + CLOSE_WAIT.
STEP_WAIT = 10  # seconds for connecting and logging in; for each later step at the board; for more of the body
WHOLE_WAIT = 45
REMOVE_WAIT = 5
CLOSE_WAIT = 1

MOST_UPLOADS = 4  # at once, over all ports
MOST_NAME = 200  # bytes in UTF-8
PIECE = 32768  # bytes in one write, the most that paramiko puts in one; the board confirms each
# The most that a board may send in one upload. It confirms a piece with about 100 bytes, so this is far more than any
# upload needs. Without it a board, where a visitor may be root, could fill this machine's memory.
MOST_FROM_BOARD = 16 * 1024 * 1024


@dataclass(frozen=True)
class Settings:
    """The group `uploads` of gw.yaml, with its files read."""

    key: paramiko.PKey
    host_keys: tuple[tuple[str, paramiko.PKey], ...]  # (an address, in which * and ? may stand; its ssh host key)
    max_bytes: int

    def keys_of(self, address):
        return [key for pattern, key in self.host_keys if fnmatch.fnmatchcase(address, pattern)]


def read_key(path):
    """The private ssh key in the file `path`, or ConfigError. Nothing of the file is repeated."""
    try:
        if stat.S_IMODE(os.stat(path).st_mode) & stat.S_IRWXO:
            raise ConfigError(f"{path}: every user of this machine may use this private key; take their rights away")
        return paramiko.PKey.from_path(path)
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc.strerror}") from None
    except ConfigError:
        raise
    except Exception:  # what paramiko and cryptography raise for a file that is no key is not one family
        raise ConfigError(f"{path}: is not a private ssh key without a passphrase") from None


def read_known_hosts(path):
    """Settings.host_keys from a known_hosts file, or ConfigError. A line that would never match is an error: without
    it, its board would refuse every file and nobody would know why."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc.strerror}") from None
    except ValueError:
        raise ConfigError(f"{path}: is not text") from None
    found = []
    for number, line in enumerate(lines, 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if not re.fullmatch(r"[^@|!\[\],]+(,[^@|!\[\],]+)*", fields[0]):
            raise ConfigError(f"{path}: line {number} must begin with addresses, in which * and ? may stand; a marker, "
                              "a hashed name, a '!' and a port are not supported")
        try:
            kind, data = fields[1:3]
            key = paramiko.PKey.from_type_string(kind, base64.b64decode(data, validate=True))
        except Exception:  # as in read_key
            raise ConfigError(f"{path}: line {number} has no host key of a kind that this service knows") from None
        found += [(pattern, key) for pattern in fields[0].split(",")]
    if not found:
        raise ConfigError(f"{path}: has no host key, so no board could be given a file")
    return tuple(found)


def check_name(name):
    """UploadError unless `name` can be a file's name in DIRECTORY, and nothing else."""
    if not name:
        why = "it is empty"
    elif name.startswith("."):
        why = "it starts with a dot"
    elif "/" in name:
        why = "it has a '/'"
    elif any(unicodedata.category(c) == "Cc" for c in name):
        why = "it has a control character"
    elif "�" in name:  # what the HTTP server puts for bytes that are not UTF-8: the file would get another name
        why = "it is not UTF-8"
    elif len(name.encode()) > MOST_NAME:
        why = f"it has more than {MOST_NAME} bytes"
    else:
        return
    raise UploadError(400, "refused", f"this cannot be the file's name: {why}")
