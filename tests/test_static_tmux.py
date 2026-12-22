"""A host without tmux gets one; SSHDeck's static build is exactly what it says.

OWNER RULING 2026-10-08: when the target has no tmux, SSHDeck provides it
without asking -- with the host's package manager where the account may
install packages, with SSHDeck's static build everywhere else. The host that
prompted it (a Tailscale account, not root) had no tmux, so the session fell
back to a plain shell that ends with the browser.

The host here is modelled per command -- the capability probe, the search for
a tmux off PATH, the copy, the tmux commands -- and every connection goes
through the real create_ssh_connection.
"""
import hashlib
import platform
import re
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from app import ssh_manager
from tests.accounts import account

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'vendor' / 'tmux'


# ---- the vendored build ------------------------------------------------------

def _sums():
    rows = (VENDOR / 'SHA256SUMS').read_text().split('\n')
    return dict(reversed(row.split(None, 1)) for row in rows if row.strip())


def test_every_vendored_file_matches_its_recorded_sum():
    sums = _sums()
    on_disk = sorted(p.name for p in VENDOR.iterdir()
                     if p.name not in ('SHA256SUMS', 'README.md'))
    assert sorted(sums) == on_disk
    for name, digest in sums.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name


ELF_MACHINE = {'x86_64': 62, 'aarch64': 183}


@pytest.mark.parametrize('arch', ssh_manager.STATIC_TMUX_ARCHES)
def test_each_architecture_has_a_static_binary_of_that_architecture(arch):
    data = (VENDOR / f'tmux-{ssh_manager.STATIC_TMUX_VERSION}-linux-{arch}').read_bytes()
    assert data[:4] == b'\x7fELF'
    assert int.from_bytes(data[18:20], 'little') == ELF_MACHINE[arch]
    # No program interpreter: nothing on the host is needed to run it.
    assert b'/lib/ld-' not in data and b'ld-linux' not in data


def test_the_version_served_is_the_version_the_script_builds():
    script = (ROOT / 'scripts' / 'build_static_tmux.sh').read_text()
    assert re.search(r'^TMUX_V=(\S+)$', script, re.M).group(1) == ssh_manager.STATIC_TMUX_VERSION


def test_the_licences_of_everything_inside_the_binary_ship_with_it():
    text = (VENDOR / 'LICENSES.txt').read_text()
    for part in ('tmux', 'libevent', 'ncurses', 'musl'):
        assert re.search(rf'^==== {part} \S+ ====$', text, re.M), part


# ---- a host, modelled per command -------------------------------------------

class Host:
    """What one remote host answers. `tmux_on_path` is the probe's `tmux -V`;
    `sshdeck_tmux` says SSHDeck's copy is there (the probe asks for it first);
    `found` is which TMUX_CANDIDATES entry exists (None: none of them)."""

    def __init__(self, platform='Linux x86_64', tmux_on_path=False, found=None,
                 install_status=0, package=(3, b''), sshdeck_tmux=False):
        self.platform = platform
        self.tmux_on_path = tmux_on_path
        self.sshdeck_tmux = sshdeck_tmux
        self.found = found
        self.install_status = install_status
        # What TMUX_PACKAGE_SCRIPT answers: (exit status, stdout). The default
        # is an account that may not install packages (status 3).
        self.package = package
        self.commands = []
        self.stdin = {}


