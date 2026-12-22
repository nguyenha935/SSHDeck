"""Two accounts of one server: what one may reach, the other may not.

Every connection leaves from the server's own place in the network, and a
Tailscale SSH host lets in the machine that calls, whatever password comes with
it. The rows that log in run a real paramiko server in this process; it answers
as Tailscale SSH does and counts the logins that reached it.
"""
import ipaddress
import socket
import stat
import threading
import types

import paramiko
import pytest
from flask import request

import config
from app import connection_pool, socket_events, ssh_manager, ssh_target
from app.ssh_target import PRIVATE_NETWORK_ERROR, Account, is_inside, note_revocation
from app.user_lifecycle import split_known_hosts
from tests.accounts import account
from tests.test_connection_pool import make_pool

STRANGER = Account(2, 'stranger')
GUEST = Account(3, 'guest', private_network=True)
ADMIN = Account(1, 'admin', is_admin=True)

INTERNAL = ['127.0.0.1', 'localhost', '::1', '10.0.0.5', '192.168.1.10',
            '169.254.169.254', '100.88.4.55', 'fd7a:115c:a1e0::1', '0.0.0.0',
            '::ffff:10.0.0.5', '64:ff9b::7f00:1', '2002:7f00:1::1',
            'fec0::2', '2130706433', 'nas', 'nas.']


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(config, 'SSH_CONNECT_TIMEOUT', 3)
    return tmp_path


@pytest.fixture(scope='module')
def host_key():
    return paramiko.RSAKey.generate(2048)


@pytest.fixture
def tailscale_host(host_key):
    """An SSH server on this machine that lets in any password and any key."""
    host = types.SimpleNamespace(logins=[], sides=[], version='SSH-2.0-Tailscale')

    class Server(paramiko.ServerInterface):
        def get_allowed_auths(self, username):
            return 'none,password,publickey'

        def _let_in(self, username, *_args):
            host.logins.append(username)
            return paramiko.AUTH_SUCCESSFUL

        check_auth_none = check_auth_password = check_auth_publickey = _let_in

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

        def check_channel_exec_request(self, channel, _command):
            # Nothing is installed here, and it says so at once.
            threading.Thread(target=lambda: (
                channel.send_exit_status(127), channel.close())).start()
            return True

        check_channel_shell_request = check_channel_pty_request = \
            check_channel_env_request = lambda self, *_args: True

    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(8)
    host.port = listener.getsockname()[1]

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            side = paramiko.Transport(conn)
            side.local_version = host.version
            side.add_server_key(host_key)
            host.sides.append(side)
            side.start_server(server=Server(), event=threading.Event())

    threading.Thread(target=serve, daemon=True).start()
    yield host
    listener.close()
    for side in host.sides:
        side.close()


@pytest.fixture
def identity_shared(monkeypatch):
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', True)
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_SSHDECK_USERS', frozenset())
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_TARGETS', frozenset())
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_REMOTE_USERS', frozenset())


def by_password(who, port, monkeypatch):
    return ssh_manager._build_transport(
        '127.0.0.1', port, 'root', account=who, password='anything')


def by_key(who, port, monkeypatch):
    monkeypatch.setattr(ssh_manager, '_load_private_key',
                        lambda _text: paramiko.RSAKey.generate(2048))
    return ssh_manager._build_transport(
        '127.0.0.1', port, 'root', account=who, key_content='a key')


def by_jump_host(who, port, monkeypatch):
    return ssh_manager._build_transport(
        '192.0.2.1', 22, 'root', account=who, password='anything',
        proxy_jump_host='127.0.0.1', proxy_jump_port=port,
        proxy_jump_username='root', proxy_jump_password='anything')


def by_quick_connect(who, port, monkeypatch):
    return make_pool().create_connection(
        '127.0.0.1', port, 'root', account=who, password='anything')


WAYS = [by_password, by_key, by_jump_host, by_quick_connect]


# ── the private network ─────────────────────────────────────────────────────

