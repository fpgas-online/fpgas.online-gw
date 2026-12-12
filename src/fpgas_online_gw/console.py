"""The kernel console lines of a board, as the gateway's netconsole receiver stored them.

The receiver (fpgas.online-infra's netconsole role) appends each line to `<netconsole_dir>/<sender's address>.log` as
`<receive time, ISO 8601 with its offset> <the kernel's text>`. logrotate renames that file to `.log.1` and compresses
it at the turn after (`.log.2.gz`). An address belongs to a port, so the lines may be of an earlier computer on it: the
site, which knows when each one started, chooses by the times.

Three cases are kept apart: no receiver on this gateway, no line from this address, and lines that cannot be read.
"""

import os
from dataclasses import dataclass
from datetime import datetime

from fpgas_online_gw.errors import GatewayError

# The most that is read of an address's files for one answer.
READ_BYTES = 1024 * 1024


class ConsoleError(GatewayError):
    """The stored lines cannot be read."""


@dataclass(frozen=True)
class Console:
    state: str  # "not_set_up", "nothing_received" or "received"
    lines: list | None  # [{"received", "text"}], oldest first; None: not set up
    older: bool  # the gateway holds lines older than these


def _parse(row, path, number):
    stamp, space, text = row.partition(" ")
    try:
        received = datetime.fromisoformat(stamp)
    except ValueError:
        received = None
    if not space or received is None or received.tzinfo is None:
        raise ConsoleError(f"{path}, line {number} from the end is not '<time with offset> <text>': {row[:80]!r}")
    return {"received": stamp, "text": text}


def _tail(path, most):
    """(the last rows within `most` bytes, newest first; whether the file holds more before them; the file's identity),
    or None for no such file."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            start = max(0, size - most)
            f.seek(start)
            data = f.read()
            identity = os.fstat(f.fileno()).st_ino
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConsoleError(f"{path} cannot be read: {exc.strerror}") from None
    rows = data.decode("utf-8", errors="replace").split("\n")
    rows.pop()  # what follows the last line end: nothing, or a line still being written
    if start:
        rows = rows[1:]  # the first one is cut
    return rows[::-1], start > 0, identity


def newest(directory, address, count):
    """The newest `count` lines from `address`, as a Console; ConsoleError when they cannot be read."""
    if directory is None:
        return Console("not_set_up", None, False)
    if not directory.is_dir():
        raise ConsoleError(f"{directory} is missing or is not a directory")
    log = directory / f"{address}.log"
    found, older, left, read = [], False, READ_BYTES, None
    for path in (log, directory / f"{address}.log.1"):
        tail = _tail(path, left)
        if tail is None:
            continue
        rows, more, identity = tail
        if identity == read:  # renamed since it was read as .log
            continue
        read = identity
        found += [(row, path, number) for number, row in enumerate(rows, 1)]
        left -= sum(len(row.encode()) + 1 for row in rows)
        if more:
            older = True
            break
    else:
        older = (directory / f"{address}.log.2.gz").exists()
    older = older or len(found) > count
    lines = [_parse(*row) for row in reversed(found[:count])]
    return Console("received" if lines or older else "nothing_received", lines, older)