class Channel:
    def __init__(self, host):
        self.host = host
        self.command = None
        self.data = b''
        self.out = b''
        self.status = 0
        self._sent = False

    def settimeout(self, _t):
        pass

    def get_pty(self, *_a, **_size):
        pass

    def exec_command(self, command):
        self.command = command
        self.host.commands.append(command)
        host = self.host
        if command == ssh_manager.TMUX_PROBE_COMMAND:
            if host.sshdeck_tmux:
                banner = ssh_manager.TMUX_PROBE_SSHDECK_MARK.encode() + b'\ntmux 3.8\n'
            else:
                banner = b'tmux 3.4\n' if host.tmux_on_path else b''
            self.out = (ssh_manager.TMUX_PROBE_SENTINEL.encode() + b'\n'
                        + ssh_manager.TMUX_PROBE_SHELL_SENTINEL.encode() + b'\n'
                        + banner)
            self.status = 0 if host.sshdeck_tmux or host.tmux_on_path else 127
        elif ssh_manager.TMUX_LOCATE_SENTINEL in command:
            self.out = (host.platform.encode() + b'\n'
                        + ssh_manager.TMUX_LOCATE_SENTINEL.encode() + b'\n')
            if host.found is not None:
                self.out += f'{host.found}\ntmux 3.8\n'.encode()
                self.status = 0
            else:
                self.status = 127
        elif 'DPkg::Lock::Timeout' in command:
            self.status, self.out = host.package
            if self.status == 0:
                host.tmux_on_path = True
        elif 'cat >' in command:
            self.status = host.install_status
            if host.install_status == 0:
                self.out = b'tmux 3.8\n'
                host.sshdeck_tmux = True
        elif 'show-environment' in command:
            self.out = b'LC_CTYPE=C.UTF-8\n'
        else:
            self.status = 0

    def sendall(self, data):
        self.data += data

    def shutdown_write(self):
        self.host.stdin[self.command] = self.data

    def recv_ready(self):
        return bool(self.out) and not self._sent

    def recv(self, _n):
        if self._sent:
            return b''
        self._sent = True
        return self.out

    def exit_status_ready(self):
        return True

    def recv_exit_status(self):
        return self.status

    def recv_stderr(self, _n):
        return b''

    def update_environment(self, _env):
        pass

    def invoke_shell(self):
        pass

    def close(self):
        pass


class Transport:
    def __init__(self, host):
        self.host = host

    def set_keepalive(self, _s):
        pass

    def open_session(self, timeout=None):
        return Channel(self.host)

    def is_active(self):
        return True


class Client:
    def __init__(self, host):
        self.transport = Transport(host)

    def load_host_keys(self, _p):
        pass

    def set_missing_host_key_policy(self, _p):
        pass

    def connect(self, **_kw):
        pass

    def get_transport(self):
        return self.transport

    def invoke_shell(self, **_kw):
        return Channel(self.transport.host)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def clean_sessions():
    with ssh_manager.sessions_lock:
        ssh_manager.sessions.clear()
    yield
    for session_id in list(ssh_manager.sessions):
        ssh_manager.close_session(session_id)


def connect(monkeypatch, host, **overrides):
    import config
    monkeypatch.setattr(config, 'TMUX_ENABLED', True)
    monkeypatch.setattr(ssh_manager.paramiko, 'SSHClient', lambda: Client(host))
    monkeypatch.setattr(ssh_manager.time, 'sleep', lambda _s: None)
    kwargs = {'host': 'target.example', 'port': 22, 'username': 'alice',
              'password': 'pw', 'account': account(7), 'use_tmux': True}
    kwargs.update(overrides)
    return ssh_manager.create_ssh_connection(**kwargs)


def _registered(session_id):
    with ssh_manager.sessions_lock:
        return dict(ssh_manager.sessions[session_id])


def _uploads(host):
    return [cmd for cmd in host.commands if 'cat >' in cmd]


def test_a_host_with_tmux_on_path_is_left_exactly_as_it_was(monkeypatch):
    host = Host(tmux_on_path=True)
    session_id, error = connect(monkeypatch, host)
    assert error is None
    session = _registered(session_id)
    assert (session['tmux_bin'], session['tmux_provisioned']) == (None, None)
    assert session['tmux_version'] == (3, 4)
    assert not any(ssh_manager.TMUX_LOCATE_SENTINEL in c for c in host.commands)
    create = [c for c in host.commands if 'new-session' in c]
    assert create and create[0].startswith('tmux -u new-session')


def test_a_tmux_the_user_installed_off_path_is_found_and_used(monkeypatch):
    host = Host(found=0)
    session_id, error = connect(monkeypatch, host)
    assert error is None
    session = _registered(session_id)
    assert session['tmux_bin'] == ssh_manager.TMUX_CANDIDATES[0] == '"$HOME/.local/bin/tmux"'
    assert session['tmux_provisioned'] is None and _uploads(host) == []
    create = [c for c in host.commands if 'new-session' in c]
    assert create[0].startswith(ssh_manager.TMUX_CANDIDATES[0] + ' -u new-session')