@pytest.mark.parametrize('host', INTERNAL)
def test_only_an_account_with_the_right_reaches_a_private_address(host):
    assert ssh_target.address_refusal(STRANGER, host) is PRIVATE_NETWORK_ERROR
    assert ssh_target.address_refusal(GUEST, host) is None
    assert ssh_target.address_refusal(ADMIN, host) is None
    with pytest.raises(ssh_target.TargetRefused) as refused:
        ssh_target.open_checked_socket(STRANGER, host, 22, 1)
    assert refused.value.error is PRIVATE_NETWORK_ERROR


@pytest.mark.parametrize('host', ['127.1', '0x7f.1', '0177.0.0.1', 'localhost.localdomain'])
def test_an_odd_spelling_of_a_private_address_gets_nowhere(monkeypatch, host):
    opened = []
    monkeypatch.setattr(socket.socket, 'connect', lambda _s, target: opened.append(target))
    with pytest.raises((ssh_target.TargetRefused, OSError)):
        ssh_target.open_checked_socket(STRANGER, host, 22, 1)
    assert opened == []


def test_a_stranger_cannot_ask_the_servers_resolver_for_private_names(monkeypatch):
    """A name without a dot gets one answer whether it exists or not, and any
    other is asked as a full name, without the server's search domain."""
    asked = []

    def getaddrinfo(host, *_a, **_kw):
        asked.append(host)
        raise socket.gaierror('no such name')
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
    for host in ('nas', 'nothing-here'):
        with pytest.raises(ssh_target.TargetRefused) as refused:
            ssh_target.open_checked_socket(STRANGER, host, 22, 1)
        assert refused.value.error is PRIVATE_NETWORK_ERROR
    assert asked == []
    with pytest.raises(socket.gaierror):
        ssh_target.open_checked_socket(STRANGER, 'nas.home', 22, 1)
    assert asked == ['nas.home.']


@pytest.mark.parametrize('host', ['8.8.8.8', '2606:4700::1111', '2002:808:808::1',
                                  '64:ff9b::808:808', '::ffff:8.8.8.8'])
def test_a_public_address_is_open_to_everyone(host):
    assert ssh_target.address_refusal(STRANGER, host) is None


@pytest.mark.parametrize('address, own, inside', [
    ('203.0.114.7', '203.0.114.7', True),          # this machine's own address
    ('203.0.114.8', '203.0.114.7', False),         # another customer's machine
    ('2a01:4f8:1:2::20', '2a01:4f8:1:2::10', True),  # a neighbour on the link
    ('2a01:4f8:1:3::20', '2a01:4f8:1:2::10', False),
    ('10.0.0.5', '10.0.0.4', True)])
def test_a_public_address_can_be_inside_too(monkeypatch, address, own, inside):
    assert is_inside(ipaddress.ip_address(address), ipaddress.ip_address(own)) is inside
    monkeypatch.setattr(ssh_target, '_own_address_towards',
                        lambda _family, _target: ipaddress.ip_address(own))
    opened = []

    def connect(_self, target):
        opened.append(target[0])
        raise ConnectionRefusedError
    monkeypatch.setattr(socket.socket, 'connect', connect)
    with pytest.raises(ssh_target.TargetRefused if inside else ConnectionRefusedError):
        ssh_target.open_checked_socket(STRANGER, address, 22, 1)
    assert opened == ([] if inside else [address])


def test_the_own_address_comes_from_the_routing_table():
    assert str(ssh_target._own_address_towards(socket.AF_INET, ('127.0.0.1', 22))) == '127.0.0.1'


def test_blocking_internal_addresses_still_blocks_everyone(monkeypatch):
    monkeypatch.setattr(config, 'BLOCK_INTERNAL_SSH', True)
    for who in (STRANGER, GUEST, ADMIN):
        assert ssh_target.address_refusal(who, '10.0.0.5') == \
            ssh_target.INTERNAL_ADDRESS_ERROR


@pytest.mark.parametrize('way', WAYS)
def test_a_stranger_reaches_nothing_on_the_private_network(
        way, tailscale_host, identity_shared, monkeypatch):
    result, error = way(STRANGER, tailscale_host.port, monkeypatch)
    assert result is None and error is PRIVATE_NETWORK_ERROR
    assert tailscale_host.sides == [], 'not even a TCP connection'


