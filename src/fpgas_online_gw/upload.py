"""Sending a visitor's file to the board on a port, over ssh, as it arrives.

The file is written under a name of the service's own, its size is checked on the board, and only then it is given its
real name. So a name that the visitor can see holds a whole file or what was there before.

The steps at the board run in a thread of the upload's own, because paramiko waits without a limit in places. Every
limit is outside that thread. A step that takes too long is ended by cutting the connection."""

import asyncio
import base64
import errno
import fnmatch
import logging
import os
import re
import secrets
import socket
import stat
import time
import traceback
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import paramiko
from starlette.requests import ClientDisconnect

from fpgas_online_gw import ports
from fpgas_online_gw.errors import BusyError, ConfigError, UploadError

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
# The most bytes that a board may send: the first for the login and all else, the second more for each piece that was
# written, which it confirms with about 100. Without this a board, where a visitor may be root, could fill this
# machine's memory, and keep it busy.
MOST_FROM_BOARD = 1024 * 1024
MOST_FOR_A_PIECE = 512
MOST_SAID = 200  # characters of what a board says, in an answer or the log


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
        certificate = f"{path}-cert.pub"  # paramiko reads it by itself, as ssh does
        beside = f", or the certificate beside it, {certificate}, is wrong" if os.path.exists(certificate) else ""
        raise ConfigError(f"{path}: is not a private ssh key without a passphrase{beside}") from None