def test_a_linux_host_without_any_tmux_gets_sshdecks(monkeypatch):
    host = Host(platform='Linux x86_64')
    session_id, error = connect(monkeypatch, host)
    assert error is None
    [upload] = _uploads(host)
    assert upload.startswith('sh -c ')
    shipped = (ssh_manager.STATIC_TMUX_DIR
               / f'tmux-{ssh_manager.STATIC_TMUX_VERSION}-linux-x86_64').read_bytes()
    assert host.stdin[upload] == shipped
    session = _registered(session_id)
    assert session['use_tmux'] is True
    assert session['tmux_bin'] == ssh_manager.SSHDECK_TMUX
    assert ssh_manager.get_session(session_id)['tmux_provisioned'] == ssh_manager.STATIC_TMUX_VERSION
    create = [c for c in host.commands if 'new-session' in c]
    assert create[0].startswith(
        f'{ssh_manager.SSHDECK_TMUX} -u {ssh_manager.SSHDECK_SERVER_SETUP}new-session')


def test_each_copy_lands_under_its_own_name_and_is_renamed_into_place(monkeypatch):
    """Two connections provisioning one host at once must not write one file."""
    names = []
    for host in (Host(), Host()):
        connect(monkeypatch, host)
        [upload] = _uploads(host)
        script = upload.replace("'", '')
        [name] = set(re.findall(r'\.tmux-[0-9a-f]{32}', script))
        assert (f'mv -f "$HOME/.local/share/sshdeck/bin/{name}" '
                f'{ssh_manager.SSHDECK_TMUX_PATH}') in script
        names.append(name)
    assert names[0] != names[1]


@pytest.mark.parametrize('platform,code', [
    ('Darwin arm64', 'unsupported'),
    ('Linux armv7l', 'unsupported'),
    ('', 'unsupported'),
])
def test_a_host_sshdeck_has_no_build_for_stays_a_plain_shell(monkeypatch, platform, code):
    host = Host(platform=platform)
    session_id, error = connect(monkeypatch, host)
    assert error is None and _uploads(host) == []
    session = _registered(session_id)
    assert (session['use_tmux'], session['tmux_bin']) == (False, None)
    assert ssh_manager.get_session(session_id)['tmux_unavailable'] == {
        'code': code, 'platform': platform}


def test_a_copy_that_does_not_run_there_leaves_a_plain_shell(monkeypatch):
    host = Host(install_status=1)
    session_id, error = connect(monkeypatch, host)
    assert error is None and len(_uploads(host)) == 1
    session = _registered(session_id)
    assert (session['use_tmux'], session['tmux_bin']) == (False, None)
    assert ssh_manager.get_session(session_id)['tmux_unavailable'] == {
        'code': 'failed', 'platform': 'Linux x86_64'}


def test_a_reattach_never_installs_anything(monkeypatch):
    host = Host()
    session_id, error = connect(monkeypatch, host,
                                reconnect_tmux_name='sshdeck_alice_target_22_aaaa')
    assert session_id is None
    assert error == ssh_manager.TMUX_REATTACH_UNAVAILABLE_ERROR
    assert _uploads(host) == []


def test_a_reattach_finds_the_tmux_sshdeck_placed_earlier(monkeypatch):
    host = Host(sshdeck_tmux=True)
    session_id, error = connect(monkeypatch, host,
                                reconnect_tmux_name='sshdeck_alice_target_22_aaaa')
    assert error is None
    exists = [c for c in host.commands if 'has-session' in c]
    assert shlex.split(exists[0])[2].startswith(
        ssh_manager.SSHDECK_TMUX + ' has-session')
    assert _registered(session_id)['tmux_bin'] == ssh_manager.SSHDECK_TMUX
    assert _registered(session_id)['tmux_version'] == (3, 8)


def test_every_later_tmux_command_runs_the_same_tmux(monkeypatch):
    host = Host()
    session_id, _error = connect(monkeypatch, host)
    host.commands.clear()
    ok, error, _out = ssh_manager._exec_tmux_control(session_id, 'list-clients',
                                                     capture_output=True)
    assert ok, error
    assert host.commands[-1].startswith(
        f'echo {ssh_manager._TMUX_ANSWER_MARK}; {ssh_manager.SSHDECK_TMUX} list-clients')
    attach = ssh_manager._tmux(ssh_manager.build_tmux_attach_command('s'),
                               _registered(session_id)['tmux_bin'])
    assert attach.startswith(ssh_manager.SSHDECK_TMUX + ' -u attach-session')
    ssh_manager.close_session(session_id, kill_tmux=True)
    assert any(c.startswith(ssh_manager.SSHDECK_TMUX + ' kill-session')
               for c in host.commands)


