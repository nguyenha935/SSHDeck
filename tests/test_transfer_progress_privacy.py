"""Transfer progress reaches the socket that asked for the transfer, and only it.

Restated (class a): uploads now stream over HTTP POST /api/upload through
``sftp_handler.upload_file_stream`` rather than Socket.IO ``upload_file`` /
``upload_file_binary``. Both the streaming upload and the two download helpers
emit only to ``to_sid`` (and nothing without one), and ``POST /api/upload``
verifies that ``socket_sid`` belongs to ``current_user.id`` before emitting.
"""
import io
from contextlib import contextmanager

import pytest

from app import binary_transfer, sftp_handler


class FakeSocketIO:
    def __init__(self):
        self.emits = []

    def emit(self, event, payload=None, **kwargs):
        self.emits.append((event, payload, kwargs))


class FakeRemoteFile:
    def __init__(self, data):
        self.data = data
        self.pos = 0
        self.written = bytearray()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, chunk):
        self.written.extend(chunk)

    def read(self, size):
        chunk = self.data[self.pos:self.pos + size]
        self.pos += len(chunk)
        return chunk


class FakeSFTP:
    def __init__(self, data):
        self.data = data
        self.files = {}

    def file(self, path, mode):
        rf = FakeRemoteFile(self.data if 'r' in mode else b'')
        self.files[path] = rf
        return rf

    def stat(self, path):
        return type('Stat', (), {'st_size': len(self.data), 'st_mode': 0o100644,
                                 'st_uid': 0, 'st_gid': 0})()

    # An upload is written beside the file and renamed over it.
    def normalize(self, path):
        return path

    def chmod(self, path, mode):
        pass

    def posix_rename(self, old, new):
        self.files[new] = self.files.pop(old)


@pytest.fixture
def remote(monkeypatch):
    # Four 64 KiB chunks, so every transfer emits several progress events.
    data = b'x' * 200_000

    @contextmanager
    def fake_session(session_id):
        yield FakeSFTP(data), 'session'

    monkeypatch.setattr(sftp_handler, 'sftp_session', fake_session)
    return data


TRANSFERS = {
    'stream upload': lambda sio, sid, data: sftp_handler.upload_file_stream(
        's1', 'a.bin', io.BytesIO(data), '/tmp/a.bin', total_size=len(data),
        socketio_instance=sio, to_sid=sid, overwrite=True),
    'binary download': lambda sio, sid, data: binary_transfer.handle_binary_download(
        's1', '/tmp/a.bin', socketio_instance=sio, to_sid=sid),
    'chunked download': lambda sio, sid, data: sftp_handler.download_file_chunked(
        's1', '/tmp/a.bin', socketio_instance=sio, to_sid=sid),
}


@pytest.mark.parametrize('name', sorted(TRANSFERS))
def test_every_transfer_event_names_the_requesting_socket(remote, name):
    sio = FakeSocketIO()
    result = TRANSFERS[name](sio, 'sock-A', remote)

    assert result[1] is None, result
    assert len(sio.emits) >= 4
    assert {event for event, _payload, _kw in sio.emits} <= {'file_progress', 'file_complete'}
    assert [kw for _event, _payload, kw in sio.emits] == [{'to': 'sock-A'}] * len(sio.emits)


@pytest.mark.parametrize('name', sorted(TRANSFERS))
def test_with_no_socket_to_name_nothing_is_sent(remote, name):
    sio = FakeSocketIO()
    result = TRANSFERS[name](sio, None, remote)

    assert result[1] is None, result
    assert sio.emits == []


def test_download_handlers_and_http_upload_scope_progress_to_owner_socket(app, client, monkeypatch):
    from flask import request
    from app.auth import register_socket_session, register_user
    from app.models import db, SSHSession
    import app.socket_events as socket_events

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

    monkeypatch.setattr(binary_transfer, 'handle_binary_download',
                        recorder('binary download', (None, 'stopped here')))
    monkeypatch.setattr(sftp_handler, 'download_file_chunked',
                        recorder('chunked download', (None, 'stopped here')))
    monkeypatch.setattr(sftp_handler, 'upload_file_stream',
                        recorder('stream upload', (True, None)))
    monkeypatch.setattr(socket_events, 'emit', lambda *_a, **_k: None)

    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'sock-owner'
        socket_events.handle_download_file({'session_id': 's1', 'remote_path': '/tmp/a'})
        socket_events.handle_download_file_binary({'session_id': 's1', 'remote_path': '/tmp/a'})

    assert calls['binary download'].get('to_sid') == 'sock-owner'
    assert calls['chunked download'].get('to_sid') == 'sock-owner'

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
