"""Which hosts an SSH connection may reach, and which host key it accepts."""
import ipaddress
import socket
import stat

import paramiko
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

import config
from app import connection_pool, jump_host_manager, profile_manager
from app import socket_events, ssh_manager, ssh_target
from tests.test_connection_pool import create_connection, make_pool
from tests.accounts import account


def host_key():
    public = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    blob = paramiko.Message()
    blob.add_string('ssh-ed25519')
    blob.add_string(public)
    return paramiko.Ed25519Key(data=blob.asbytes())


@pytest.fixture
def known_hosts(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    path = account().known_hosts
    path.parent.mkdir(parents=True)
    return path


class Client(paramiko.SSHClient):
    """A real client up to the network: `offers` is the key the machine behind
    (host, port) shows, and the lookup is paramiko's own."""
    offers = {}
    sockets = []

    def connect(self, hostname, port=22, sock=None, **_auth):
        Client.sockets.append(sock)
        name = hostname if port == 22 else f'[{hostname}]:{port}'
        key = Client.offers[(hostname.split('@')[0], port)]
        known = self._host_keys.get(name)
        if known is None:
            self._policy.missing_host_key(self, name, key)
        elif not self._host_keys.check(name, key):
            raise paramiko.BadHostKeyException(hostname, key, next(iter(known.values())))
        raise paramiko.AuthenticationException('far enough')

    def get_transport(self):
        return None


class JumpClient(Client):
    """Lets the jump host in, so the target is reached."""
    def connect(self, hostname, port=22, **kwargs):
        try:
            super().connect(hostname, port=port, **kwargs)
        except paramiko.AuthenticationException:
            if hostname.startswith('jump'):
                self.is_jump = True
                return
            raise

    def get_transport(self):
        class Transport:
            set_keepalive = staticmethod(lambda _seconds: None)
            open_channel = staticmethod(lambda *_a: 'channel')
        return Transport() if getattr(self, 'is_jump', False) else None


@pytest.fixture
def network(known_hosts, monkeypatch):
    monkeypatch.setattr(paramiko, 'SSHClient', JumpClient)
    monkeypatch.setattr(Client, 'offers', {})
    monkeypatch.setattr(Client, 'sockets', [])
    return Client


def connect(host, port=22, **jump):
    _result, error = ssh_manager._build_transport(
        host, port, 'root', **{'account': account(), 'password': 'pw', **jump})
    return error


def via(jump_host):
    return {'proxy_jump_host': jump_host, 'proxy_jump_username': 'root',
            'proxy_jump_password': 'pw'}


REACHED = 'Authentication failed - invalid credentials'


# ── CMD-1: what counts as a host ────────────────────────────────────────────

BAD_HOSTS = ['fe80::1%eth0 other.example', 'fe80::1%eth0;id', 'fe80::1%eth0\nhost',
             'fe80::1%', 'fe80::1%' + 'x' * 33, 'a b', '-lead', '', None, 5]


@pytest.mark.parametrize('host', BAD_HOSTS)
def test_every_way_in_refuses_a_host_that_is_not_one(app, host):
    assert not ssh_target.is_valid_host(host)
    if not isinstance(host, str):
        return
    assert socket_events._validate_ssh_params(account(), host, 22, 'root')[3]
    profile, error = profile_manager._validate_profile_payload(1, {
        'name': 'n', 'host': host, 'username': 'root', 'auth_type': 'password'})
    assert profile is None and error
    jump, error = jump_host_manager.add_jump_host(1, 'n', host, 22, 'root', 'password')
    assert jump is None and error in ('Invalid host format', 'Missing required fields')


@pytest.mark.parametrize('host', [
    'example.com', '192.0.2.1', '2001:db8::1', 'fe80::1%eth0', 'fe80::1%br-lan.7'])
def test_ordinary_hosts_and_interface_zones_are_accepted(host):
    assert ssh_target.is_valid_host(host)
    assert socket_events._validate_ssh_params(account(), host, 22, 'root')[3] is None


@pytest.mark.parametrize('host', ['192.0.2.1', 'my-host.example', 'fe80::1%br-lan.7'])
def test_the_tmux_name_made_from_a_host_is_a_plain_word(monkeypatch, host):
    from tests.test_ssh_manager import install_ssh_clients
    clients = install_ssh_clients(monkeypatch, None)
    result, error = ssh_manager._build_transport(
        host, 22, 'first.last-x', account=account(), password='pw', use_tmux=True)
    assert error is None and clients
    assert ssh_manager.TMUX_SESSION_NAME_RE.match(result['tmux_session_name'])
    assert " -s 'a b'" in ssh_manager.build_tmux_command('a b', None)


# ── NET-1: BLOCK_INTERNAL_SSH and the Tailscale range ───────────────────────

@pytest.mark.parametrize('address, internal', [
    ('100.64.0.1', True), ('100.127.255.254', True), ('::ffff:100.64.0.1', True),
    ('fd7a:115c:a1e0::1', True), ('100.63.255.255', False), ('100.128.0.1', False)])
def test_the_tailnet_is_internal_except_to_a_tailscale_login(monkeypatch, address, internal):
    monkeypatch.setattr(config, 'BLOCK_INTERNAL_SSH', True)
    monkeypatch.setattr(socket, 'getaddrinfo',
                        lambda *a, **k: [(0, 1, 6, '', (address, 22))])
    monkeypatch.setattr(ssh_target, '_own_address_towards',
                        lambda *_a: ipaddress.ip_address('198.51.100.9'))
    monkeypatch.setattr(socket, 'socket', Sockets())
    assert bool(socket_events._validate_ssh_params(account(), address, 22, 'root')[3]) is internal
    assert not ssh_target.address_refusal(account(), address, allow_tailnet=True)
    for host in ('name.example', address):
        assert ssh_target.open_checked_socket(account(), host, 22, 1, allow_tailnet=True)
        if internal:
            with pytest.raises(ssh_target.TargetRefused):
                ssh_target.open_checked_socket(account(), host, 22, 1)
        else:
            assert ssh_target.open_checked_socket(account(), host, 22, 1)


def test_a_tailscale_login_opens_nothing_else_internal():
    for address in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '::1'):
        assert ssh_target.ip_is_internal(ipaddress.ip_address(address), allow_tailnet=True)