def test_nothing_the_host_prints_reaches_a_command(monkeypatch):
    """The answer selects one of OUR candidates by index; an index outside the
    list, or a platform line carrying shell, selects nothing."""
    host = Host(platform='Linux x86_64; rm -rf ~', found=len(ssh_manager.TMUX_CANDIDATES))
    session_id, _error = connect(monkeypatch, host)
    assert _uploads(host) == []
    assert _registered(session_id)['tmux_bin'] is None
    assert ssh_manager.get_session(session_id)['tmux_unavailable']['platform'] == 'Linux x86_64 rm -rf'


def test_a_swapped_transport_brings_its_own_answer(monkeypatch):
    """A reconnect may land on a host whose tmux is now on PATH; the session
    must follow the new transport, not keep the old one's tmux."""
    session_id, _error = connect(monkeypatch, Host())
    name = _registered(session_id)['tmux_session_name']
    assert _registered(session_id)['tmux_bin'] == ssh_manager.SSHDECK_TMUX
    assert _registered(session_id)['tmux_version'] == (3, 8)
    replacement, error = ssh_manager._build_transport(
        'target.example', 22, 'alice', account=account(7), password='pw', use_tmux=True,
        reconnect_tmux_name=name)
    assert error is None
    monkeypatch.setattr(ssh_manager.paramiko, 'SSHClient',
                        lambda: Client(Host(tmux_on_path=True)))
    on_path, error = ssh_manager._build_transport(
        'target.example', 22, 'alice', account=account(7), password='pw', use_tmux=True,
        reconnect_tmux_name=name)
    assert error is None and replacement['tmux_bin'] == ssh_manager.SSHDECK_TMUX
    ok, error = ssh_manager.swap_session_transport(session_id, on_path)
    assert ok, error
    assert _registered(session_id)['tmux_bin'] is None
    assert _registered(session_id)['tmux_version'] == (3, 4)


# ---- what the page is told ---------------------------------------------------

@pytest.fixture
def socket_world(app, monkeypatch):
    import config
    import app.socket_events as socket_events
    from app.auth import register_socket_session, register_user
    from app.models import db

    monkeypatch.setattr(config, 'TMUX_ENABLED', True)
    user, error = register_user('tmuxnotice', 'tmux-notice-password-1')
    assert error is None
    register_socket_session(user.id, 'notice-sock')
    db.session.commit()
    order, emitted = [], []

    def fake_create(**kwargs):
        order.append('connect')
        kwargs['on_progress']('installing_tmux')
        with ssh_manager.sessions_lock:
            ssh_manager.sessions['notice-id'] = {
                'user_id': str(user.id), 'connected': True, 'use_tmux': True,
                'tmux_session_name': 'sshdeck_alice_h_22_aaaa', 'auth_type': 'password',
                'tmux_bin': ssh_manager.SSHDECK_TMUX, 'tmux_provisioned': '3.8',
                'tmux_installed_with': None, 'tmux_unavailable': None, 'client': None, 'channel': None,
                'views': {}, 'host': 'h', 'port': 22, 'username': 'alice'}
        return 'notice-id', None

    monkeypatch.setattr(ssh_manager, 'create_ssh_connection', fake_create)
    monkeypatch.setattr(socket_events, 'release_db_connection',
                        lambda: order.append('release'))
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, payload=None, **kw: emitted.append((event, payload)))
    yield socket_events, order, emitted
    with ssh_manager.sessions_lock:
        ssh_manager.sessions.pop('notice-id', None)


def test_the_page_is_told_and_the_database_is_let_go_first(app, socket_world):
    from flask import request
    socket_events, order, emitted = socket_world
    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'notice-sock'
        socket_events.handle_ssh_connect({'host': 'h', 'port': 22, 'username': 'alice',
                                          'password': 'pw', 'use_tmux': True,
                                          'client_request_id': 'notice-req'})
    assert order[:2] == ['release', 'connect']
    [progress] = [payload for event, payload in emitted if event == 'ssh_connect_progress']
    assert progress == {'client_request_id': 'notice-req', 'stage': 'installing_tmux'}
    [connected] = [payload for event, payload in emitted if event == 'ssh_connected']
    assert (connected['tmux_provisioned'], connected['tmux_installed_with'],
            connected['tmux_unavailable']) == ('3.8', None, None)


