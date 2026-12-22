"""Connecting ends, and says what is true, whatever the host answers.

A host may accept the login and then never run the command it is asked to run
(a forced menu, a start file that ends in another shell, a disk that hangs), or
take seconds over it. Connect then counted up for ever, a reattach called the
running session "no longer exists", and a new connection failed.

The host here is a real paramiko server in this process, so what is timed is
paramiko's own waiting. `script(command)` says what it does with each command.
"""
import socket
import threading
import time
import types

import paramiko
import pytest

import config
from app import ssh_manager

LIMIT = 1.0
SLACK = 3.0
NAME = 'sshdeck_u_h_22_aaaa1111'


def probe_answer(banner):
    return (f'C.UTF-8\n{ssh_manager.TMUX_PROBE_SENTINEL}\n'
            f'u:x:1000:1000::/home/u:/bin/bash\n'
            f'{ssh_manager.TMUX_PROBE_SHELL_SENTINEL}\n{banner}').encode()


def healthy(command):
    """A host with tmux 3.4 on PATH: (stdout, exit status)."""
    if command == ssh_manager.TMUX_PROBE_COMMAND:
        return probe_answer('tmux 3.4\n'), 0
    if 'show-environment' in command:
        return b'LC_CTYPE=C.UTF-8\n', 0
    return b'', 0


class Server(paramiko.ServerInterface):
    def __init__(self, host):
        self.host = host

    def get_allowed_auths(self, username):
        return 'password'

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, *_args):
        return True

    def check_channel_env_request(self, *_args):
        return True

    def check_channel_shell_request(self, channel):
        self.host.shells += 1
        return True

    def check_channel_exec_request(self, channel, command):
        command = command.decode()
        self.host.commands.append(command)
        if self.host.mute:
            # This blocks the whole connection: a link that died after the login.
            self.host.release.wait(20)
            return False
        # After the reply, which this method's return value sends.
        threading.Timer(0.05, self._run, (channel, command)).start()
        return True

    def _run(self, channel, command):
        output, status = self.host.script(command)
        if output:
            channel.sendall(output)
        if status is None:
            self.host.release.wait(20)
            return
        channel.send_exit_status(status)
        if self.host.holds_output_open:
            self.host.release.wait(20)
        channel.close()


@pytest.fixture(scope='module')
def host_key():
    return paramiko.RSAKey.generate(2048)


@pytest.fixture
def host(host_key, monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'KNOWN_HOSTS_FILE', tmp_path / 'known_hosts')
    host = types.SimpleNamespace(
        release=threading.Event(), script=healthy, commands=[], shells=0,
        mute=False, holds_output_open=False, sides=[])
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(4)
    host.port = listener.getsockname()[1]

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            side = paramiko.Transport(conn)
            side.add_server_key(host_key)
            host.sides.append(side)
            try:
                side.start_server(server=Server(host))
            except Exception:
                pass

    threading.Thread(target=serve, daemon=True).start()
    yield host
    host.release.set()
    listener.close()
    for side in host.sides:
        side.close()


def build(host, limit=None, **overrides):
    """_build_transport, on a thread: a wait without an end must fail the row,
    not hang the suite. Returns (result or None, error, seconds)."""
    box = {}

    def run():
        box['answer'] = ssh_manager._build_transport(
            '127.0.0.1', host.port, 'u', password='pw', **overrides)

    started = time.monotonic()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(limit or 20)
    assert 'answer' in box, 'connecting never ended'
    result, error = box['answer']
    if result:
        result['client'].close()
    assert ssh_manager._pending_connections == 0
    return result, error, time.monotonic() - started


@pytest.fixture
def short_limits(monkeypatch):
    monkeypatch.setattr(ssh_manager, 'HOST_ANSWER_TIMEOUT_S', LIMIT, raising=False)
    monkeypatch.setattr(config, 'SSH_CONNECT_TIMEOUT', LIMIT * 2)


def _never_exits(command):
    return b'', None


def _another_shell_took_over(command):
    """`exec sh` in ~/.bashrc, or a forced command: it ends with its stdin."""
    return b'', 0


