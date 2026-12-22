"""Upload progress reaches the socket that asked for the transfer, and only it.

Restated (class a): uploads now stream over HTTP POST /api/upload through
``sftp_handler.upload_file_stream`` rather than Socket.IO ``upload_file`` /
``upload_file_binary``. It emits only to ``to_sid`` (and nothing without one),
and ``POST /api/upload`` verifies that ``socket_sid`` belongs to
``current_user.id`` before emitting. Restated again: the two download helpers
this file also covered are gone; tests/test_downloads.py holds the same rule
for the HTTP downloads that replaced them.
"""
import io
from contextlib import contextmanager

import pytest

from app import sftp_handler


class FakeSocketIO:
    def __init__(self):
        self.emits = []

    def emit(self, event, payload=None, **kwargs):
        self.emits.append((event, payload, kwargs))


class FakeRemoteFile:
    _reqs = ()

    def __init__(self):
        self.written = bytearray()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def set_pipelined(self, on):
        pass

    def write(self, chunk):
        self.written.extend(chunk)


class FakeSFTP:
    def file(self, path, mode):
        return FakeRemoteFile()

    # An upload is written beside the file and renamed over it.
    def normalize(self, path):
        return path

    def stat(self, path):
        return type('Stat', (), {'st_mode': 0o100644, 'st_uid': 0, 'st_gid': 0})()

    def chmod(self, path, mode):
        pass

    def posix_rename(self, old, new):
        pass


@pytest.fixture
def remote(monkeypatch):
    # Four 64 KiB chunks, so every transfer emits several progress events.
    data = b'x' * 200_000

    @contextmanager
    def fake_session(session_id):
        yield FakeSFTP()

    monkeypatch.setattr(sftp_handler, 'transfer_session', fake_session)
    return data


def upload(sio, sid, data):
    return sftp_handler.upload_file_stream(
        's1', 'a.bin', io.BytesIO(data), '/tmp/a.bin', total_size=len(data),
        socketio_instance=sio, to_sid=sid, overwrite=True)


def test_every_transfer_event_names_the_requesting_socket(remote):
    sio = FakeSocketIO()
    assert upload(sio, 'sock-A', remote) == (True, None)

    assert len(sio.emits) >= 4
    assert {event for event, _payload, _kw in sio.emits} <= {'file_progress', 'file_complete'}
    assert [kw for _event, _payload, kw in sio.emits] == [{'to': 'sock-A'}] * len(sio.emits)


def test_with_no_socket_to_name_nothing_is_sent(remote):
    sio = FakeSocketIO()
    assert upload(sio, None, remote) == (True, None)
    assert sio.emits == []


def test_http_upload_scopes_progress_to_owner_socket(app, client, monkeypatch):
    from app.auth import register_socket_session, register_user
    from app.models import db, SSHSession

    with app.app_context():
        owner, err1 = register_user('progressowner', 'progress-password-123')
        other, err2 = register_user('progressother', 'progress-password-123')
        assert err1 is None and err2 is None
        db.session.add(SSHSession(session_id='s1', user_id=owner.id, host='h', port=22,
                                  username='root', connected=True))
        register_socket_session(owner.id, 'sock-owner')
        register_socket_session(other.id, 'sock-other')
        db.session.commit()

    calls = {}

    def recorder(name, result):
        def record(*_args, **kwargs):
            calls[name] = kwargs
            return result
        return record

    monkeypatch.setattr(sftp_handler, 'upload_file_stream',
                        recorder('stream upload', (True, None)))

    resp = client.post('/login', data={'username': 'progressowner', 'password': 'progress-password-123'})
    assert resp.status_code == 302

    # Own socket_sid is accepted.
    r1 = client.post('/api/upload', data={
        'file': (io.BytesIO(b'abc'), 'a.bin'),
        'file_size': '3',
        'session_id': 's1',
        'remote_path': '/tmp/a.bin',
        'socket_sid': 'sock-owner',
    })
    assert r1.status_code == 200
    assert calls['stream upload'].get('to_sid') == 'sock-owner'

    # Foreign user's socket_sid is silently dropped (to_sid=None, never leaks progress).
    calls.clear()
    r2 = client.post('/api/upload', data={
        'file': (io.BytesIO(b'abc'), 'a.bin'),
        'file_size': '3',
        'session_id': 's1',
        'remote_path': '/tmp/a.bin',
        'socket_sid': 'sock-other',
    })
    assert r2.status_code == 200
    assert calls['stream upload'].get('to_sid') is None
