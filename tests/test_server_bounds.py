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
from tests.accounts import account, give_folders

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
    give_folders(tmp_path, monkeypatch, 1, 2)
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
        '127.0.0.1', remote.port, 'u', password='right', account=account(user_id))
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
        '10.255.255.1', 22, 'u', account=account(), password='right',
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


# ---- closing does not wait for a running file operation ----------------------

def test_closing_a_session_ends_its_running_file_operation(remote, monkeypatch):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect('127.0.0.1', remote.port, 'u', 'right', look_for_keys=False,
                   allow_agent=False)
    with ssh_manager.sessions_lock:
        ssh_manager.sessions['busy'] = {
            'connected': True, 'client': client, 'channel': None,
            'user_id': '1', '_sftp_owner_token': object()}
    listing = _start(sftp_handler.list_directory, 'busy', '/stuck')
    assert remote.reading.wait(SLACK)
    assert _finish(_start(ssh_manager.close_session, 'busy'), 'the close') is True
    assert not client.get_transport()
    files, error = _finish(listing, 'the listing')
    assert files is None and error


def test_a_dead_connection_is_closed_before_its_sftp_handle_is_waited_for(monkeypatch):
    order = []
    monkeypatch.setattr(sftp_handler, 'close_sftp_cache',
                        lambda *a, **k: order.append('sftp'))
    client = types.SimpleNamespace(close=lambda: order.append('client'))
    ssh_manager._close_retired_parts('gone', (client, None, None, object()))
    assert order == ['client', 'sftp']


# ---- quick connections ------------------------------------------------------

def _pool_answers(pool):
    assert _finish(_start(pool.get_connection_info, 'other'),
                   "another account's request") is None


def test_an_operation_on_a_dropped_quick_connection_says_so(remote, pool):
    """It used to wait for the lock it held itself, with the whole pool's lock
    taken: no reply, and Quick Connect dead for everyone until a restart."""
    connection_id = _quick(pool, remote)
    assert sftp_handler.create_directory(connection_id, '/one') == (True, None)
    transport = pool.connections[connection_id]['client'].get_transport()
    remote.sides[-1].close()
    assert _until(lambda: not transport.is_active())
    done, error = _finish(
        _start(sftp_handler.create_directory, connection_id, '/two'), 'the operation')
    assert done is False and error
    _pool_answers(pool)
    assert connection_id not in pool.connections


def test_closing_quick_connections_with_operations_queued_does_not_deadlock(remote, pool):
    connection_id = _quick(pool, remote)
    running = _start(sftp_handler.list_directory, connection_id, '/stuck')
    assert remote.reading.wait(SLACK)
    queued = _start(sftp_handler.create_directory, connection_id, '/later')
    time.sleep(0.1)
    assert _finish(_start(pool.close_all_user_connections, '1'), 'the close') == 1
    assert _finish(running, 'the running listing')[0] is None
    assert _finish(queued, 'the queued operation')[0] is False
    _pool_answers(pool)


def test_a_quick_connection_in_use_is_not_cleaned_up(remote, pool):
    connection_id = _quick(pool, remote)
    client, error = exec_fs.get_ssh_client(connection_id)
    assert error is None
    copy = exec_fs._open_exec(client, 'cat -- /big')
    time.sleep(0.4)
    assert pool.cleanup_expired() == 0
    assert client.get_transport().is_active()
    copy.close()

    upload = _start(sftp_handler.list_directory, connection_id, '/stuck')
    assert remote.reading.wait(SLACK)
    time.sleep(0.4)
    assert pool.cleanup_expired() == 0
    remote.release.set()
    assert _finish(upload, 'the listing') == ([], None)

    # The cached SFTP handle stays open between operations; that is not use.
    time.sleep(0.4)
    assert pool.cleanup_expired() == 1
    assert connection_id not in pool.connections