@pytest.mark.parametrize('script', [_never_exits, _another_shell_took_over])
def test_a_host_that_does_not_run_the_check_still_gives_a_shell(
        host, short_limits, script):
    host.script = script
    result, error, _seconds = build(host, LIMIT + SLACK, use_tmux=True)
    assert error is None
    assert (result['use_tmux'], result['tmux_unavailable']['code']) == (False, 'no_answer')
    assert host.shells == 1
    # Asked once: no search for a tmux, no install, no copy on such a host.
    assert host.commands == [ssh_manager.TMUX_PROBE_COMMAND]


def test_a_reattach_there_says_the_host_did_not_answer(host, short_limits):
    host.script = _another_shell_took_over
    result, error, _seconds = build(host, use_tmux=True, reconnect_tmux_name=NAME)
    assert result is None
    assert error == ssh_manager.TMUX_REATTACH_UNANSWERED_ERROR
    assert host.shells == 0


@pytest.mark.parametrize('use_tmux', [True, False])
def test_a_host_that_goes_silent_after_the_login_ends_with_an_error(
        host, short_limits, use_tmux):
    host.mute = True
    result, error, _seconds = build(host, LIMIT * 3 + SLACK, use_tmux=use_tmux)
    assert result is None and error == ssh_manager.HOST_SILENT_ERROR


def test_a_slow_answer_is_waited_for_and_read_whole(host):
    """SSHDeck's own tmux names itself in the probe's output. An answer that took
    more than 3 s used to be dropped while its exit status 0 was kept, so the
    `tmux` that is not on such a host's PATH was asked for the session."""
    def slow(command):
        if command == ssh_manager.TMUX_PROBE_COMMAND:
            time.sleep(3.4)
            return probe_answer(f'tmux 3.8\n{ssh_manager.TMUX_PROBE_SSHDECK_MARK}\n'), 0
        return healthy(command) if ssh_manager.SSHDECK_TMUX in command else (b'', 127)

    host.script = slow
    result, error, _seconds = build(host, use_tmux=True, reconnect_tmux_name=NAME)
    assert error is None
    assert result['tmux_bin'] == ssh_manager.SSHDECK_TMUX


@pytest.mark.parametrize('status,error', [
    (1, ssh_manager.TMUX_REATTACH_GONE_ERROR),
    (127, 'TMUX_REATTACH_UNANSWERED_ERROR'),
])
def test_only_tmux_can_say_the_session_is_gone(host, status, error):
    """127 is a tmux that did not run; it knows nothing about the session."""
    host.script = lambda command: ((b'', status) if 'has-session' in command
                                   else healthy(command))
    result, answer, _seconds = build(host, use_tmux=True, reconnect_tmux_name=NAME)
    assert result is None
    assert answer == getattr(ssh_manager, error, error)


def test_a_program_left_running_by_a_start_file_does_not_hold_the_answer(host):
    host.holds_output_open = True
    result, error, seconds = build(host, use_tmux=False)
    assert error is None and result['login_shell'] == '/bin/bash'
    assert seconds < 3 + SLACK


def test_a_tmux_that_cannot_start_leaves_a_plain_shell_and_its_reason(host):
    """A full disk: tmux cannot make its socket directory. The user must still
    get in to free it, and be told why the session is not kept."""
    def full_disk(command):
        if 'new-session' in command:
            return b'', 1
        if 'has-session' in command:
            return b'', 1
        return healthy(command)

    host.script = full_disk
    result, error, _seconds = build(host, use_tmux=True)
    assert error is None
    assert result['use_tmux'] is False and result['tmux_session_name'] is None
    assert result['tmux_unavailable'] == {
        'code': 'create_failed', 'platform': '', 'reason': 'exit status 1'}


def test_a_create_the_host_did_not_confirm_is_not_replaced_by_a_shell(host):
    """The session may be there: a plain shell would leave it running unseen."""
    host.script = lambda command: ((b'', 127) if 'new-session' in command
                                   or 'has-session' in command else healthy(command))
    result, error, _seconds = build(host, use_tmux=True)
    assert (result, error) == (None, 'Failed to create the tmux session')
