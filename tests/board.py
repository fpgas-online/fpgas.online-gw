"""A board for the tests: a real ssh server (paramiko's) on addresses of this machine, with a directory as its files."""

import os
import socket
import threading

import paramiko

# of switch 1, ports 4 and 1 to 3, when board_network is "127.0"
ADDRESSES = ["127.0.1.4", "127.0.1.1", "127.0.1.2", "127.0.1.3"]


class _Login(paramiko.ServerInterface):
    def __init__(self, board):
        self.board = board

    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        self.board.logins.append((username, key.get_base64()))
        ok = username == "pi" and key == self.board.accepts
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.board.commands.append(command)
        return False

    check_channel_shell_request = check_channel_exec_request


class _Sftp(paramiko.SFTPServer):
    """It can answer a request with whatever bytes a test wants, as a board can where a visitor is root."""

    def _process(self, kind, request_number, msg):
        if not self.server.board.instead or not self.server.board.instead(self, kind, request_number):
            super()._process(kind, request_number, msg)


class _File(paramiko.SFTPHandle):
    def write(self, offset, data):
        if self.board.before_write:
            if (answer := self.board.before_write(offset, data)) is not None:
                return answer
        return super().write(offset, data)


class _Files(paramiko.SFTPServerInterface):
    def __init__(self, login):
        self.board = login.board

    def _path(self, path):
        self.board.paths.append(path)
        return self.board.home / path

    def open(self, path, flags, attr):
        self.board.flags.append(flags)
        try:
            file = os.fdopen(os.open(self._path(path), flags, 0o644), "wb")
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        handle = _File(flags)
        handle.board, handle.writefile = self.board, file
        return handle

    def stat(self, path):
        if self.board.before_stat:
            self.board.before_stat()
        found = paramiko.SFTPAttributes.from_stat(os.stat(self._path(path)))
        found.st_size += self.board.size_is_off_by
        return found

    def posix_rename(self, old, new):
        if self.board.before_rename:
            self.board.before_rename()
        return self._do(os.replace, self._path(old), self._path(new))

    def remove(self, path):
        self.board.removals.append(path)
        if self.board.before_remove and (answer := self.board.before_remove(path)) is not None:
            return answer
        return self._do(os.remove, self._path(path))

    def _do(self, what, *args):
        try:
            what(*args)
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        return paramiko.SFTP_OK


class Board:
    def __init__(self, home, accepts):
        self.home = home
        self.uploads = home / "Uploads"
        self.uploads.mkdir(parents=True)
        self.accepts = accepts  # the key that may log in
        self.host_key = paramiko.ECDSAKey.generate()
        self.more_host_keys = []
        self.logins, self.commands, self.paths, self.flags = [], [], [], []
        self.instead = None  # a function of (the sftp server, the kind of a request, its number): whether it did it
        self.before_write = self.before_rename = self.before_stat = self.before_remove = None
        self.removals = []
        self.size_is_off_by = 0
        self.silent = False
        self.connections = []
        self._listeners, self.port = [], 0
        for address in ADDRESSES:
            self._listeners.append(listener := socket.create_server((address, self.port)))
            self.port = listener.getsockname()[1]
            threading.Thread(target=self._serve, args=(listener,), daemon=True).start()

    def _serve(self, listener):
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            self.connections.append(connection)
            if self.silent:
                continue
            transport = paramiko.Transport(connection)
            for key in [self.host_key, *self.more_host_keys]:
                transport.add_server_key(key)
            transport.set_subsystem_handler("sftp", _Sftp, _Files)
            transport.start_server(event=threading.Event(), server=_Login(self))

    def vanish(self):
        """Its power is cut, but for one thing: this machine is told that the connections have ended."""
        for connection in self.connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def stop(self):
        for listener in self._listeners:
            try:
                listener.shutdown(socket.SHUT_RDWR)  # it ends the accept() that waits
            except OSError:
                pass  # stopped already
            listener.close()
        self.vanish()

    def files(self):
        return {path.name: path.read_bytes() for path in self.uploads.iterdir()}