# ---- the host's package manager, where the account may use it --------------

def _package_runs(host):
    return [cmd for cmd in host.commands if 'DPkg::Lock::Timeout' in cmd]


def test_an_account_that_may_install_gets_the_distributions_tmux(monkeypatch):
    host = Host(package=(0, b'apt\ntmux 3.4\n'))
    stages = []
    session_id, error = connect(monkeypatch, host, on_progress=stages.append)
    assert error is None
    assert stages == ['installing_tmux']
    assert len(_package_runs(host)) == 1 and _uploads(host) == []
    session = ssh_manager.get_session(session_id)
    assert (session['tmux_installed_with'], session['tmux_provisioned']) == ('apt', '3.4')
    assert _registered(session_id)['tmux_bin'] is None
    create = [c for c in host.commands if 'new-session' in c]
    assert create[0].startswith('tmux -u new-session')


@pytest.mark.parametrize('status', [4, 6, None])
def test_a_package_install_that_fails_or_is_still_running_falls_back_to_sshdecks(
        monkeypatch, status):
    """4: it failed. 6: it is still running -- detached, so it finishes and the
    next session finds it. None: the exec itself failed or ran out."""
    host = Host(package=(status, b''))
    session_id, error = connect(monkeypatch, host)
    assert error is None and len(_uploads(host)) == 1
    session = ssh_manager.get_session(session_id)
    assert (session['tmux_installed_with'], session['tmux_provisioned']) == (
        None, ssh_manager.STATIC_TMUX_VERSION)


def test_a_manager_name_that_is_not_ours_is_not_believed(monkeypatch):
    host = Host(package=(0, b'rm -rf ~\ntmux 3.4\n'))
    session_id, _error = connect(monkeypatch, host)
    assert ssh_manager.get_session(session_id)['tmux_installed_with'] is None
    assert len(_uploads(host)) == 1


def test_nothing_is_installed_where_tmux_is_already_on_path_or_for_a_reattach(monkeypatch):
    stages = []
    on_path = Host(tmux_on_path=True, package=(0, b'apt\ntmux 3.4\n'))
    connect(monkeypatch, on_path, on_progress=stages.append)
    reattach = Host(package=(0, b'apt\ntmux 3.4\n'))
    connect(monkeypatch, reattach, reconnect_tmux_name='sshdeck_alice_target_22_aaaa',
            on_progress=stages.append)
    assert _package_runs(on_path) == [] and _package_runs(reattach) == []
    assert stages == []


def test_the_install_script_never_waits_for_a_password():
    """sudo only ever as `sudo -n`, which fails instead of prompting."""
    script = ssh_manager.TMUX_PACKAGE_SCRIPT
    calls = script.replace('command -v sudo', '')
    assert calls.count('sudo') == calls.count('sudo -n') >= 1
    # The names the reply may carry are exactly the ones the script installs with.
    for manager in ssh_manager.TMUX_PACKAGE_MANAGERS:
        assert f'{manager}) q $S' in script


def test_sshdecks_copy_wins_over_a_tmux_the_host_gains_later(monkeypatch):
    """MEASURED 2026-10-09: a tmux 3.3a client cannot use a 3.8 server
    ("server exited unexpectedly"). A host that got SSHDeck's copy and later
    its own tmux must go on using the copy, or every session it runs is lost."""
    host = Host(sshdeck_tmux=True, tmux_on_path=True)
    session_id, error = connect(monkeypatch, host)
    assert error is None
    assert _registered(session_id)['tmux_bin'] == ssh_manager.SSHDECK_TMUX
    assert not any(ssh_manager.TMUX_LOCATE_SENTINEL in c for c in host.commands)
    create = [c for c in host.commands if 'new-session' in c]
    assert create[0].startswith(
        f'{ssh_manager.SSHDECK_TMUX} -u {ssh_manager.SSHDECK_SERVER_SETUP}new-session')


