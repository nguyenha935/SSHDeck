"""What one host, one account or one closed page may hold on this server ends.

The rows that wait run a real paramiko server in this process, reached through
the app's own connect code, so what is timed is paramiko and not a fake.
"""
import socket
import threading
import time
import types

import paramiko
import pytest
from flask import request

import config
from app import connection_pool, exec_fs, sftp_handler, ssh_manager

# Generous: a loaded CI box schedules threads late, never early.
SLACK = 3.0


def _start(fn, *args, **kwargs):
    """Run fn on a thread; the handle's `result` appears when it returned."""
    handle = types.SimpleNamespace()

    def run():
        handle.result = fn(*args, **kwargs)

    handle.thread = threading.Thread(target=run, daemon=True)
    handle.thread.start()
    return handle


def _finish(handle, what, seconds=SLACK):
    """Its result; a call that never returns fails the row, not the suite."""
    handle.thread.join(seconds)
    assert hasattr(handle, 'result'), f'{what} never returned'
    return handle.result


def _until(condition, seconds=SLACK):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


# ---- a real SSH host --------------------------------------------------------

@pytest.fixture(scope='module')
def host_key():
    return paramiko.RSAKey.generate(2048)


class _Host(paramiko.ServerInterface):
    def __init__(self, remote):
        self.remote = remote

    def get_allowed_auths(self, username):
        return 'password'

    def check_auth_password(self, username, password):
        return (paramiko.AUTH_SUCCESSFUL if password == 'right'
                else paramiko.AUTH_FAILED)

    def check_channel_request(self, kind, chanid):
        self.remote.awake.wait(10)
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        return True

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        self.remote.awake.wait(10)
        return self.remote.tunnel


class _Files(paramiko.SFTPServerInterface):
    def __init__(self, server, *args, **kwargs):
        self.remote = server.remote

    def stat(self, path):
        attr = paramiko.SFTPAttributes()
        attr.st_mode = 0o40755
        return attr

    def lstat(self, path):
        return paramiko.SFTP_NO_SUCH_FILE

    def mkdir(self, path, attr):
        return paramiko.SFTP_OK

    def list_folder(self, path):
        if path == '/stuck':
            self.remote.reading.set()
            self.remote.release.wait(10)
        return []


@pytest.fixture
def remote(host_key, monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'KNOWN_HOSTS_FILE', tmp_path / 'known_hosts')
    remote = types.SimpleNamespace(
        awake=threading.Event(), release=threading.Event(),
        reading=threading.Event(), sides=[],
        tunnel=paramiko.OPEN_FAILED_CONNECT_FAILED)
    remote.awake.set()
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(8)
    remote.port = listener.getsockname()[1]

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            side = paramiko.Transport(conn)
            side.add_server_key(host_key)
            side.set_subsystem_handler('sftp', paramiko.SFTPServer, _Files)
            remote.sides.append(side)
            side.start_server(server=_Host(remote), event=threading.Event())

    threading.Thread(target=serve, daemon=True).start()
    yield remote
    remote.awake.set()
    remote.release.set()
    listener.close()
    for side in remote.sides:
        side.close()


@pytest.fixture
def pool(monkeypatch):
    pool = connection_pool.TemporaryConnectionPool(cleanup_interval=0.3)
    monkeypatch.setattr(connection_pool, 'temp_connection_pool', pool)
    yield pool
    _finish(_start(pool.close_all_user_connections, '1'), 'the clean-up')


def _quick(pool, remote, user_id='1'):
    connection_id, error = pool.create_connection(
        '127.0.0.1', remote.port, 'u', password='right', user_id=user_id)
    assert error is None
    return connection_id


def _held_by_host(remote):
    return len(remote.sides[-1]._channels.values())


# ---- a channel confirmed after its caller left ------------------------------

def test_a_channel_the_host_confirms_too_late_is_given_back(remote, pool):
    """A frozen host answers every open once it thaws. Kept open, those answers
    fill its MaxSessions, and every later view and Files request is refused."""
    client = pool.connections[_quick(pool, remote)]['client']
    transport = client.get_transport()
    remote.awake.clear()
    for _ in range(3):
        with pytest.raises(paramiko.SSHException):
            transport.open_session(timeout=0.2)
    remote.awake.set()
    # The next one is confirmed after all three, so they have been answered.
    channel = transport.open_session(timeout=SLACK)
    assert _until(lambda: _held_by_host(remote) == 1), (
        f'the host still counts {_held_by_host(remote) - 1} channel(s) nobody has')
    channel.close()


def test_no_channel_open_waits_longer_than_a_connect(remote, pool, monkeypatch):
    monkeypatch.setattr(config, 'SSH_CONNECT_TIMEOUT', 0.5)
    client = pool.connections[_quick(pool, remote)]['client']
    remote.awake.clear()
    started = time.monotonic()
    with pytest.raises(paramiko.SSHException):
        _raise_from(_start(_caught, client.get_transport().open_session))
    assert time.monotonic() - started < 0.5 + SLACK


def _caught(fn):
    try:
        return fn()
    except Exception as exc:
        return exc


def _raise_from(handle):
    result = _finish(handle, 'the channel open')
    if isinstance(result, Exception):
        raise result


# ---- a target behind a jump host --------------------------------------------

def _through_jump_host(remote):
    return ssh_manager._build_transport(
        '10.255.255.1', 22, 'u', password='right',
        proxy_jump_host='127.0.0.1', proxy_jump_port=remote.port,
        proxy_jump_username='u', proxy_jump_password='right')


def test_a_target_that_never_answers_behind_a_jump_host_times_out(
        remote, monkeypatch):
    monkeypatch.setattr(config, 'SSH_CONNECT_TIMEOUT', 0.5)
    remote.awake.clear()
    assert _finish(_start(_through_jump_host, remote), 'the connect') == (
        None, 'Connection timeout - host unreachable')


@pytest.mark.parametrize('answer, message', [
    (paramiko.OPEN_FAILED_CONNECT_FAILED, 'Network error - could not reach host'),
    (paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED, 'SSH connection failed'),
])
def test_a_jump_host_that_refuses_the_target_says_why(remote, answer, message):
    remote.tunnel = answer
    assert _finish(_start(_through_jump_host, remote), 'the connect') == (None, message)
