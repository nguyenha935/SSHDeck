"""Each account's own tailnet: who reaches which machine, and through what.

A stand-in for tailscaled (tests/fixtures/fake_tailscaled.py) runs as the real
one does, a process per account that is asked over its Unix socket. The machines
of the tailnets are SSH servers in this process that answer as Tailscale SSH.
"""
import json
import os
import socket
import stat
import sys
import threading
import time
import types
from pathlib import Path

import paramiko
import pytest
from flask import g

import config
from app import (connection_pool, ssh_manager, ssh_target, tailscale_ssh, user_lifecycle,
                 user_tailscale)
from app.ssh_target import PRIVATE_NETWORK_ERROR, Account
from tests.accounts import account, give_folders
from tests.test_connection_pool import make_pool
from tests.test_private_network import host_key, tailscale_host  # noqa: F401

AN = Account(2, 'an')
BINH = Account(3, 'binh')
ADMIN = Account(1, 'admin', is_admin=True)
NAS = '100.101.4.7'

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='tailscaled is used on Linux only')


class Tailscale:
    """The stand-in, and the tailnets it shows."""

    def __init__(self, folder):
        self.folder = folder
        self.tailnets = {}
        program = folder / 'tailscaled'
        source = Path(__file__).parent / 'fixtures' / 'fake_tailscaled.py'
        program.write_text(f'#!{sys.executable}\n{source.read_text()}')
        program.chmod(0o755)
        (folder / 'log.jsonl').touch()
        self.write()

    def write(self):
        draft = self.folder / 'world.tmp'
        draft.write_text(json.dumps(self.tailnets))
        draft.replace(self.folder / 'world.json')

    def change(self, user_id, **tailnet):
        self.tailnets.setdefault(str(user_id), {}).update(tailnet)
        self.write()

    def log(self, user_id, what):
        entries = map(json.loads, (self.folder / 'log.jsonl').read_text().splitlines())
        return [entry[what] for entry in entries
                if entry['account'] == str(user_id) and what in entry]


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    give_folders(tmp_path / 'data', monkeypatch, 1, 2, 3)
    monkeypatch.setattr(config, 'SSH_CONNECT_TIMEOUT', 3)
    monkeypatch.setattr(config, 'USER_TAILSCALE_MAX', 5)
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', False)
    monkeypatch.setattr(user_tailscale, 'POLL_SECONDS', 0.05)
    monkeypatch.setattr(ssh_target, '_revocations', {})
    return tmp_path / 'data'


@pytest.fixture
def told(monkeypatch):
    """What the pages of the accounts are told."""
    events = []
    monkeypatch.setattr('app.socketio.emit',
                        lambda name, data, room: events.append((name, room, data['state'])))
    return events


@pytest.fixture
def tailscale(tmp_path, monkeypatch, told):
    (tmp_path / 'bin').mkdir()
    stand_in = Tailscale(tmp_path / 'bin')
    monkeypatch.setenv('PATH', f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(user_tailscale, '_nodes', {})
    yield stand_in
    for user_id in list(user_tailscale._nodes):
        user_tailscale.stop(user_id)


def until(what, seconds=10):
    deadline = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < deadline, 'it did not happen'
        time.sleep(0.05)


def joined(tailscale, user_id, **machines):
    """Sign an account in to a tailnet with these machines."""
    tailscale.change(user_id, visited=True, machines=machines)
    user_tailscale.sign_in(user_id, f'user{user_id}')
    until(lambda: user_tailscale.describe(user_id)['state'] == 'on')


def ssh(account, host, port=22, **login):
    login = login or {'password': 'anything'}
    result, error = ssh_manager._build_transport(host, port, 'root', account=account, **login)
    if result:
        result['client'].close()
        if result['bastion_client']:
            result['bastion_client'].close()
    return result, error


# ── signing in and out ──────────────────────────────────────────────────────

def test_an_account_signs_in_on_tailscales_own_page(tailscale, told, data_dir):
    assert user_tailscale.describe(2)['state'] == 'off'
    tailscale.change(2, machines={'nas': {'ip': NAS, 'port': 1, 'ssh': True},
                                  'laptop': {'ip': '100.101.4.8', 'port': 1, 'online': False},
                                  'build': {'ip': '100.101.4.9', 'port': 1}})
    waiting = user_tailscale.sign_in(2, 'Nguyễn An')
    assert waiting['state'] == 'signing_in'
    assert waiting['login'] == 'https://login.tailscale.com/a/0123'
    assert not user_tailscale.is_signed_in(2)
    tailscale.change(2, visited=True)
    until(lambda: told)
    assert told == [('tailscale_changed', 'user_2', 'on')]
    shown = user_tailscale.describe(2)
    assert 'login' not in shown
    assert (shown['account'], shown['hostname']) == ('an@example.com', 'sshdeck-an')
    assert [(m['name'], m['address'], m['online'], m['ssh']) for m in shown['machines']] == [
        ('build', '100.101.4.9', True, False), ('nas', NAS, True, True),
        ('laptop', '100.101.4.8', False, False)]
    folder = data_dir / 'users' / 'user_2' / 'tailscale'
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / 'tailnet.json').stat().st_mode) == 0o600