def read_known_hosts(path, board_network):
    """Settings.host_keys from a known_hosts file, or ConfigError. An address that no board can have is an error: the
    upload to the board that was meant would be refused, long after the mistake."""
    boards = [f"{board_network}.{switch}.{port}" for switch in range(1, ports.MOST_SWITCHES + 1)
              for port in range(1, ports.MOST_PORTS + 1)]
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()  # sig: without a byte order mark
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc.strerror}") from None
    except ValueError:
        raise ConfigError(f"{path}: is not text") from None
    found = []
    for number, line in enumerate(lines, 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        patterns = fields[0].split(",")
        if not all(re.fullmatch(r"[0-9.*?]+", pattern) and fnmatch.filter(boards, pattern) for pattern in patterns):
            raise ConfigError(f"{path}: line {number} must begin with addresses of boards, {board_network}.<switch>."
                              "<port>, in which * and ? may stand. A host name, another network, a marker, a hashed "
                              "name, a '!' and a port are errors")
        try:
            kind, data = fields[1:3]
            key = paramiko.PKey.from_type_string(kind, base64.b64decode(data, validate=True))
        except Exception:  # as in read_key
            raise ConfigError(f"{path}: line {number} has no host key of a kind that this service knows") from None
        found += [(pattern, key) for pattern in patterns]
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
    elif "\N{REPLACEMENT CHARACTER}" in name:  # the HTTP server puts it for bytes that are not UTF-8
        why = "it is not UTF-8"
    elif len(name.encode()) > MOST_NAME:
        why = f"it has more than {MOST_NAME} bytes"
    else:
        return
    raise UploadError(400, "refused", f"this cannot be the file's name: {why}")


class _LimitedSocket(socket.socket):
    """Ends the connection when the board has sent more than any upload needs, or the upload has ended."""

    received = 0
    allowed = 0  # bytes besides MOST_FROM_BOARD
    ended = False

    def recv(self, *args):
        if self.ended:  # what has arrived already is not worked off any more
            return b""
        data = super().recv(*args)
        self.received += len(data)
        if self.received > MOST_FROM_BOARD + self.allowed:
            # with an errno: paramiko's reading thread takes one for granted, and dies without a word when it is missing
            raise OSError(errno.EMSGSIZE, f"the board sent more than {MOST_FROM_BOARD + self.allowed} bytes")
        return data


class _EndingChannel:
    """The channel of the sftp session, which gives nothing more once the upload has ended. Else paramiko would go on
    until it has been through all that the board has sent, message by message."""

    def __init__(self, channel, connection):
        self._channel = channel
        self._connection = connection

    def recv(self, size):
        return b"" if self._connection.ended else self._channel.recv(size)

    def __getattr__(self, name):
        return getattr(self._channel, name)


class _Link:
    """The ssh connection to one board. Its methods may wait for the board without a limit: each is run in the upload's
    thread, through _at_board, but for cut(), which makes whatever waits fail."""

    def __init__(self, board, settings):
        self._board = board
        self._key = settings.key
        self._host_keys = settings.keys_of(board.address)
        self._transport = self._sftp = self._file = None
        # No visitor's name starts with a dot, and no two uploads have the same one. So what an old connection still
        # writes on a board that comes back late never gets into another upload's file. Its rename: see Uploads._store.
        self.temporary = f"{DIRECTORY}/.fpgas-gw-{secrets.token_hex(8)}"
        self._socket = _LimitedSocket(socket.AF_INET, socket.SOCK_STREAM)
        # Without this the system holds back the small last part of each piece until the board has confirmed the rest,
        # which takes 40 ms: 64 MiB would need more than WHOLE_WAIT.
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def connect(self):
        """Log in. The board must show one of its pinned host keys before anything else happens."""
        if not self._host_keys:
            raise UploadError(502, "host-key", "the gateway has no ssh host key for the board on this port, so it does "
                                               "not log in")
        try:
            # out through the port's own interface or not at all, as a ping (see reach.answers)
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self._board.interface.encode())
        except OSError as exc:
            raise UploadError(500, "gateway", f"the gateway cannot use its interface {self._board.interface}: "
                                              f"{exc.strerror}") from None
        self._socket.settimeout(STEP_WAIT)
        self._socket.connect((self._board.address, PORT))
        transport = self._transport = paramiko.Transport(self._socket)
        # a board has host keys of several kinds, and shows one: ask for a pinned kind first
        security, pinned = transport.get_security_options(), {key.get_name() for key in self._host_keys}
        security.key_types = sorted(security.key_types, key=lambda kind: _key_kind(kind) not in pinned)
        transport.start_client()
        shown = transport.get_remote_server_key()
        if shown not in self._host_keys:
            raise UploadError(502, "host-key", "the board showed an ssh host key that is not the one the gateway has "
                                               f"for it ({shown.fingerprint}), so the gateway did not log in")
        try:
            transport.auth_publickey(USER, self._key)
        except paramiko.AuthenticationException:
            # paramiko has the same exception for a connection that ended before the board had decided
            if not transport.is_active():
                raise
        if not transport.is_authenticated():
            raise UploadError(502, "login", "the board answered, but refused the gateway's ssh key")

    def open(self):
        channel = self._transport.open_session()
        channel.invoke_subsystem("sftp")
        self._sftp = paramiko.SFTPClient(_EndingChannel(channel, self._socket))

    def settle(self, name):
        """Remove `name`. It ends well also when the board refuses."""
        try:
            self._sftp.remove(name)
        except OSError:
            if self._sftp.get_channel().closed:  # no answer of the board's
                raise
            # most are not there: the board has restarted since

    def create(self):
        self._file = self._sftp.open(self.temporary, "wbx")  # x: a new file, never one that is there

    def write(self, piece):
        self._socket.allowed += MOST_FOR_A_PIECE
        self._file.write(piece)  # it returns when the board has confirmed it

    def size(self):
        self._file.close()
        return self._sftp.stat(self.temporary).st_size

    def rename(self, name):
        self._sftp.posix_rename(self.temporary, f"{DIRECTORY}/{name}")  # in one step, also over a file that is there

    def remove(self):
        """Whether there was one to remove."""
        try:
            self._sftp.remove(self.temporary)
        except FileNotFoundError:
            return False
        return True

    def cut(self):
        self._socket.ended = True
        try:
            self._socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # it was not connected, or is not any more
        # paramiko's reading thread sees that, and tells all who wait. If it has died, nobody else does.
        if self._transport and not self._transport.is_alive():
            self._transport.close()

    def close(self):
        if self._transport:
            self._transport.close()
        self._socket.close()


def _key_kind(algorithm):
    """The kind of key that a signature algorithm of ssh is for: an RSA key has three."""
    return "ssh-rsa" if algorithm.startswith("rsa-sha2-") else algorithm