def test_a_target_behind_the_accounts_own_jump_host_is_not_this_servers(monkeypatch):
    """10.0.0.5 seen from a public jump host is the jump host's network."""
    assert socket_events._validate_ssh_params(
        STRANGER, '10.0.0.5', 22, 'root', allow_internal=True)[3] is None


# ── the shared Tailscale identity ───────────────────────────────────────────

@pytest.mark.parametrize('way', WAYS)
def test_a_password_or_key_does_not_borrow_the_shared_identity(
        way, tailscale_host, identity_shared, monkeypatch):
    result, error = way(GUEST, tailscale_host.port, monkeypatch)
    assert result is None
    assert error.details == {'code': 'tailscale_identity', 'host': '127.0.0.1'}
    assert tailscale_host.sides and tailscale_host.logins == [], 'stopped before the login'


@pytest.mark.parametrize('way', WAYS)
def test_an_ordinary_ssh_server_is_not_mistaken_for_it(
        way, tailscale_host, identity_shared, monkeypatch):
    tailscale_host.version = 'SSH-2.0-OpenSSH_9.6'
    way(GUEST, tailscale_host.port, monkeypatch)
    assert tailscale_host.logins == ['root']


@pytest.mark.parametrize('here, reached', [(True, False), (False, True)])
def test_a_jump_host_that_is_this_machine_does_not_hide_the_caller(
        tailscale_host, identity_shared, monkeypatch, here, reached):
    """Through this machine's own SSH server the target still sees this machine;
    through any other jump host it sees that one."""
    monkeypatch.setattr(ssh_manager, 'leads_back_here', lambda _client: here)
    tunnel = socket.create_connection(('127.0.0.1', tailscale_host.port))
    jump = types.SimpleNamespace(
        connect=lambda **_kw: None, close=lambda: None,
        get_transport=lambda: types.SimpleNamespace(
            set_keepalive=lambda _s: None, remote_version='SSH-2.0-OpenSSH_9.6',
            sock=tunnel, open_channel=lambda *_a: tunnel))
    real = ssh_manager.host_key_client
    monkeypatch.setattr(ssh_manager, 'host_key_client', lambda who, host, *a, **kw: (
        (jump, host) if host == 'jump.example' else real(who, host, *a, **kw)))
    result, error = ssh_manager._build_transport(
        'nas.example', 22, 'root', account=GUEST, password='anything',
        proxy_jump_host='jump.example', proxy_jump_username='root', proxy_jump_password='x')
    assert (error is None) is reached
    assert tailscale_host.logins == (['root'] if reached else [])
    if reached:
        assert result['shared_identity'] is False, 'the identity used is the jump host\'s'
        result['client'].close()


def test_a_loopback_or_own_address_leads_back_here():
    def ends(own, other):
        sock = types.SimpleNamespace(getsockname=lambda: (own, 1), getpeername=lambda: (other, 2))
        return types.SimpleNamespace(get_transport=lambda: types.SimpleNamespace(sock=sock))
    assert ssh_manager.leads_back_here(ends('127.0.0.1', '127.0.0.2'))
    assert ssh_manager.leads_back_here(ends('192.168.1.4', '192.168.1.4'))
    assert not ssh_manager.leads_back_here(ends('192.168.1.4', '192.168.1.5'))
    assert ssh_manager.leads_back_here(types.SimpleNamespace(
        get_transport=lambda: types.SimpleNamespace())), 'unknown counts as here'


@pytest.mark.parametrize('limit, reached', [
    ({}, True),
    ({'TAILSCALE_SSH_ENABLED': False}, False),
    ({'TAILSCALE_SSH_ALLOWED_TARGETS': frozenset({'other'})}, False),
    ({'TAILSCALE_SSH_ALLOWED_REMOTE_USERS': frozenset({'deploy'})}, False),
])
def test_the_rule_is_the_one_a_tailscale_login_goes_through(
        tailscale_host, identity_shared, monkeypatch, limit, reached):
    for name, value in limit.items():
        monkeypatch.setattr(config, name, value)
    result, _error = by_quick_connect(ADMIN, tailscale_host.port, monkeypatch)
    assert bool(result) is reached
    assert tailscale_host.logins == (['root'] if reached else [])


# ── through the socket handlers, as a page sends it ─────────────────────────