def test_the_tailnet_cannot_come_back_through_it(tailscale, monkeypatch):
    """Each start says so again, before anything else; and the process does not
    get this one's environment."""
    monkeypatch.setenv('SECRET_KEY', 'x' * 32)
    joined(tailscale, 2)
    user_tailscale.stop(2)
    user_tailscale.refresh(2)
    first, name, again = tailscale.log(2, 'prefs')
    assert first == again
    for setting, value in {'ShieldsUp': True, 'RemoteConfig': False, 'RunSSH': False,
                           'RunWebClient': False, 'RouteAll': False}.items():
        assert (first[setting], first[f'{setting}Set']) == (value, True)
    assert name['Hostname'] == 'sshdeck-user2'
    for environment in tailscale.log(2, 'environment'):
        assert set(environment) <= {'HOME', 'PATH', 'LC_CTYPE', 'TS_PARENT_DEATH_FD',
                                    'TS_DISABLE_PORTMAPPER', 'TS_USE_CACHED_NETMAP',
                                    'http_proxy', 'https_proxy', 'no_proxy',
                                    'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY'}
    assert all('--tun=userspace-networking' in started
               for started in tailscale.log(2, 'started'))


def test_a_machine_its_administrator_must_let_in(tailscale, told):
    tailscale.change(2, unapproved=True, machines={})
    user_tailscale.sign_in(2, 'an')
    tailscale.change(2, visited=True)
    until(lambda: told)
    assert user_tailscale.describe(2)['state'] == 'approval'
    tailscale.change(2, unapproved=False)
    until(lambda: len(told) == 2)
    assert told[-1][2] == 'on'


def test_a_machine_still_to_be_let_in_when_the_server_restarted(tailscale, told):
    tailscale.change(2, unapproved=True, visited=True, machines={})
    assert user_tailscale.sign_in(2, 'an')['state'] == 'approval'
    user_tailscale.stop(2)
    assert user_tailscale.describe(2)['state'] == 'off'
    assert user_tailscale.sign_in(2, 'an')['state'] == 'approval'
    user_tailscale.cancel_sign_in(2)
    assert 'logout' in tailscale.log(2, 'post')


def test_a_login_that_is_called_off_leaves_nothing(tailscale, data_dir):
    user_tailscale.sign_in(2, 'an')
    process = user_tailscale._nodes[2].process
    user_tailscale.cancel_sign_in(2)
    assert user_tailscale.describe(2)['state'] == 'off'
    assert process.poll() is not None
    assert not (data_dir / 'users' / 'user_2' / 'tailscale').exists()


def test_a_login_nobody_makes_ends_by_itself(tailscale, told, monkeypatch):
    monkeypatch.setattr(user_tailscale, 'SIGN_IN_SECONDS', 0)
    user_tailscale.sign_in(2, 'an')
    until(lambda: told)
    assert told == [('tailscale_changed', 'user_2', 'off')]
    assert user_tailscale._nodes == {}