class _StepFailed(Exception):
    """A step at the board failed. The message is one short line, whatever the board put in it."""


def _at_board(step, *args):
    """Run a method of a _Link, in the upload's thread. What fails at the board can carry a text of the board's, as long
    as it likes. That text is cut here and goes no further: not into the event loop, an answer or the log."""
    try:
        return step(*args)
    except UploadError:
        raise
    except Exception as exc:  # what a board's bytes can make paramiko raise is not one family
        said = ports.without_community(str(exc)[:5 * MOST_SAID])[:MOST_SAID] or type(exc).__name__
        if not isinstance(exc, (paramiko.SSHException, OSError, EOFError)):
            log.error("an upload failed in a way that is not foreseen: %s: %s\n%s", type(exc).__name__, said,
                      "".join(traceback.format_tb(exc.__traceback__)))
    raise _StepFailed(said)  # out here, so that it does not hold the other one


class Uploads:
    """One per process, used in the event loop's thread alone."""

    def __init__(self, settings):
        self._settings = settings
        self._under_way = set()  # (switch, port)
        # {(switch, port): the service's own name for a part that may be left on its board}. One is enough: an upload
        # begins a part only when the one before is settled.
        self._left = {}

    async def store(self, board, name, declared, parts, gone, notes):
        """Write `parts`, an asynchronous iterator of bytes, to DIRECTORY/`name` on the board of a ports.BoardPort.
        `declared`: how many bytes the caller said there are, or None. `gone`: an asynchronous function that says
        whether the caller has hung up. notes["bytes"] is how many bytes the board has confirmed. Returns the time at
        which the file had its name; UploadError or BusyError when it did not get there."""
        if declared is not None and declared > self._settings.max_bytes:
            raise self._too_large()
        key = (board.switch, board.port)
        if key in self._under_way:
            raise UploadError(409, "under-way", f"switch {board.switch} port {board.port} is being sent another file "
                                                "now; try again when that has ended")
        if len(self._under_way) >= MOST_UPLOADS:
            raise BusyError(f"{MOST_UPLOADS} uploads are running already; try again in a few seconds")
        upload = _Upload(_Link(board, self._settings), notes)
        self._under_way.add(key)
        try:
            return await self._store(upload, key, name, declared, parts, gone)
        except UploadError as exc:
            undone = await upload.undo()
            if upload.left:
                self._left[key] = upload.left
            raise UploadError(exc.status, exc.fault, f"switch {board.switch} port {board.port}: {exc}. "
                                                     f"{undone}") from exc
        finally:
            # the port is free when the thread has ended, so there are never more threads than MOST_UPLOADS
            await upload.end(lambda: self._under_way.discard(key))

    def _too_large(self):
        return UploadError(413, "too-large", f"the file has more than {self._settings.max_bytes} bytes, the most that "
                                             "this gateway takes")

    async def _store(self, upload, key, name, declared, parts, gone):
        await upload.connect()
        if key in self._left:
            # so that no old connection can still rename it, over a newer file
            await upload.settle(self._left[key])
            del self._left[key]
        await upload.create()
        arrived = 0
        while part := await upload.next(parts):
            arrived += len(part)
            if arrived > self._settings.max_bytes:
                raise self._too_large()
            if declared is not None and arrived > declared:
                break
            for start in range(0, len(part), PIECE):
                await upload.write(part[start:start + PIECE])
        if declared is not None and arrived != declared:
            raise UploadError(400, "refused", f"the body is not as long as its Content-Length says ({declared})")
        await upload.check(arrived)
        if await gone():
            raise _hung_up()
        await upload.rename(name)
        return datetime.now().astimezone()


