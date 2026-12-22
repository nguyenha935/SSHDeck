"""`send_ssh_input` delivers everything it was given, or says that it did not.

One paramiko `Channel.send` takes at most one SSH packet and returns how much it
took; handed a str it counts characters while the packet carries UTF-8 bytes,
and OpenSSH throws an oversized packet away whole. A paste over 32 KB lost its
tail with the end-of-paste marker in it, and Vietnamese text over 32 KB arrived
as nothing, both in silence.
"""
import socket
import time

import pytest

from app import ssh_manager

# What OpenSSH grants a client: 32 KB packets, 64 bytes of them for the header.
MAX_PACKET = 32768
MAX_SEND = MAX_PACKET - 64


class PacketChannel:
    """`send` as paramiko and sshd do it between them."""

    def __init__(self, window=None, stalls=0):
        self.received = b''
        self.window = window
        self.stalls = stalls

    def send(self, data):
        if self.stalls:
            self.stalls -= 1
            raise socket.timeout()
        if self.window is not None and len(self.received) >= self.window:
            raise socket.timeout()
        taken = data[:MAX_SEND]
        packet = taken.encode('utf-8') if isinstance(taken, str) else taken
        if len(packet) <= MAX_PACKET:
            self.received += packet
        return len(taken)


@pytest.fixture
def channel():
    fake = PacketChannel()
    with ssh_manager.sessions_lock:
        ssh_manager.sessions['sess-input'] = {
            'connected': True, 'channel': fake, 'use_tmux': False,
            'last_activity': 0, 'last_interaction': 0,
        }
    yield fake
    with ssh_manager.sessions_lock:
        ssh_manager.sessions.pop('sess-input', None)


@pytest.mark.parametrize('body', ['x' * 100_000, 'Tôi muốn sao chép. ' * 2000],
                         ids=['ascii', 'vietnamese'])
def test_a_paste_over_one_packet_arrives_whole_with_its_end_marker(channel, body):
    paste = f'\x1b[200~{body}\x1b[201~'

    assert ssh_manager.send_ssh_input('sess-input', paste) == (True, None)

    assert len(paste.encode('utf-8')) > MAX_PACKET
    assert channel.received == paste.encode('utf-8')


def test_a_full_window_is_waited_for(channel):
    # The channel times out after 0.1 s for its reader's sake.
    channel.stalls = 3

    assert ssh_manager.send_ssh_input('sess-input', 'ls\r') == (True, None)

    assert channel.received == b'ls\r'


def test_a_host_that_stops_reading_is_reported_not_hidden(channel, monkeypatch):
    # str(socket.timeout()) is empty, which the handler reads as "no error".
    monkeypatch.setattr(ssh_manager, 'INPUT_TURN_TIMEOUT_S', 0.05)
    channel.window = MAX_SEND
    started = time.monotonic()

    ok, error = ssh_manager.send_ssh_input('sess-input', 'x' * 100_000)

    assert (ok, error) == (False, ssh_manager.INPUT_STALLED)
    assert error
    assert time.monotonic() - started < 2