@pytest.fixture
def page(app, monkeypatch, data_dir):
    """`send(event, account name, data)`, and what came back."""
    from app.auth import register_socket_session, register_user
    monkeypatch.setattr(config, 'DATA_DIR', data_dir)
    for name in ('owner', 'stranger'):
        user, error = register_user(name, 'pw-123456789')
        assert error is None
        register_socket_session(user.id, f'{name}-page')
    said = []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, payload=None, **_kw: said.append((event, payload)))
    monkeypatch.setattr(connection_pool, 'temp_connection_pool', make_pool())

    def send(handler, name, data):
        said.clear()
        with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '192.0.2.9'}):
            request.sid = f'{name}-page'
            handler(data)
        return said[-1]
    return send


@pytest.mark.parametrize('extra', [
    {}, {'proxy_jump': {'host': '127.0.0.1', 'username': 'root', 'password': 'x'}}])
def test_a_registered_stranger_cannot_enter_a_tailnet_host_with_any_password(
        page, tailscale_host, identity_shared, extra):
    data = {'host': '127.0.0.1' if not extra else '192.0.2.1',
            'port': tailscale_host.port, 'username': 'root', 'password': 'anything', **extra}
    event, payload = page(socket_events.handle_ssh_connect, 'stranger', data)
    assert (event, payload['code']) == ('ssh_error', 'private_network')
    if not extra:
        event, payload = page(socket_events.handle_quick_connect, 'stranger', data)
        assert (event, payload['code']) == ('quick_connect_error', 'private_network')
    assert tailscale_host.sides == []


@pytest.mark.parametrize('handler', [
    socket_events.handle_ssh_connect, socket_events.handle_quick_connect])
def test_a_slow_name_server_holds_no_database_connection(app, page, monkeypatch, handler):
    """Fifteen of them would take the whole pool, and every page with it."""
    from app.models import db
    held = []

    def getaddrinfo(host, *_a, **_kw):
        held.append((host, db.session().in_transaction()))
        raise socket.gaierror('gave up')
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
    page(handler, 'stranger', {'host': 'slow.example', 'port': 22, 'username': 'u',
                               'password': 'p'})
    assert held == [('slow.example.', False)]


def test_the_owner_still_enters_it(page, tailscale_host, identity_shared):
    event, _payload = page(socket_events.handle_quick_connect, 'owner', {
        'host': '127.0.0.1', 'port': tailscale_host.port, 'username': 'root',
        'password': 'anything'})
    assert event == 'quick_connect_success' and tailscale_host.logins == ['root']


# ── giving the right and taking it back ─────────────────────────────────────

def test_an_administrator_gives_and_takes_the_right(app, monkeypatch):
    from app.auth import register_user
    from app.models import User, db
    register_user('owner', 'pw-123456789')
    guest, _error = register_user('guest', 'pw-123456789')
    guest_id = guest.id
    assert not guest.private_network, 'a new account does not have it'

    client = app.test_client()
    client.post('/login', data={'username': 'owner', 'password': 'pw-123456789'})

    def act(action):
        return client.post(f'/admin/api/users/{guest_id}/{action}').get_json()['user']

    assert act('allow_private_network')['private_network'] is True

    closed = []
    monkeypatch.setattr(ssh_manager, 'close_session',
                        lambda sid, **kw: closed.append((sid, kw['kill_tmux'])))
    pool = make_pool()
    pool.connections = {
        'lan': {'user_id': str(guest_id), 'client': None, 'private_network': True},
        'web': {'user_id': str(guest_id), 'client': None, 'private_network': False}}
    monkeypatch.setattr(connection_pool, 'temp_connection_pool', pool)
    monkeypatch.setattr(ssh_manager, 'sessions', {
        'lan': {'user_id': guest_id, 'private_network': True},
        'web': {'user_id': guest_id, 'private_network': False, 'shared_identity': False},
        'other': {'user_id': guest_id + 1, 'private_network': True}})
    before = ssh_target.revocation_count(guest_id)

    assert act('deny_private_network')['private_network'] is False
    assert closed == [('lan', False)], 'the tmux work on the host stays'
    assert list(pool.connections) == ['web']
    assert ssh_target.revocation_count(guest_id) == before + 1, \
        'a connection still opening is dropped too'
    db.session.expire_all()
    assert not db.session.get(User, guest_id).private_network