# ── NET-2: the address that was checked is the address that is used ─────────

class Sockets:
    """Stands in for socket.socket: records where a connection went."""
    def __init__(self, refuse=()):
        self.opened, self.refuse = [], refuse

    def __call__(self, _family, kind, *_protocol):
        outer = self

        class Socket:
            settimeout = close = __exit__ = lambda self, *_a: None
            __enter__ = lambda self: self
            getsockname = lambda self: ('198.51.100.9', 0)

            def connect(self, address):
                if kind == socket.SOCK_DGRAM:
                    return  # asks for the way there, opens nothing
                outer.opened.append(address[0])
                if address[0] in outer.refuse:
                    raise ConnectionRefusedError()
        return Socket()


@pytest.fixture
def blocked(network, monkeypatch):
    """BLOCK_INTERNAL_SSH on, a name whose address changes after one lookup."""
    monkeypatch.setattr(config, 'BLOCK_INTERNAL_SSH', True)
    lookups = []

    def answers(*addresses):
        def getaddrinfo(host, port, *_a, **_k):
            lookups.append(host)
            found = addresses[min(len(lookups), len(addresses)) - 1]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, port))
                    for address in found]
        monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
        return lookups
    return answers


def test_a_name_that_changes_after_the_check_does_not_move_the_connection(
        network, blocked, monkeypatch):
    lookups = blocked(['192.0.2.1', '192.0.2.2'], ['127.0.0.1'])
    monkeypatch.setattr(ssh_target, 'ip_is_internal',
                        lambda address, _tailnet=False: address.is_loopback)
    sockets = Sockets(refuse={'192.0.2.1'})
    monkeypatch.setattr(socket, 'socket', sockets)
    network.offers[('moving.example', 22)] = host_key()
    assert connect('moving.example') == REACHED
    assert lookups == ['moving.example']
    assert sockets.opened == ['192.0.2.1', '192.0.2.2'], 'the next address is tried'
    assert network.sockets[0] is not None

    # The next connection of the same name -- a reconnect builds one the same
    # way, with no check before it -- meets the changed address and stops.
    assert connect('moving.example') == ssh_target.INTERNAL_ADDRESS_ERROR
    assert connect('target.example', **via('moving.example')) == \
        ssh_target.INTERNAL_ADDRESS_ERROR
    assert create_connection(make_pool(), host='moving.example', password='pw') == \
        (None, ssh_target.INTERNAL_ADDRESS_ERROR)
    assert sockets.opened == ['192.0.2.1', '192.0.2.2']


# ── transport-15: a changed host key says so ────────────────────────────────