def test_an_ended_login_is_said_and_can_be_made_again(tailscale, told):
    joined(tailscale, 2, nas={'ip': NAS, 'port': 1})
    tailscale.change(2, ended=True, visited=False)
    _result, error = ssh(AN, 'nas')
    assert error is user_tailscale.SIGNED_OUT
    assert user_tailscale.describe(2)['state'] == 'signed_out'
    assert user_tailscale.sign_in(2, 'an')['state'] == 'signing_in'
    user_tailscale.cancel_sign_in(2)
    assert user_tailscale.describe(2)['state'] == 'signed_out'
    assert user_tailscale.describe(2)['account'] == 'an@example.com'
    user_tailscale.sign_in(2, 'an')
    told.clear()
    tailscale.change(2, ended=False, visited=True)
    until(lambda: told)
    assert user_tailscale.describe(2)['state'] == 'on'


def test_signing_out_tells_tailscale_and_erases(tailscale, data_dir):
    joined(tailscale, 2)
    user_tailscale.stop(2)
    assert user_tailscale.sign_out(2) is True
    assert 'logout' in tailscale.log(2, 'post')
    assert user_tailscale._nodes == {}
    assert not (data_dir / 'users' / 'user_2' / 'tailscale').exists()


def test_signing_out_says_when_tailscale_was_not_told(tailscale, data_dir):
    joined(tailscale, 2)
    user_tailscale.stop(2)
    (tailscale.folder / 'broken').touch()
    assert user_tailscale.sign_out(2) is False
    assert not (data_dir / 'users' / 'user_2' / 'tailscale').exists()


# ── who reaches what ────────────────────────────────────────────────────────

@pytest.mark.parametrize('login', [{'password': 'anything'}, {'auth_type': 'tailscale'}])
@pytest.mark.parametrize('host', ['nas', 'NAS.', 'nas.tail0123.ts.net', NAS])
def test_an_account_reaches_its_own_machine(tailscale, tailscale_host, host, login):  # noqa: F811
    """With no right to the server's networks nor to its Tailscale identity."""
    joined(tailscale, 2, nas={'ip': NAS, 'port': tailscale_host.port})
    result, error = ssh(AN, host, **login)
    assert error is None
    assert (result['own_tailnet'], result['private_network'], result['shared_identity']) == \
        (True, False, False)
    assert tailscale_host.logins == ['root']


def test_a_tailnet_is_its_own_accounts_alone(tailscale, tailscale_host):  # noqa: F811
    joined(tailscale, 2, nas={'ip': NAS, 'port': tailscale_host.port})
    for host in ('nas', NAS):
        assert ssh(BINH, host)[1] is PRIVATE_NETWORK_ERROR
    # The same address and name in a tailnet of one's own are another machine.
    joined(tailscale, 3, nas={'ip': NAS, 'port': 1})
    assert ssh(BINH, 'nas')[1] == 'Network error - could not reach host'
    assert tailscale_host.logins == []
    assert user_tailscale._nodes[2].process.pid != user_tailscale._nodes[3].process.pid


@pytest.mark.parametrize('login', [{'password': 'anything'}, {'auth_type': 'tailscale'}])
@pytest.mark.parametrize('host', ['100.64.0.10', 'homeserver', 'sshdeck-an'])
def test_what_is_not_in_it_is_not_tried_in_the_servers(tailscale, monkeypatch, host, login):
    """The server may have a tailnet itself, with the same kinds of address."""
    joined(tailscale, 2)
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *_a, **_kw: pytest.fail('looked up'))
    _result, error = ssh(AN, host, **login)
    assert error.details == {'code': 'tailscale_absent', 'host': host}


def test_an_account_with_the_right_still_reaches_the_servers_networks(tailscale, monkeypatch):
    joined(tailscale, 1, nas={'ip': NAS, 'port': 1})
    assert ssh_target.open_checked_socket(ADMIN, 'homeserver', 22, 1) is None
    # But not with a login the server's own Tailscale would answer for.
    refusal = tailscale_ssh.validate_tailscale_ssh_access(ADMIN, 'homeserver', 'root')
    assert refusal and ssh(ADMIN, 'homeserver', auth_type='tailscale')[1].details['code'] == \
        'tailscale_absent'
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', True)
    assert ssh_target.open_checked_socket(ADMIN, 'homeserver', 22, 1, allow_tailnet=True) is None