def test_a_reconnect_in_flight_does_not_outlive_the_right(monkeypatch):
    """The session it replaces needed no right, so it is not closed; the
    replacement was built with the right that is gone by now."""
    who = account(41, is_admin=False, private_network=True)
    old, new = [types.SimpleNamespace(close=lambda: None) for _ in range(2)]
    session = {'user_id': who.id, 'connected': True, 'client': old, 'channel': None,
               'private_network': False, 'views': {}}
    monkeypatch.setattr(ssh_manager, 'sessions', {'s': session})

    def build(*_a, account, **_kw):
        note_revocation(account.id)
        return {'client': new, 'channel': None, 'bastion_client': None, 'use_tmux': False,
                'tmux_session_name': None, 'account': account, 'private_network': True}, None
    monkeypatch.setattr(ssh_manager, '_build_transport', build)
    assert ssh_manager.reconnect_live_session(
        's', None, None, 'h', 22, 'u', account=who) == (False, 'Connection failed')
    assert session['client'] is old and session['private_network'] is False


def test_an_account_is_read_again_after_its_count(app):
    from app.auth import register_user
    from app.models import User, db
    register_user('owner', 'pw-123456789')
    guest, _error = register_user('guest', 'pw-123456789')
    guest.private_network = True
    db.session.commit()
    assert guest.private_network
    # Taken away behind this session's back, as another request does.
    with db.engine.begin() as other:
        other.execute(db.text(f'UPDATE users SET private_network = 0 WHERE id = {guest.id}'))
    before = Account.of(guest)
    assert before.public_only and not before.revoked
    note_revocation(guest.id)
    assert before.revoked and not Account.of(db.session.get(User, guest.id)).revoked


def test_a_session_remembers_what_it_owes_to_the_servers_place(
        tailscale_host, identity_shared, monkeypatch):
    result, error = by_password(ADMIN, tailscale_host.port, monkeypatch)
    assert error is None
    assert (result['private_network'], result['shared_identity']) == (True, True)
    result['client'].close()


def test_an_older_database_gets_the_column_without_the_right(app):
    from sqlalchemy import inspect, text
    from app.models import db, ensure_user_columns
    db.session.execute(text('ALTER TABLE users DROP COLUMN private_network'))
    db.session.execute(text(
        "INSERT INTO users (id, username, password_hash, is_admin, is_locked) "
        "VALUES (5, 'old', 'x', 0, 0)"))
    db.session.commit()
    ensure_user_columns()
    ensure_user_columns()
    column = {c['name']: c for c in inspect(db.engine).get_columns('users')}['private_network']
    assert column['nullable'] is False and column['default'] is not None, \
        'an image from before the column can still add accounts'
    assert db.session.execute(
        text('SELECT private_network FROM users WHERE id = 5')).scalar() == 0


# ── host keys ───────────────────────────────────────────────────────────────

def test_one_accounts_host_key_is_not_anothers(data_dir):
    key, other = paramiko.RSAKey.generate(1024), paramiko.RSAKey.generate(1024)
    first, _name = ssh_manager.host_key_client(ADMIN, 'box.example', 22)
    first._policy.missing_host_key(first, 'box.example', key)
    # The second account meets the host for the first time, whatever it shows.
    second, _name = ssh_manager.host_key_client(GUEST, 'box.example', 22)
    assert second.get_host_keys().lookup('box.example') is None
    second._policy.missing_host_key(second, 'box.example', other)
    assert paramiko.HostKeys(str(ADMIN.known_hosts)).check('box.example', key)
    assert paramiko.HostKeys(str(GUEST.known_hosts)).check('box.example', other)
    assert stat.S_IMODE(GUEST.known_hosts.stat().st_mode) == 0o600
    assert not (data_dir / 'known_hosts').exists()