def test_a_changed_key_is_named_with_the_host_and_both_fingerprints(network, known_hosts):
    old, new = host_key(), host_key()
    network.offers[('web.example', 2222)] = old
    assert connect('web.example', 2222) == REACHED
    network.offers[('web.example', 2222)] = new

    pool_id, pool_error = create_connection(
        make_pool(), account=account(), host='web.example', port=2222, password='pw')
    for error in (connect('web.example', 2222), pool_error):
        assert 'server web.example:2222 has changed' in error
        assert old.fingerprint in error and new.fingerprint in error
        assert error.details == {
            'code': 'host_key_changed', 'host': 'web.example', 'port': 2222,
            'jump_host': False, 'known_hosts': 'users/user_1/known_hosts',
            'stored': old.fingerprint, 'offered': new.fingerprint}
    assert pool_id is None
    assert new.get_base64() not in known_hosts.read_text()


def test_a_changed_jump_host_key_names_the_jump_host(network):
    network.offers.update({('jump.example', 22): host_key(), ('10.0.0.5', 22): host_key()})
    assert connect('10.0.0.5', **via('jump.example')) == REACHED
    network.offers[('jump.example', 22)] = host_key()
    error = connect('10.0.0.5', **via('jump.example'))
    assert 'jump host jump.example:22 has changed' in error
    assert error.details['jump_host'] is True


def test_the_page_and_the_audit_log_get_the_changed_key(app, monkeypatch):
    from tests.test_command_set_socket_events import create_socket_user
    old, new = host_key(), host_key()
    refusal = paramiko.BadHostKeyException('web.example', new, old)
    monkeypatch.setattr(
        ssh_manager, 'create_ssh_connection',
        lambda **_k: (None, ssh_manager.HostKeyChanged(refusal, account(), 'web.example', 22)))
    monkeypatch.setattr(
        connection_pool.temp_connection_pool, 'create_connection',
        lambda **_k: (None, ssh_manager.HostKeyChanged(refusal, account(), 'web.example', 22)))
    audited, emitted = [], []
    monkeypatch.setattr(socket_events, 'log_ssh_connection',
                        lambda *a, **k: audited.append((a[1], a[3])))
    monkeypatch.setattr(socket_events, 'emit',
                        lambda name, payload=None, **k: emitted.append((name, payload)))
    _user, sid = create_socket_user(app, 'hostkey_user')
    form = {'host': 'web.example', 'port': 22, 'username': 'root', 'password': 'pw'}
    with app.test_request_context('/socket.io'):
        from flask import request
        request.sid = sid
        socket_events.handle_ssh_connect({**form, 'client_request_id': 'r1'})
        socket_events.handle_quick_connect(form)
    replies = {name: payload for name, payload in emitted if name.endswith('error')}
    assert set(replies) == {'ssh_error', 'quick_connect_error'}
    for payload in replies.values():
        assert payload['code'] == 'host_key_changed'
        assert (payload['stored'], payload['offered']) == (old.fingerprint, new.fingerprint)
    assert replies['ssh_error']['client_request_id'] == 'r1'
    assert audited == [('web.example', False)] * 2


# ── transport-17: two first connections at once ─────────────────────────────

def test_two_first_connections_at_once_store_both_keys(known_hosts):
    first, _ = ssh_manager.host_key_client(account(), 'a.example', 22)
    second, _ = ssh_manager.host_key_client(account(), 'b.example', 22)
    keys = {'a.example': host_key(), 'b.example': host_key()}
    first._policy.missing_host_key(first, 'a.example', keys['a.example'])
    second._policy.missing_host_key(second, 'b.example', keys['b.example'])
    stored = paramiko.HostKeys(str(known_hosts))
    assert all(stored.check(name, key) for name, key in keys.items())
    assert stat.S_IMODE(known_hosts.stat().st_mode) == 0o600
    assert [path.name for path in known_hosts.parent.iterdir()] == ['known_hosts']


def test_a_different_key_stored_meanwhile_is_not_replaced(known_hosts):
    first, _ = ssh_manager.host_key_client(account(), 'a.example', 22)
    second, _ = ssh_manager.host_key_client(account(), 'a.example', 22)
    key = host_key()
    first._policy.missing_host_key(first, 'a.example', key)
    with pytest.raises(paramiko.BadHostKeyException):
        second._policy.missing_host_key(second, 'a.example', host_key())
    assert paramiko.HostKeys(str(known_hosts)).check('a.example', key)


# ── PIN-NAME: the name a key is stored under ────────────────────────────────