class _Upload:
    """The steps of one upload, each with its limit, and what is known of the file on the board."""

    def __init__(self, link, notes):
        self._link = link
        self._notes = notes
        self._ends = time.monotonic() + WHOLE_WAIT
        self._thread = ThreadPoolExecutor(1)
        self._begun = self._naming = False  # whether create() and rename() were asked of the board
        self.left = None  # the service's own name for the file, when undo() could not settle that it is gone

    def _submit(self, step, *args):
        try:
            future = asyncio.wrap_future(self._thread.submit(_at_board, step, *args))
        except RuntimeError:  # no thread could be started: what was to run in it must not run later
            self._thread.shutdown(wait=False, cancel_futures=True)
            raise
        future.add_done_callback(lambda future: future.cancelled() or future.exception())  # nobody may wait for it
        return future

    def _limit(self):
        """(the seconds that the next step may take, whether that is because of the whole's limit)"""
        left = self._ends - time.monotonic()
        return max(0, min(left, STEP_WAIT)), left < STEP_WAIT

    def _too_long(self):
        return UploadError(504, "too-long", f"it had not ended after {WHOLE_WAIT} seconds; the board had confirmed "
                                            f"{self._notes['bytes']} bytes by then")

    async def _run(self, late, step, *args):
        """The result of a step at the board; `late` is raised when it takes too long."""
        limit, of_the_whole = self._limit()
        future = self._submit(step, *args)
        await asyncio.wait({future}, timeout=limit)
        if not future.done():
            raise self._too_long() if of_the_whole else late
        return future.result()

    async def _transfer(self, step, *args):
        had = f"when the board had confirmed {self._notes['bytes']} bytes"
        late = UploadError(502, "transfer", f"{had}, it said nothing more for {STEP_WAIT} seconds")
        try:
            return await self._run(late, step, *args)
        except _StepFailed as exc:
            raise UploadError(502, "transfer", f"{had}, the transfer failed ({exc})") from None

    async def connect(self):
        late = UploadError(502, "no-answer", f"the board did not answer within {STEP_WAIT} seconds")
        try:
            await self._run(late, self._link.connect)
        except _StepFailed as exc:
            raise UploadError(502, "no-answer", f"the board did not answer ({exc})") from None
        await self._transfer(self._link.open)

    async def settle(self, name):
        """Returns when the board has removed what an earlier upload may have left as `name`, or has refused to."""
        await self._transfer(self._link.settle, name)

    async def create(self):
        self._begun = True
        await self._transfer(self._link.create)

    async def next(self, parts):
        """The next part of the body; b"" at its end."""
        limit, of_the_whole = self._limit()
        try:
            async with asyncio.timeout(limit):
                return await anext(parts, b"")
        except TimeoutError:
            raise self._too_long() if of_the_whole else UploadError(
                408, "body-late", f"nothing more of the body arrived for {STEP_WAIT} seconds") from None
        except ClientDisconnect:
            raise _hung_up() from None

    async def write(self, piece):
        await self._transfer(self._link.write, piece)
        self._notes["bytes"] += len(piece)

    async def check(self, size):
        if (found := await self._transfer(self._link.size)) != size:
            raise UploadError(502, "transfer", f"the board has {found} bytes of the file's {size}")

    async def rename(self, name):
        self._naming = True
        await self._transfer(self._link.rename, name)

    async def undo(self):
        """Remove what was written, if the board still answers. What is known of the board then, as a sentence."""
        if not self._begun:
            return "Nothing was written to the board"
        # in the same thread and on the same connection, so the board does it after all that it was asked before
        future = self._submit(self._link.remove)
        await asyncio.wait({future}, timeout=REMOVE_WAIT)
        if future.done() and not future.exception():
            if self._naming and not future.result():
                return "The whole file is on the board all the same, under its name"
            return "Nothing of it is left on the board, and what had its name before is as it was"
        self.left = self._link.temporary
        if self._naming:
            return ("The board has the whole file or what was there before under that name, and may have a copy as "
                    f"{self._link.temporary}")
        return ("What had its name before is as it was. A part of the file may be left on the board as "
                f"{self._link.temporary}")

    async def end(self, ended):
        """Close the connection, and call `ended` when the thread is free of it."""
        self._link.cut()  # so that nothing waits for the board any longer
        try:
            future = self._submit(self._link.close)
        except RuntimeError:
            self._link.close()
            return ended()
        future.add_done_callback(lambda _: ended())
        self._thread.shutdown(wait=False)
        await asyncio.wait({future}, timeout=CLOSE_WAIT)


def _hung_up():  # nobody gets this answer, but the request's log line is an ordinary one
    return UploadError(400, "hung-up", "the caller hung up before its file was stored")