def test_a_host_key_file_is_read_by_name_and_has_an_end(data_dir, monkeypatch):
    key = paramiko.RSAKey.generate(1024)
    line = f'{key.get_name()} {key.get_base64()}'
    path = GUEST.known_hosts
    path.parent.mkdir(parents=True)
    hashed = paramiko.HostKeys.hash_host('secret.example')
    path.write_text(f'other.example {line}\nbroken\nA.example,192.0.2.7 {line}\n{hashed} {line}')
    parsed = []
    real = ssh_manager.HostKeyEntry.from_line
    monkeypatch.setattr(ssh_manager.HostKeyEntry, 'from_line',
                        lambda text: parsed.append(text.split()[0]) or real(text))
    for host in ('a.example', '192.0.2.7', 'secret.example'):
        parsed.clear()
        client, name = ssh_manager.host_key_client(GUEST, host, 22)
        assert client.get_host_keys().check(name, key), host
        assert 'other.example' not in parsed, 'the other lines are not parsed'
    monkeypatch.setattr(ssh_manager, 'MAX_KNOWN_HOSTS', 6)
    client._policy.missing_host_key(client, 'new.example', key)
    assert path.read_text().splitlines()[-2:] == [f'{hashed} {line}', f'new.example {line}']
    client._policy.missing_host_key(client, 'new.example', key)
    client._policy.missing_host_key(client, 'fifth.example', key)
    assert len(path.read_text().splitlines()) == 6
    with pytest.raises(ssh_target.TargetRefused):
        client._policy.missing_host_key(client, 'one-too-many.example', key)
    client._policy.missing_host_key(client, 'fifth.example', key)


def test_the_shared_host_keys_are_split_once(app, data_dir, monkeypatch):
    from app import jump_host_manager, profile_manager
    from app.auth import register_user
    from app.models import SSHSession, db
    owner, _error = register_user('owner', 'pw-123456789')
    guest, _error = register_user('guest', 'pw-123456789')
    late, _error = register_user('late', 'pw-123456789')
    monkeypatch.setattr(config, 'DATA_DIR', data_dir)
    monkeypatch.setattr(profile_manager, 'load_profiles', lambda user_id: (
        [{'host': 'Saved.example'}] if user_id == guest.id else []))
    monkeypatch.setattr(jump_host_manager, 'load_jump_hosts', lambda user_id: (
        [{'host': 'jump.example'}] if user_id == guest.id else []))
    db.session.add(SSHSession(session_id='s', user_id=guest.id, host='10.0.0.5', port=22,
                              username='u', connected=False))
    db.session.commit()
    guests = ['saved.example ssh-rsa A\n', '[jump.example]:2222 ssh-rsa B\n',
              '10.0.0.5@jump.example:2222 ssh-rsa C\n', '[10.0.0.5@jump.example:22]:2022 ssh-rsa D\n']
    lines = guests[:2] + ['owners-nas ssh-rsa E\n'] + guests[2:] + ['[owners-box]:22022 ssh-rsa F\n']
    shared = data_dir / 'known_hosts'
    shared.write_text(''.join(lines))
    kept = Account.of(late).known_hosts
    kept.parent.mkdir(parents=True)
    kept.write_text('kept\n')

    split_known_hosts()
    of_owner, of_guest = Account.of(owner).known_hosts, Account.of(guest).known_hosts
    assert of_owner.read_text() == ''.join(lines)
    assert of_guest.read_text() == ''.join(guests), 'nothing about where others connect to'
    assert kept.read_text() == 'kept\n', 'one interrupted half way goes on where it stopped'
    assert stat.S_IMODE(of_guest.stat().st_mode) == 0o600
    assert not shared.exists()
    assert (data_dir / 'known_hosts.shared').read_text() == ''.join(lines)
    of_guest.unlink()
    split_known_hosts()
    assert not of_guest.exists(), 'once'


# ── output a page does not take ─────────────────────────────────────────────

class Page:
    def __init__(self, waiting):
        self.waiting, self.closed = waiting, False
        self.queue = types.SimpleNamespace(qsize=lambda: self.waiting)

    def close(self, **_kwargs):
        self.closed = True


@pytest.fixture
def brake(monkeypatch):
    clock = types.SimpleNamespace(now=0.0)
    monkeypatch.setattr(ssh_manager.time, 'monotonic', lambda: clock.now)

    def make(**pages):
        server = types.SimpleNamespace(
            eio=types.SimpleNamespace(sockets=pages),
            manager=types.SimpleNamespace(get_participants=lambda _ns, _room: [
                (f'sid-{name}', name) for name in pages]))
        return ssh_manager.OutputBrake(types.SimpleNamespace(
            server=server,
            start_background_task=lambda task, **kwargs: task(**kwargs)), 'user_1'), clock
    return make