def test_capitals_do_not_make_a_known_host_unknown(network, known_hosts):
    network.offers[('web.example', 22)] = host_key()
    assert connect('Web.Example') == REACHED
    network.offers[('web.example', 22)] = host_key()
    assert 'has changed' in connect('WEB.example')
    assert known_hosts.read_text().split()[0] == 'web.example'


@pytest.mark.parametrize('port, line', [(22, 'Web.Example'), (2222, '[Web.Example]:2222')])
def test_a_key_stored_in_mixed_case_still_binds(network, known_hosts, port, line):
    key = host_key()
    known_hosts.write_text(f'{line} {key.get_name()} {key.get_base64()}\n')
    before = known_hosts.read_text()
    network.offers[('web.example', port)] = key
    assert connect('web.example', port) == REACHED
    assert connect('Web.Example', port) == REACHED
    assert known_hosts.read_text() == before, 'a known host is not learned again'
    network.offers[('web.example', port)] = host_key()
    assert 'has changed' in connect('web.example', port)


def test_one_address_behind_two_jump_hosts_is_two_machines(network, known_hosts):
    network.offers.update({(name, 22): host_key() for name in
                           ('jump-a.example', 'jump-b.example', '10.0.0.5')})
    assert connect('10.0.0.5', **via('jump-a.example')) == REACHED
    network.offers[('10.0.0.5', 22)] = host_key()
    assert connect('10.0.0.5', **via('jump-b.example')) == REACHED
    assert connect('10.0.0.5') == REACHED
    assert 'has changed' in connect('10.0.0.5', **via('Jump-A.example'))


def test_a_target_stored_without_its_jump_host_still_binds(network, known_hosts):
    key = host_key()
    known_hosts.write_text(f'10.0.0.5 {key.get_name()} {key.get_base64()}\n')
    network.offers.update({('jump.example', 22): host_key(), ('10.0.0.5', 22): host_key()})
    assert 'has changed' in connect('10.0.0.5', **via('jump.example'))
    network.offers[('10.0.0.5', 22)] = key
    assert connect('10.0.0.5', **via('jump.example')) == REACHED


# ── ACC-5: an account revoked while its connection opens ────────────────────

@pytest.mark.parametrize('ending', ['lock', 'delete'])
def test_a_connection_that_was_opening_does_not_outlive_the_account(
        app, monkeypatch, ending):
    from types import SimpleNamespace
    from app import user_lifecycle
    from app.auth import register_user
    from app.models import SSHSession

    register_user('boss', 'password123')
    user, _ = register_user('leaver', 'password123')
    user_id = user.id
    closed, sent = [], []

    def build(*_a, **_k):
        if ending == 'lock':
            user_lifecycle.revoke_user_access(user_id, SimpleNamespace(server=None))
        elif ending == 'delete':
            user_lifecycle.delete_user_account(user, SimpleNamespace(server=None))
        return {'client': SimpleNamespace(close=lambda: closed.append('client')),
                'channel': None, 'bastion_client': None, 'use_tmux': False,
                'tmux_session_name': None}, None

    monkeypatch.setattr(ssh_manager, '_build_transport', build)
    monkeypatch.setattr(ssh_manager, 'send_ssh_input',
                        lambda *a, **k: sent.append(a) or (True, None))
    monkeypatch.setattr(ssh_manager, 'sessions', {})
    session_id, error = ssh_manager.create_ssh_connection(
        'web.example', 22, 'root', password='pw', account=account(user_id),
        startup_commands='uptime')
    assert (session_id, error) == (None, 'Connection failed')
    assert closed == ['client'] and sent == [] and ssh_manager.sessions == {}
    assert SSHSession.query.count() == 0

    if ending == 'lock':
        # Unlocked again, the account connects as before.
        ending = 'nothing'
        session_id, error = ssh_manager.create_ssh_connection(
            'web.example', 22, 'root', password='pw', account=account(user_id))
        assert error is None and list(ssh_manager.sessions) == [session_id]
        ssh_manager.sessions.clear()


def test_a_quick_connection_that_was_opening_does_not_outlive_the_account(
        app, monkeypatch):
    from tests.test_connection_pool import FakeSSHClient
    pool = make_pool()
    client = FakeSSHClient()

    def connect_while_revoked(**_kwargs):
        with ssh_manager.sessions_lock:
            ssh_manager.note_revocation(7)
    client.connect = connect_while_revoked
    monkeypatch.setattr(connection_pool.paramiko, 'SSHClient', lambda: client)
    assert create_connection(pool, password='pw') == (None, 'Connection failed')
    assert client.closed and pool.connections == {}