def test_a_machine_it_knows_is_never_looked_for_elsewhere(tailscale):
    """Not even for an administrator, when the tailnet cannot be asked."""
    joined(tailscale, 1, nas={'ip': NAS, 'port': 1})
    user_tailscale.stop(1)
    (tailscale.folder / 'broken').touch()
    with pytest.raises(user_tailscale.NotReached) as failure:
        ssh_target.open_checked_socket(ADMIN, 'nas', 22, 1)
    assert failure.value.error is user_tailscale.NO_ANSWER
    assert ssh_target.open_checked_socket(ADMIN, 'other', 22, 1) is None


def test_a_connection_by_the_servers_own_network_is_closed(tailscale, tailscale_host,  # noqa: F811
                                                           monkeypatch):
    """tailscaled connects from there when the machine leaves the tailnet between
    its own check and the connection, and the tailnet's owner decides when."""
    monkeypatch.setattr(user_tailscale, 'is_tailnet_address', lambda _address: True)
    machine = {'ip': '127.0.0.1', 'port': tailscale_host.port}
    joined(tailscale, 2, nas=machine)
    assert user_tailscale.connect(2, 'nas', 22, 3).recv(4) == b'SSH-'
    before = len(tailscale_host.sides)
    tailscale.change(2, leaks=True)
    with pytest.raises(ConnectionError, match='not in the tailnet'):
        user_tailscale.connect(2, 'nas', tailscale_host.port, 3)
    until(lambda: len(tailscale_host.sides) == before + 1)  # it did go that way
    assert len(user_tailscale._nodes[2].sockets) <= 1


def test_a_machine_that_just_left_is_not_reached(tailscale):
    joined(tailscale, 2, nas={'ip': NAS, 'port': 1, 'gone': True})
    with pytest.raises(ConnectionError, match='no way to'):
        user_tailscale.connect(2, 'nas', 22, 3)


@pytest.mark.parametrize('address, field', [
    ('100.64.0.10', '0A004064:0016'), ('127.0.0.1', '0100007F:0016'),
    ('fd7a:115c:a1e0::1', '5C117AFD0000E0A10000000001000000:0016'),
    ('10.0.0.5', '0000000000000000FFFF00000500000A:0016')])
def test_the_kernels_way_to_write_an_address(address, field):
    """As a little-endian machine writes it, which the supported ones are."""
    import ipaddress
    assert user_tailscale._kernel_address(field) == (ipaddress.ip_address(address), 22)


def test_a_jump_host_and_file_transfers_go_through_it_too(tailscale, tailscale_host,  # noqa: F811
                                                         monkeypatch):
    joined(tailscale, 2, nas={'ip': NAS, 'port': tailscale_host.port})
    pool = make_pool()
    connection, error = pool.create_connection('nas', 22, 'root', account=AN, password='x')
    assert error is None and pool.connections[connection]['own_tailnet'] is True
    pool.close_connection(connection)
    leads_back = []
    real = ssh_manager.leads_back_here
    monkeypatch.setattr(ssh_manager, 'leads_back_here',
                        lambda client: leads_back.append(real(client)) or leads_back[-1])
    ssh(AN, '10.0.0.5', password='x', proxy_jump_host='nas', proxy_jump_port=22,
        proxy_jump_username='root', proxy_jump_password='x')
    assert tailscale_host.logins == ['root', 'root']
    assert leads_back == [False]


