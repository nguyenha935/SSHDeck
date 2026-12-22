"""A real SSH/SFTP server in this process, serving a directory.

The client side under test is then paramiko's own, driven over a socket, and
what a hostile or odd host answers can be set per path:

    host.modes[path]    st_mode to report (a device, a pipe)
    host.sizes[path]    st_size to report
    host.endless        paths that never reach their end
    host.unreadable     paths that may not be opened
    host.full_after     bytes the "disk" takes before writes fail
    host.read_gate      an Event every read waits for
"""
import errno
import os
import socket
import threading
from types import SimpleNamespace

import paramiko
from paramiko import (SFTP_FAILURE, SFTP_OK, SFTP_PERMISSION_DENIED,
                      SFTPAttributes, SFTPHandle, SFTPServer, SFTPServerInterface)

_KEY = paramiko.RSAKey.generate(2048)


class _Server(paramiko.ServerInterface):
    def __init__(self, host):
        self.host = host

    def get_allowed_auths(self, username):
        return 'none'

    def check_auth_none(self, username):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.host.commands.append(command)
        return False


def _interface(host):
    class Handle(SFTPHandle):
        def __init__(self, path, file):
            super().__init__(os.O_RDWR)
            self.path, self.file, self.written = path, file, 0

        def read(self, offset, length):
            host.read_gate.wait(10)
            host.reads.append((self.path, offset, length))
            if self.path in host.endless:
                return b'\0' * length
            self.file.seek(offset)
            return self.file.read(min(length, host.longest_read))

        def write(self, offset, data):
            if host.full_after is not None and offset + len(data) > host.full_after:
                return SFTP_FAILURE
            self.file.seek(offset)
            self.file.write(data)
            return SFTP_OK

        def close(self):
            super().close()
            self.file.close()

    class Interface(SFTPServerInterface):
        def _attributes(self, path, info):
            attr = SFTPAttributes.from_stat(info)
            attr.filename = os.path.basename(path)
            attr.st_mode = host.modes.get(path, attr.st_mode)
            attr.st_size = host.sizes.get(path, attr.st_size)
            return attr

        def canonicalize(self, path):
            return path if path.startswith('/') else '/home/u'

        def list_folder(self, path):
            if path in host.unreadable:
                return SFTP_PERMISSION_DENIED
            names = sorted(os.listdir(host.real(path)))
            rows = [self._attributes(f"{path.rstrip('/')}/{name}",
                                     os.lstat(host.real(f'{path}/{name}')))
                    for name in names]
            return rows + [host.row(name) for name in host.extra_names.get(path, ())]

        def stat(self, path):
            try:
                return self._attributes(path, os.stat(host.real(path)))
            except OSError as exc:
                return SFTPServer.convert_errno(exc.errno)

        def lstat(self, path):
            try:
                return self._attributes(path, os.lstat(host.real(path)))
            except OSError as exc:
                return SFTPServer.convert_errno(exc.errno)

        def open(self, path, flags, attr):
            host.opened.append(path)
            if path in host.unreadable:
                return SFTPServer.convert_errno(errno.EACCES)
            try:
                file = open(host.real(path), 'w+b' if flags & os.O_CREAT else 'rb')
            except OSError as exc:
                return SFTPServer.convert_errno(exc.errno)
            return Handle(path, file)

        def _change(self, call, *paths):
            try:
                call(*map(host.real, paths))
            except OSError as exc:
                return SFTPServer.convert_errno(exc.errno)
            return SFTP_OK

        def remove(self, path):
            return self._change(os.remove, path)

        def rename(self, old, new):
            if os.path.lexists(host.real(new)):
                return SFTP_FAILURE
            return self._change(os.rename, old, new)

        def posix_rename(self, old, new):
            return self._change(os.replace, old, new)

    return Interface


class Host:
    def __init__(self, root):
        self.root = str(root)
        self.modes, self.sizes, self.extra_names = {}, {}, {}
        self.endless, self.unreadable = set(), set()
        self.opened, self.reads, self.commands = [], [], []
        self.full_after = None
        self.longest_read = 1 << 20
        self.subsystems = []
        self.read_gate = threading.Event()
        self.read_gate.set()
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)

        def serve():
            conn, _ = listener.accept()
            self.server_side = paramiko.Transport(conn)
            self.server_side.add_server_key(_KEY)
            self.server_side.set_subsystem_handler(
                'sftp', self._subsystem, _interface(self))
            self.server_side.start_server(server=_Server(self))

        threading.Thread(target=serve, daemon=True).start()
        self.transport = paramiko.Transport(
            socket.create_connection(listener.getsockname()))
        self.transport.start_client(timeout=5)
        self.transport.auth_none('u')
        listener.close()
        self.client = SimpleNamespace(get_transport=lambda: self.transport)

    def _subsystem(self, *args):
        self.subsystems.append(SFTPServer(*args))
        return self.subsystems[-1]

    def folders_open(self):
        """Directory handles nobody closed."""
        return sum(len(s.folder_table) for s in self.subsystems)

    def real(self, path):
        return os.path.join(self.root, path.lstrip('/'))

    def row(self, name):
        """A listing row for a name no file system would hold."""
        attr = SFTPAttributes()
        attr.filename, attr.st_mode, attr.st_size = name, 0o100644, 3
        return attr

    def close(self):
        self.read_gate.set()
        self.transport.close()
        self.server_side.close()