def test_sshdecks_copy_runs_its_own_server():
    """Its own socket: the user's own `tmux` never meets SSHDeck's server."""
    assert ssh_manager.SSHDECK_TMUX == ssh_manager.SSHDECK_TMUX_PATH + ' -L sshdeck'
    command = ssh_manager._tmux('tmux kill-session -t =s', ssh_manager.SSHDECK_TMUX)
    assert command == '"$HOME/.local/share/sshdeck/bin/tmux" -L sshdeck kill-session -t =s'


# ---- what a session on SSHDeck's own server is given, in the shipped tmux -----

@pytest.fixture
def own_server(tmp_path):
    """Run commands as a login shell on a host with SSHDeck's copy would, on a
    socket of this test's own."""
    arch = platform.machine()
    if platform.system() != 'Linux' or arch not in ssh_manager.STATIC_TMUX_ARCHES:
        pytest.skip('the shipped tmux runs on Linux x86_64 and aarch64')
    copy = tmp_path / '.local/share/sshdeck/bin/tmux'
    copy.parent.mkdir(parents=True)
    copy.write_bytes((VENDOR / f'tmux-{ssh_manager.STATIC_TMUX_VERSION}-linux-{arch}').read_bytes())
    copy.chmod(0o755)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    env = {'HOME': str(tmp_path), 'TMUX_TMPDIR': str(tmp_path), 'SHELL': '/bin/sh',
           'PATH': f'{bin_dir}:/usr/bin:/bin'}

    def host_knows(known):
        infocmp = bin_dir / 'infocmp'
        infocmp.write_text(f'#!/bin/sh\nexit {0 if known else 1}\n')
        infocmp.chmod(0o755)

    def run(command):
        done = subprocess.run(['sh', '-c', command], env=env, timeout=20,
                              capture_output=True, text=True)
        assert done.returncode == 0, (command, done.stderr)
        return done.stdout.strip()

    def create(name='s1'):
        run(ssh_manager.build_tmux_command(name, (3, 8), tmux_bin=ssh_manager.SSHDECK_TMUX))

    def ask(fmt):
        return run(ssh_manager._tmux(
            f"tmux display-message -p -t '=s1:' '{fmt}'", ssh_manager.SSHDECK_TMUX))

    host_knows(True)
    yield type('OwnServer', (), {
        'home': tmp_path, 'run': staticmethod(run), 'create': staticmethod(create),
        'ask': staticmethod(ask), 'host_knows': staticmethod(host_knows)})
    subprocess.run([str(copy), '-L', 'sshdeck', 'kill-server'], env=env, timeout=20,
                   capture_output=True)


def test_its_panes_keep_as_many_lines_as_the_scrollback_setting_offers(own_server):
    own_server.create()
    page = (ROOT / 'static/js/terminal-manager.js').read_text()
    offered = re.search(r'SCROLLBACK_MAX: (\d+),', page).group(1)
    assert own_server.ask('#{history_limit} #{default-terminal}') == f'{offered} tmux-256color'


def test_a_history_limit_the_user_set_stands(own_server):
    (own_server.home / '.tmux.conf').write_text('set -g history-limit 50000\n')
    own_server.create()
    assert own_server.ask('#{history_limit}') == '50000'


def test_a_host_that_does_not_know_tmux_256color_gets_a_terminal_it_knows(own_server):
    """The programs in a pane look TERM up on the host, not in the tmux binary."""
    own_server.host_knows(False)
    own_server.create()
    assert own_server.ask('#{default-terminal}') == 'screen-256color'


def test_a_config_that_ends_unattached_sessions_does_not_end_this_one(own_server):
    (own_server.home / '.tmux.conf').write_text('set -g destroy-unattached on\n')
    own_server.create()
    time.sleep(0.3)
    assert own_server.ask('#{session_name}') == 's1'


def test_nothing_is_set_on_a_tmux_of_the_hosts_own():
    for tmux_bin in (None, ssh_manager.TMUX_CANDIDATES[0]):
        command = ssh_manager.build_tmux_command('s1', (3, 4), tmux_bin=tmux_bin)
        assert ' -g ' not in command and 'start-server' not in command
        # One option, on the new session alone.
        assert command.count('set-option') == 1
        assert "set-option -t '=s1:' destroy-unattached off" in command