@pytest.fixture
def checking_host(host_key, monkeypatch):  # noqa: F811
    """A Tailscale SSH server whose rules want each login confirmed: it says
    where, and answers once `confirm` is called."""
    page = 'https://login.tailscale.com/a/l0123456789'
    decided, answers = threading.Event(), []

    class Server(paramiko.ServerInterface):
        banner = f'# Tailscale SSH requires an additional check.\r\n# To authenticate, visit: {page}\r\n'

        def get_banner(self):
            return self.banner, 'en'

        def get_allowed_auths(self, _username):
            return 'none'

        def check_auth_none(self, _username):
            decided.wait(5)
            return paramiko.AUTH_SUCCESSFUL if answers else paramiko.AUTH_FAILED

    ours, theirs = socket.socketpair()
    ours = user_tailscale.TailnetSocket(fileno=ours.detach())
    side = paramiko.Transport(theirs)
    side.local_version = 'SSH-2.0-Tailscale'
    side.add_server_key(host_key)
    host = types.SimpleNamespace(server=Server, page=page, decided=decided)
    host.confirm = lambda: (answers.append(True), decided.set())
    host.start = lambda: side.start_server(server=Server(), event=threading.Event())
    monkeypatch.setattr(user_tailscale, 'may_have', lambda *_args: True)
    monkeypatch.setattr(user_tailscale, 'connect', lambda *_args: ours)
    yield host
    decided.set()
    side.close()


def test_a_login_tailscale_wants_confirmed_waits_for_it(checking_host, monkeypatch):
    """As a new tailnet's rules do. Longer than any other login may take."""
    monkeypatch.setattr(config, 'SSH_CONNECT_TIMEOUT', 1)
    monkeypatch.setattr(ssh_manager, 'probe_target_capabilities', lambda _transport: 1 / 0)
    checking_host.start()
    asked = []

    def on_progress(stage, **details):
        asked.append((stage, details))
        threading.Timer(1.5, checking_host.confirm).start()
    _result, error = ssh_manager._build_transport(
        'nas', 22, 'root', account=AN, auth_type='tailscale', on_progress=on_progress)
    assert asked == [('tailscale_confirm', {'host': 'nas', 'page': checking_host.page})]
    assert error == 'Connection failed'  # from the division above: it was let in


def test_a_confirmation_nobody_gives_ends(checking_host, monkeypatch):
    monkeypatch.setattr(ssh_manager, 'TAILSCALE_CONFIRM_SECONDS', 0.3)
    checking_host.start()
    began = time.monotonic()
    _result, error = ssh_manager._build_transport(
        'nas', 22, 'root', account=AN, auth_type='tailscale')
    assert time.monotonic() - began < 2.5
    assert error.details['code'] == 'tailscale_refused'


def test_why_tailscale_refused_is_passed_on(checking_host):
    checking_host.server.banner = 'tailscale: tailnet policy does not permit you\x1b[31m\r\n'
    checking_host.decided.set()
    checking_host.start()
    asked = []
    _result, error = ssh_manager._build_transport(
        'nas', 22, 'root', account=AN, auth_type='tailscale',
        on_progress=lambda *args, **kwargs: asked.append(args))
    assert error.details == {'code': 'tailscale_refused', 'host': 'nas',
                             'said': 'tailscale: tailnet policy does not permit you [31m'}
    assert asked == []


@pytest.mark.parametrize('banner', [
    'visit https://login.tailscale.com.evil.example/a/1', 'visit http://login.tailscale.com/a/1',
    'visit javascript:alert(1)', b'\xff\xfe', None])
def test_only_tailscales_own_page_is_offered(banner):
    """The banner is whatever the machine on the other side writes."""
    assert not ssh_manager._TAILSCALE_PAGE_RE.search(ssh_manager._one_line(banner))


def test_a_profile_for_a_machine_of_ones_own_connects_in_one_tap(tailscale):
    profile = {'auth_type': 'tailscale', 'host': 'nas', 'username': 'root'}
    assert not tailscale_ssh.profile_is_authorized_for_launch(AN, profile)
    joined(tailscale, 2, nas={'ip': NAS, 'port': 1})
    assert tailscale_ssh.profile_is_authorized_for_launch(AN, profile)
    assert not tailscale_ssh.profile_is_authorized_for_launch(BINH, profile)
    assert not tailscale_ssh.profile_is_authorized_for_launch(
        AN, {**profile, 'host': 'server.example.com'})


# ── the processes ───────────────────────────────────────────────────────────