def test_quick_connects_still_connecting_count_towards_the_limit(remote, pool):
    gate = threading.Event()
    arrived = []
    real_connect = paramiko.SSHClient.connect

    def slow_connect(self, *args, **kwargs):
        arrived.append(self)
        gate.wait(10)
        return real_connect(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(paramiko.SSHClient, 'connect', slow_connect)

        def connect(user_id='1'):
            return pool.create_connection('127.0.0.1', remote.port, 'u',
                                          password='right', account=account(user_id))

        waiting = [_start(connect) for _ in range(3)]
        assert _until(lambda: len(arrived) == 3)
        assert _finish(_start(connect), 'the fourth') == (
            None, 'Maximum 3 connections per user exceeded')
        other = _start(connect, '2')
        assert _until(lambda: len(arrived) == 4)
        gate.set()
        ids = [_finish(handle, 'a connect') for handle in waiting + [other]]
    assert all(error is None for _id, error in ids)
    assert pool.close_all_user_connections('1') == 3
    assert pool.close_all_user_connections('2') == 1


def test_a_quick_connect_that_fails_gives_its_place_and_its_connection_back(
        remote, pool, monkeypatch):
    logged = []
    monkeypatch.setattr(connection_pool, 'log_warning',
                        lambda message, **values: logged.append((message, values)))
    for _ in range(4):
        assert pool.create_connection('127.0.0.1', remote.port, 'u',
                                      password='wrong', account=account('1')) == (
            None, 'Authentication failed: Invalid username or password')
    assert pool.connections == {}
    assert _until(lambda: not any(side.is_active() for side in remote.sides))
    assert [message for message, _values in logged] == ['Pool SSH authentication failed'] * 4
    assert logged[0][1]['host'] == f'127.0.0.1:{remote.port}'


def test_a_quick_connect_whose_user_left_is_not_kept(remote, pool):
    real_connect = paramiko.SSHClient.connect

    def connect_while_the_page_closes(self, *args, **kwargs):
        real_connect(self, *args, **kwargs)
        pool.close_all_user_connections('1')

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(paramiko.SSHClient, 'connect', connect_while_the_page_closes)
        assert pool.create_connection('127.0.0.1', remote.port, 'u',
                                      password='right', account=account('1')) == (
            None, 'Connection has been closed')
    assert pool.connections == {}
    assert _until(lambda: not remote.sides[-1].is_active())


# ---- the per-user limit counts what is still connecting ---------------------

def test_connects_in_progress_count_towards_the_users_limit(monkeypatch):
    monkeypatch.setattr(config, 'MAX_SESSIONS_PER_USER', 2)
    arrived, gate = [], threading.Event()

    def slow_build(host, *args, **kwargs):
        arrived.append(host)
        gate.wait(10)
        return None, 'gone'

    monkeypatch.setattr(ssh_manager, '_build_transport', slow_build)

    def connect(host, user_id):
        return _start(ssh_manager.create_ssh_connection, host, 22, 'u',
                      password='pw', account=account(user_id))

    waiting = [connect('a1', 1), connect('a2', 1)]
    assert _until(lambda: len(arrived) == 2)
    assert _finish(connect('a3', 1), 'the third') == (None, 'Per-user session limit reached')
    waiting.append(connect('b1', 2))
    assert _until(lambda: 'b1' in arrived)
    gate.set()
    assert [_finish(handle, 'a connect') for handle in waiting] == [(None, 'gone')] * 3
    # Their places came back with them.
    assert _finish(connect('a4', 1), 'a later one') == (None, 'gone')
    assert not ssh_manager._pending_by_user


# ---- a failed connect leaves a trace ----------------------------------------

@pytest.mark.parametrize('raised, message', [
    (paramiko.AuthenticationException('refused'), 'SSH authentication failed'),
    (socket.timeout('timed out'), 'SSH connection timed out'),
])
def test_a_failed_connect_says_so_in_the_log(monkeypatch, raised, message):
    def connect(self, **kwargs):
        raise raised

    logged = []
    monkeypatch.setattr(paramiko.SSHClient, 'connect', connect)
    monkeypatch.setattr(ssh_manager, 'log_warning',
                        lambda text, **values: logged.append((text, values)))
    transport, error = ssh_manager._build_transport(
        'box', 22, 'u', account=account(), password='pw')
    assert transport is None and error
    assert [(text, values['host']) for text, values in logged] == [(message, 'box:22')]


# ---- no handler keeps a database connection while it waits for a host -------

SESSION = 'waiting'
WAITS = [
    ('handle_ssh_connect', 'app.ssh_manager.create_ssh_connection',
     {'host': 'h', 'port': 22, 'username': 'u', 'password': 'pw'}),
    ('handle_quick_connect',
     'app.connection_pool.temp_connection_pool.create_connection',
     {'host': 'h', 'port': 22, 'username': 'u', 'password': 'pw'}),
    ('handle_ssh_input', 'app.ssh_manager.send_ssh_input',
     {'session_id': SESSION, 'data': 'x'}),
    ('handle_ssh_input', 'app.ssh_manager.exit_tmux_copy_mode',
     {'session_id': SESSION, 'data': 'x', 'leave_scroll': True}),
    ('handle_ssh_resize', 'app.ssh_manager.resize_session_view',
     {'session_id': SESSION, 'rows': 24, 'cols': 80}),
    ('handle_view_attach', 'app.socket_events.prepare_attach_replay',
     {'session_id': SESSION, 'rows': 24, 'cols': 80, 'history': True}),
    ('handle_view_attach', 'app.ssh_manager.open_session_view',
     {'session_id': SESSION, 'rows': 24, 'cols': 80}),
    ('handle_view_detach', 'app.ssh_manager.close_session_view',
     {'session_ids': [SESSION]}),
    ('handle_ssh_disconnect', 'app.ssh_manager.kill_tmux_session',
     {'session_id': SESSION}),
    ('handle_ssh_disconnect', 'app.ssh_manager.close_session',
     {'session_id': SESSION}),
    ('handle_tmux_orphans_list', 'app.ssh_manager.list_tmux_sessions',
     {'session_id': SESSION}),
    ('handle_tmux_orphan_kill', 'app.ssh_manager.kill_tmux_session',
     {'session_id': SESSION, 'name': 'sshdeck_orphan'}),
    ('handle_get_terminal_line', 'app.ssh_manager.read_tmux_pending_line',
     {'session_id': SESSION}),
    ('handle_get_paste_mode', 'app.ssh_manager.read_tmux_bracketed_paste',
     {'session_id': SESSION}),
    ('handle_screen_diagnostic', 'app.ssh_manager.capture_screen_for_diagnostic',
     {'session_id': SESSION}),
    ('handle_session_latency', 'app.ssh_manager.measure_session_latency',
     {'session_id': SESSION}),
    ('handle_list_directory', 'app.exec_fs.list_directory',
     {'session_id': SESSION, 'remote_path': '/', 'transport': 'exec'}),
    ('handle_get_home_directory', 'app.exec_fs.get_home_directory',
     {'session_id': SESSION, 'transport': 'exec'}),
    ('handle_list_directory', 'app.sftp_handler.get_any_sftp_client',
     {'session_id': SESSION, 'remote_path': '/'}),
    ('handle_request_download', 'app.exec_fs.get_ssh_client',
     {'session_id': SESSION, 'remote_path': '/'}),
]


@pytest.mark.parametrize(
    'handler, wait, payload', WAITS,
    ids=[f'{handler}-{wait.rsplit(".", 1)[1]}' for handler, wait, _p in WAITS])
def test_a_handler_waiting_for_a_host_holds_no_database_connection(
        app, monkeypatch, handler, wait, payload):
    """The outage of 2026-10-08: about fifteen of these at once empty the pool
    (5 + 10), and every page of every account then answers 500. The real login
    check and the real release run; only the remote wait itself is replaced."""
    import app.socket_events as socket_events
    from app.auth import register_socket_session, register_user
    from app.models import SSHSession, db

    user, error = register_user('waiter', 'waiter-password-1')
    assert error is None
    register_socket_session(user.id, 'waiting-sock')
    db.session.add(SSHSession(
        session_id=SESSION, user_id=user.id, host='h', port=22, username='u',
        connected=True, is_persistent=True, tmux_session_name='sshdeck_u_h_22_a'))
    db.session.commit()
    user_id = str(user.id)
    db.session.commit()
    with ssh_manager.sessions_lock:
        ssh_manager.sessions[SESSION] = {
            'connected': True, 'user_id': user_id, 'use_tmux': True, 'views': {},
            'tmux_session_name': 'sshdeck_u_h_22_a', 'client': None,
            'channel': None, 'host': 'h', 'port': 22, 'username': 'u'}

    waiting, answer = threading.Event(), threading.Event()

    def host_that_does_not_answer(*args, **kwargs):
        waiting.set()
        answer.wait(10)
        raise OSError('gone')

    monkeypatch.setattr(wait, host_that_does_not_answer)
    monkeypatch.setattr(socket_events, 'emit', lambda *a, **k: None)
    monkeypatch.setattr(socket_events.socketio, 'emit', lambda *a, **k: None)

    def one_event():
        with app.test_request_context('/socket.io',
                                      environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            request.sid = 'waiting-sock'
            try:
                getattr(socket_events, handler)(payload)
            except OSError:
                pass

    if wait.endswith('close_session'):
        monkeypatch.setattr(ssh_manager, 'kill_tmux_session', lambda *a: (True, None))
    db_pool = db.engine.pool
    before = db_pool.checkedout()
    event = _start(one_event)
    try:
        assert waiting.wait(SLACK), 'the handler never reached its remote wait'
        assert db_pool.checkedout() == before
    finally:
        answer.set()
        _finish(event, 'the handler')
        with ssh_manager.sessions_lock:
            ssh_manager.sessions.pop(SESSION, None)


# ---- a copy between two hosts -----------------------------------------------

class _SilentChannel:
    """Every read and write runs into the channel's one-second timeout."""

    def __init__(self, clock, chunks=()):
        self.clock, self.chunks = clock, list(chunks)

    def settimeout(self, seconds):
        self.seconds = seconds

    def recv(self, size):
        if self.chunks:
            return self.chunks.pop(0)
        self.clock.now += self.seconds
        raise socket.timeout()

    def send(self, data):
        self.clock.now += self.seconds
        raise socket.timeout()


@pytest.mark.parametrize('chunks', [(), (b'never written',)], ids=['source', 'destination'])
def test_a_copy_ends_when_a_host_goes_silent(monkeypatch, chunks):
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr(exec_fs.time, 'monotonic', lambda: clock.now)
    with pytest.raises(exec_fs.RemoteSilent):
        exec_fs._relay_with_backpressure(
            _SilentChannel(clock, chunks), _SilentChannel(clock),
            cancel_event=None, max_bytes=100, chunk_size=16)
    assert 60 <= clock.now - 1000 <= 62


def test_the_user_is_told_which_copy_went_silent(monkeypatch):
    monkeypatch.setattr(exec_fs, 'get_ssh_client', lambda _id: (object(), None))

    def silent(*args, **kwargs):
        raise exec_fs.RemoteSilent('The server stopped answering')

    monkeypatch.setattr(exec_fs, '_stat_remote', silent)
    assert exec_fs.transfer_server_to_server('a', '/f', 'b', '/f', 't') == (
        False, 'The server stopped answering')


# ---- one event may not carry any amount of text -----------------------------

@pytest.mark.parametrize('extra, sent', [(0, 1), (1, 0)])
def test_input_past_one_megabyte_is_refused_and_the_page_is_told(
        app, monkeypatch, extra, sent):
    import app.socket_events as socket_events
    from app.auth import register_socket_session, register_user

    user, _error = register_user('paster', 'paster-password-1')
    register_socket_session(user.id, 'paste-sock')
    emitted, delivered = [], []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, payload=None, **kw: emitted.append((event, payload)))
    monkeypatch.setattr(ssh_manager, 'send_ssh_input',
                        lambda *a, **k: delivered.append(a) or (True, None))
    with ssh_manager.sessions_lock:
        ssh_manager.sessions['paste'] = {'connected': True, 'user_id': user.id}
    try:
        with app.test_request_context('/socket.io'):
            request.sid = 'paste-sock'
            socket_events.handle_ssh_input(
                {'session_id': 'paste', 'data': 'x' * (1024 * 1024 + extra)})
    finally:
        with ssh_manager.sessions_lock:
            ssh_manager.sessions.pop('paste', None)
    assert len(delivered) == sent
    assert [(event, payload['code'], payload['session_id'])
            for event, payload in emitted if event == 'ssh_error'] == (
        [] if sent else [('ssh_error', 'input_too_large', 'paste')])


def test_a_path_no_host_accepts_is_refused():
    assert sftp_handler.sanitize_path('/' + 'a' * 4095) == '/' + 'a' * 4095
    assert sftp_handler.sanitize_path('/' + 'a' * 4096) is None


def test_a_log_line_stays_short_whatever_a_page_sent(monkeypatch):
    from app import audit_logger
    records = []
    monkeypatch.setattr(audit_logger.app_logger, 'handle', records.append)
    audit_logger.log_info('listed', path='a' * 1024 * 1024 + '\n', files=3)
    line = audit_logger.StructuredFormatter().format(records[0])
    assert len(line) < 1024
    assert records[0].extra_data['files'] == 3