LIMIT = ssh_manager.OutputBrake.QUEUE_LIMIT
STALL = ssh_manager.OutputBrake.STALL_SECONDS


def test_a_reader_waits_while_a_page_is_behind(brake):
    page = Page(LIMIT)
    held, _clock = brake(phone=page)
    assert not held.engaged()
    page.waiting = LIMIT + 1
    assert held.engaged()
    page.waiting = 0
    assert not held.engaged()


def test_a_page_that_stopped_does_not_hold_up_the_others(brake):
    asleep, awake = Page(LIMIT + 1), Page(0)
    held, clock = brake(asleep=asleep, awake=awake)
    assert held.engaged()
    clock.now = STALL
    assert held.engaged() and not asleep.closed
    clock.now = STALL + 1
    assert not held.engaged()
    assert asleep.closed and not awake.closed


def test_a_slow_page_that_still_takes_output_is_kept(brake):
    slow, awake = Page(LIMIT + 50), Page(0)
    held, clock = brake(slow=slow, awake=awake)
    for _ in range(8):
        assert held.engaged()
        clock.now += STALL - 1
        slow.waiting -= 1
    assert not slow.closed


def test_the_only_page_is_waited_for(brake):
    page = Page(LIMIT + 1)
    held, clock = brake(phone=page)
    for clock.now in (0, STALL * 5):
        assert held.engaged()
    assert not page.closed


def test_a_silent_shell_keeps_no_database_connection(app, monkeypatch):
    from app.auth import register_user
    from app.models import SSHSession, db
    user, _error = register_user('owner', 'pw-123456789')
    db.session.add(SSHSession(session_id='quiet', user_id=user.id, host='h', port=22,
                              username='u', connected=True))
    db.session.commit()
    held = []

    class Channel:
        closed = False

        def recv(self, _size):
            held.append(db.session().in_transaction())
            return b''
        exit_status_ready = close = lambda self: False

    channel = Channel()
    monkeypatch.setattr(ssh_manager, 'sessions', {'quiet': {
        'connected': True, 'channel': channel, 'transport_generation': 0,
        'user_id': user.id, 'views': {}}})
    ssh_manager.read_ssh_output(
        'quiet', types.SimpleNamespace(emit=lambda *_a, **_k: None), app)
    assert held == [False]


def test_both_readers_hold_back(app, monkeypatch):
    """The plain shell's reader and a tmux view's: nothing is read meanwhile."""
    class Channel:
        closed, reads = False, 0

        def recv(self, _size):
            self.reads += 1
            return b''
        exit_status_ready = close = lambda self: False

    held = []

    class Brake:
        def __init__(self, _socketio, room):
            self.room, self.turns = room, 3

        def engaged(self):
            self.turns -= 1
            held.append((self.room, channel.reads))
            return self.turns > 0

    monkeypatch.setattr(ssh_manager, 'OutputBrake', Brake)
    monkeypatch.setattr(ssh_manager.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ssh_manager, '_retire_view', lambda *_a, **_k: None)
    channel = Channel()
    monkeypatch.setattr(ssh_manager, 'sessions', {'s': {
        'connected': True, 'channel': channel, 'transport_generation': 0, 'user_id': 1,
        'views': {'page': {'channel': channel}}}})
    ssh_manager.read_view_output('s', 'page', channel, 0, types.SimpleNamespace(), app)
    assert held == [('page', 0)] * 3 and channel.reads == 1

    from app.auth import register_user
    from app.models import SSHSession, db
    user, _error = register_user('owner', 'pw-123456789')
    db.session.add(SSHSession(session_id='s', user_id=user.id, host='h', port=22,
                              username='u', connected=True))
    db.session.commit()
    held.clear()
    channel.reads = 0
    ssh_manager.read_ssh_output(
        's', types.SimpleNamespace(emit=lambda *_a, **_k: None), app)
    assert held == [(f'user_{user.id}', 0)] * 3 and channel.reads == 1