def test_an_unused_one_rests_and_wakes_when_needed(tailscale, tailscale_host,  # noqa: F811
                                                   monkeypatch):
    joined(tailscale, 2, nas={'ip': NAS, 'port': tailscale_host.port})
    connection = user_tailscale.connect(2, 'nas', 22, 3)
    monkeypatch.setattr(user_tailscale, 'IDLE_SECONDS', 0)
    process = user_tailscale._nodes[2].process
    user_tailscale.stop_unused()
    assert process.poll() is None, 'ended under an open connection'
    connection.close()
    time.sleep(0.01)
    user_tailscale.stop_unused()
    assert process.poll() is not None and user_tailscale._nodes == {}
    assert user_tailscale.describe(2)['machines'][0]['name'] == 'nas'
    assert user_tailscale.connect(2, 'nas', 22, 3).recv(4) == b'SSH-'


def test_the_limit_ends_an_unused_one_and_spares_the_others(tailscale, tailscale_host,  # noqa: F811
                                                            monkeypatch):
    monkeypatch.setattr(config, 'USER_TAILSCALE_MAX', 1)
    joined(tailscale, 2, nas={'ip': NAS, 'port': tailscale_host.port})
    connection = user_tailscale.connect(2, 'nas', 22, 3)
    with pytest.raises(user_tailscale.NotReached) as failure:
        user_tailscale.sign_in(3, 'binh')
    assert failure.value.error is user_tailscale.BUSY
    connection.close()
    user_tailscale.sign_in(3, 'binh')
    assert list(user_tailscale._nodes) == [3]


def test_it_ends_with_this_process(tailscale):
    """The pipe closes however this process ends."""
    joined(tailscale, 2)
    node = user_tailscale._nodes[2]
    os.close(node.leash)
    node.leash = None
    until(lambda: node.process.poll() is not None)
    # And one that ended is started again.
    assert user_tailscale.refresh(2)['state'] == 'on'
    assert user_tailscale._nodes[2] is not node


def test_one_start_for_many_at_once(tailscale):
    joined(tailscale, 2)
    user_tailscale.stop(2)
    threads = [threading.Thread(target=user_tailscale.refresh, args=(2,)) for _ in range(6)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(tailscale.log(2, 'started')) == 2
    assert user_tailscale._nodes[2].holds == 0


def test_a_server_that_offers_none(tailscale, monkeypatch):
    joined(tailscale, 2, nas={'ip': NAS, 'port': 1})
    monkeypatch.setattr(config, 'USER_TAILSCALE_MAX', 0)
    assert user_tailscale.describe(2) == {'state': 'unavailable'}
    assert ssh(AN, 'nas')[1] is PRIVATE_NETWORK_ERROR
    with pytest.raises(user_tailscale.NotReached) as failure:
        user_tailscale.sign_in(2, 'an')
    assert failure.value.error is user_tailscale.OFF


# ── an account that leaves, or is made to ───────────────────────────────────

@pytest.fixture
def two_users(app, tailscale, monkeypatch):
    """A signed-in browser of each of two real accounts."""
    from app import socketio
    from app.auth import register_user
    # The app has a data folder of its own, and its pages' real `emit`.
    monkeypatch.undo()
    monkeypatch.setattr(config, 'DATA_DIR', Path(os.environ['DATA_DIR']))
    monkeypatch.setattr(config, 'USER_TAILSCALE_MAX', 5)
    monkeypatch.setattr(user_tailscale, 'POLL_SECONDS', 0.05)
    monkeypatch.setattr(user_tailscale, '_nodes', {})
    monkeypatch.setenv('PATH', f"{tailscale.folder}{os.pathsep}{os.environ['PATH']}")
    pages = {}
    for name in ('admin', 'thanh'):
        user, error = register_user(name, 'long-enough-password')
        assert error is None
        http = app.test_client()
        g.pop('_login_user', None)  # the one of the request before
        assert http.post('/login', data={'username': name,
                                         'password': 'long-enough-password'}).status_code == 302
        page = socketio.test_client(app, flask_test_client=http)
        page.get_received()
        pages[name] = (user.id, page, http)
    yield pages
    for user_id in list(user_tailscale._nodes):
        user_tailscale.stop(user_id)


def ask(page, event):
    return page.emit(event, {}, callback=True)


def main_page(http):
    g.pop('_login_user', None)
    return http.get('/').data


def test_the_page_signs_in_looks_and_leaves(tailscale, two_users):
    user_id, page, http = two_users['thanh']
    assert ask(page, 'tailscale_state')['state'] == 'off'
    assert b'id="sv-tailscale"' in main_page(http)
    assert b'<option value="tailscale"' not in main_page(http)
    tailscale.change(user_id, machines={'nas': {'ip': NAS, 'port': 1}})
    assert ask(page, 'tailscale_sign_in')['login'].startswith('https://login.tailscale.com/')
    tailscale.change(user_id, visited=True)
    until(lambda: ask(page, 'tailscale_state')['state'] == 'on')
    assert b'<option value="tailscale"' in main_page(http)
    tailscale.change(user_id, machines={'nas': {'ip': NAS, 'port': 1},
                                        'new': {'ip': '100.101.4.8', 'port': 1}})
    assert [m['name'] for m in ask(page, 'tailscale_refresh')['machines']] == ['nas', 'new']
    # Nothing of it on another account's page.
    _id, other, _http = two_users['admin']
    assert ask(other, 'tailscale_state')['state'] == 'off'
    left = ask(page, 'tailscale_sign_out')
    assert (left['state'], left['still_listed']) == ('off', False)


def test_the_page_is_told_why_not_and_how_often(tailscale, two_users, monkeypatch):
    _id, page, _http = two_users['thanh']
    (tailscale.folder / 'broken').touch()
    answer = ask(page, 'tailscale_sign_in')
    assert (answer['state'], answer['code']) == ('off', 'tailscale_no_answer')
    monkeypatch.setattr(config, 'RATELIMIT_ENABLED', True)
    answers = [ask(page, 'tailscale_cancel') for _ in range(25)]
    assert answers[-1]['code'] == 'rate_limited'


def test_leaving_closes_what_is_open_through_it(tailscale, two_users, tailscale_host,  # noqa: F811
                                                monkeypatch):
    user_id, page, _http = two_users['thanh']
    joined(tailscale, user_id, nas={'ip': NAS, 'port': tailscale_host.port})
    pool = connection_pool.temp_connection_pool
    thanh = account(user_id, username='thanh', is_admin=False)
    connection, error = pool.create_connection('nas', 22, 'root', account=thanh, password='x')
    assert error is None
    session, error = ssh_manager.create_ssh_connection(
        'nas', 22, 'root', password='x', account=thanh)
    assert error is None and ssh_manager.sessions[session]['own_tailnet'] is True
    page.get_received()
    assert ask(page, 'tailscale_sign_out')['state'] == 'off'
    assert connection not in pool.connections and session not in ssh_manager.sessions
    closed = [event['args'][0] for event in page.get_received()
              if event['name'] == 'ssh_disconnected']
    assert [(c['session_id'], c['code']) for c in closed] == [(session, 'tailscale')]


@pytest.mark.parametrize('action, kept', [('lock', True), ('delete', False)])
def test_a_locked_or_deleted_account_has_none(tailscale, two_users, data_dir, action, kept):
    user_id, _page, _http = two_users['thanh']
    joined(tailscale, user_id)
    process = user_tailscale._nodes[user_id].process
    _id, _other, admin = two_users['admin']
    g.pop('_login_user', None)
    assert admin.post(f'/admin/api/users/{user_id}/{action}').status_code == 200
    assert process.poll() is not None and user_tailscale._nodes == {}
    assert user_tailscale.is_signed_in(user_id) is kept
    assert ('logout' in tailscale.log(user_id, 'post')) is not kept
    left = list(config.DATA_DIR.glob('deleted_users/*/tailscale'))
    assert left == []


def test_the_login_of_a_deleted_account_is_erased_when_tailscale_is_down(tmp_path):
    (tmp_path / 'tailscale').mkdir()
    (tmp_path / 'tailscale' / 'tailscaled.state').write_text('the key of its machine')
    user_lifecycle.erase_quarantined_secrets(tmp_path)
    assert not (tmp_path / 'tailscale').exists()
