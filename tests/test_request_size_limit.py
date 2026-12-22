"""Every HTTP request body is bounded; the signed-in upload alone has a larger cap.

Werkzeug 3.1.9 stopped bounding urlencoded forms by max_form_memory_size
(pallets/werkzeug#3251), so MAX_CONTENT_LENGTH is the only bound left.
MEASURED 2026-10-09 without it: a 64 MB POST /login, before any login, was
read whole. CSRF is ON wherever it matters: CSRFProtect reads the form -- the
whole body -- before any view, so the bound has to hold ahead of it.
"""
import io

import pytest

import config

PASSWORD = 'size-limit-password'
MB = 1024 * 1024


class Body(io.RawIOBase):
    """A request body of `size` bytes that records how much of it was read.

    Seekable because the test client measures a stream by seeking to its end;
    a seek reads nothing.
    """

    def __init__(self, size):
        self.size = self.left = size
        self.read_bytes = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.size - self.left

    def seek(self, offset, whence=io.SEEK_SET):
        target = {io.SEEK_SET: 0, io.SEEK_CUR: self.tell(), io.SEEK_END: self.size}[whence] + offset
        self.left = self.size - target
        return target

    def readinto(self, buffer):
        n = min(len(buffer), self.left)
        buffer[:n] = b'x' * n
        self.left -= n
        self.read_bytes += n
        return n


def post_body(client, path, size, content_type):
    body = Body(size)
    response = client.post(path, input_stream=body, content_length=size,
                           content_type=content_type)
    return response, body


def upload(client, size):
    return client.post('/api/upload', data={
        'file': (io.BytesIO(b'x' * size), 'f.bin'),
        'session_id': 'no-such-session', 'remote_path': '/tmp'})


@pytest.fixture
def signed_in(app, client):
    with app.app_context():
        from app.auth import register_user
        register_user('sizeuser', PASSWORD)
    response = client.post('/login', data={'username': 'sizeuser', 'password': PASSWORD})
    assert response.status_code == 302
    return client


def test_the_bound_is_one_megabyte_and_the_upload_cap_is_larger(app):
    assert app.config['MAX_CONTENT_LENGTH'] == config.MAX_REQUEST_SIZE == MB
    assert config.MAX_UPLOAD_SIZE > config.MAX_REQUEST_SIZE


def test_a_huge_form_before_login_is_refused_unread(app, client):
    app.config['WTF_CSRF_ENABLED'] = True
    response, body = post_body(client, '/login', 64 * MB,
                               'application/x-www-form-urlencoded')
    assert response.status_code == 413
    assert body.read_bytes == 0


@pytest.mark.parametrize('size, status', [
    (MB, 400),       # read, then refused for its missing CSRF token
    (MB + 1, 413),
])
def test_the_form_bound_is_exact(app, client, size, status):
    app.config['WTF_CSRF_ENABLED'] = True
    body = b'username=a&password=' + b'x' * (size - 20)
    response = client.post('/login', data=body,
                           content_type='application/x-www-form-urlencoded')
    assert response.status_code == status


def test_json_is_bounded_too(signed_in):
    response = signed_in.post('/api/account/password', data=b'{"x": "' + b'y' * 2 * MB + b'"}',
                              content_type='application/json')
    assert response.status_code == 413


def test_the_signed_in_upload_passes_the_bound_before_csrf_reads_it(app, signed_in):
    app.config['WTF_CSRF_ENABLED'] = True
    response = upload(signed_in, 5 * MB)
    # Parsed whole, then refused for the token this test does not send.
    assert response.status_code == 400 and b'CSRF' in response.data


def test_the_signed_in_upload_reaches_its_view(signed_in):
    response = upload(signed_in, 5 * MB)
    assert (response.status_code, response.get_json()) == (403, {'error': 'Unauthorized'})


def test_an_upload_over_its_cap_is_refused_unread_in_json(app, signed_in):
    # RESTATED: the body also holds the form fields and their boundaries, so a
    # file of exactly the cap is a slightly larger body. The file itself is
    # still held to the cap, in the view (tests/test_file_writes.py).
    app.config['WTF_CSRF_ENABLED'] = True
    response, body = post_body(signed_in, '/api/upload',
                               config.MAX_UPLOAD_SIZE + 64 * 1024 + 1,
                               'multipart/form-data; boundary=b')
    assert response.status_code == 413
    assert response.get_json() == {'error': 'File too large. Maximum: 100MB'}
    assert body.read_bytes == 0


def test_an_upload_before_login_keeps_the_small_bound(app, client):
    app.config['WTF_CSRF_ENABLED'] = True
    response = upload(client, 5 * MB)
    assert response.status_code == 413


def test_socketio_buffer_and_unauth_polling_caps_are_configured(app):
    from app import socketio
    assert config.SOCKETIO_MAX_HTTP_BUFFER_SIZE == max(
        config.MAX_REQUEST_SIZE, config.MAX_EDITOR_FILE_SIZE * 2)
    assert config.SOCKETIO_MAX_HTTP_BUFFER_SIZE == 10 * MB
    assert config.SOCKETIO_UNAUTH_MAX_BODY == 64 * 1024
    assert socketio.server.eio.max_http_buffer_size == config.SOCKETIO_MAX_HTTP_BUFFER_SIZE


def test_wsgi_chain_places_proxyfix_outside_socket_polling_guard(monkeypatch):
    from werkzeug.middleware.proxy_fix import ProxyFix
    from app import create_app, SocketPollingSizeGuard

    monkeypatch.setenv('TRUSTED_PROXIES', '1')
    proxied_app = create_app()
    assert isinstance(proxied_app.wsgi_app, ProxyFix)
    assert isinstance(proxied_app.wsgi_app.app, SocketPollingSizeGuard)


def test_unauthenticated_socketio_polling_over_64kb_is_refused_unread(app, client):
    response, body = post_body(
        client, '/socket.io/?EIO=4&transport=polling', 128 * 1024, 'text/plain')
    assert response.status_code == 413
    assert body.read_bytes == 0

    # Empty or bogus sid also cannot bypass the guard.
    for qs in ('?EIO=4&transport=polling&sid=', '?EIO=4&transport=polling&sid=bogus-sid'):
        resp, b2 = post_body(client, f'/socket.io/{qs}', 128 * 1024, 'text/plain')
        assert resp.status_code == 413
        assert b2.read_bytes == 0


def test_unauthenticated_chunked_socketio_polling_aborts_at_64kb_plus_one(app):
    from app import SocketPollingSizeGuard

    class ChunkedBody(io.RawIOBase):
        def __init__(self, size):
            self.left = size
            self.read_bytes = 0

        def readable(self):
            return True

        def readinto(self, buf):
            n = min(len(buf), self.left, 8192)
            buf[:n] = b'a' * n
            self.left -= n
            self.read_bytes += n
            return n

    def inner(environ, start_response):
        stream = environ['wsgi.input']
        while stream.read(16384):
            pass
        start_response('200 OK', [('Content-Type', 'text/plain')])
        return [b'ok']

    guard = SocketPollingSizeGuard(inner, max_unauth_bytes=64 * 1024)
    body = ChunkedBody(256 * 1024)
    statuses = []
    guard({
        'REQUEST_METHOD': 'POST',
        'PATH_INFO': '/socket.io/',
        'QUERY_STRING': 'EIO=4&transport=polling',
        'wsgi.input': body,
    }, lambda status, _hdrs: statuses.append(status))
    assert statuses == ['413 Payload Too Large']
    assert body.read_bytes <= 64 * 1024 + 1


def test_authenticated_eio_sid_passes_guard_and_revokes_on_disconnect(app):
    from app import SocketPollingSizeGuard
    import app.socket_events as se

    # None / empty can never be inserted into the authenticated set.
    assert se.mark_authenticated_socket(None, None) is False
    assert se.mark_authenticated_socket('sio-x', None) is False
    assert se.mark_authenticated_socket('sio-x', '') is False
    assert se.is_authenticated_eio_sid(None) is False
    assert se.is_authenticated_eio_sid('') is False

    seen = []
    def inner(environ, start_response):
        seen.append(environ.get('CONTENT_LENGTH'))
        start_response('200 OK', [('Content-Type', 'text/plain')])
        return [b'ok']

    guard = SocketPollingSizeGuard(inner, max_unauth_bytes=64 * 1024)
    assert se.mark_authenticated_socket('sio-auth-1', 'eio-auth-1') is True
    try:
        statuses = []
        guard({
            'REQUEST_METHOD': 'POST',
            'PATH_INFO': '/socket.io/',
            'QUERY_STRING': 'EIO=4&transport=polling&sid=eio-auth-1',
            'CONTENT_LENGTH': str(2 * MB),
            'wsgi.input': Body(2 * MB),
        }, lambda status, _hdrs: statuses.append(status))
        assert statuses == ['200 OK']
        assert seen == [str(2 * MB)]
    finally:
        se.unmark_authenticated_socket('sio-auth-1')

    # After disconnect/unmark, the same eio_sid is rejected unread again.
    assert se.is_authenticated_eio_sid('eio-auth-1') is False
    statuses2 = []
    b_after = Body(2 * MB)
    guard({
        'REQUEST_METHOD': 'POST',
        'PATH_INFO': '/socket.io/',
        'QUERY_STRING': 'EIO=4&transport=polling&sid=eio-auth-1',
        'CONTENT_LENGTH': str(2 * MB),
        'wsgi.input': b_after,
    }, lambda status, _hdrs: statuses2.append(status))
    assert statuses2 == ['413 Payload Too Large']
    assert b_after.read_bytes == 0


def test_upload_stream_handles_zero_byte_file_and_enforces_max_bytes(app, signed_in, monkeypatch):
    from contextlib import contextmanager
    from app import sftp_handler
    from app.models import db, SSHSession, User

    with app.app_context():
        u = User.query.filter_by(username='sizeuser').first()
        db.session.add(SSHSession(session_id='s-zero', user_id=u.id, host='h',
                                  port=22, username='root', connected=True))
        db.session.commit()

    written = {}
    class FakeRF:
        _reqs = ()
        def __init__(self, path):
            self.path = path
            written[path] = bytearray()
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def set_pipelined(self, on): pass
        def write(self, data): written[self.path].extend(data)
    # RESTATED: an upload lands in a temp file and is renamed, so the fake
    # server has those calls too.
    class FakeSFTP:
        def file(self, path, mode): return FakeRF(path)
        def normalize(self, path): return path
        def stat(self, path): raise FileNotFoundError(path)
        def rename(self, old, new): written[new] = written.pop(old)
        def remove(self, path): del written[path]

    @contextmanager
    def fake_sess(_sid):
        yield FakeSFTP()

    monkeypatch.setattr(sftp_handler, 'transfer_session', fake_sess)

    # 0-byte upload succeeds cleanly without ZeroDivisionError.
    resp = signed_in.post('/api/upload', data={
        'file': (io.BytesIO(b''), 'empty.txt'),
        'file_size': '0',
        'session_id': 's-zero',
        'remote_path': '/tmp/empty.txt',
    })
    assert resp.status_code == 200
    assert resp.get_json() == {'success': True, 'filename': 'empty.txt'}
    assert written['/tmp/empty.txt'] == bytearray(b'')

    # Stream hard cap aborts oversized stream cleanly.
    ok, err = sftp_handler.upload_file_stream(
        's-zero', 'big.bin', io.BytesIO(b'z' * 2048), '/tmp/big.bin',
        total_size=1024, max_bytes=1024)
    assert ok is False and 'File too large' in err
    assert list(written) == ['/tmp/empty.txt']

    # Internal SFTP error details are filtered to safe JSON messages.
    monkeypatch.setattr(sftp_handler, 'upload_file_stream',
                        lambda **kw: (False, 'Traceback /secret/internal/path boom'))
    resp_err = signed_in.post('/api/upload', data={
        'file': (io.BytesIO(b'hi'), 'a.txt'),
        'file_size': '2',
        'session_id': 's-zero',
        'remote_path': '/tmp/a.txt',
    })
    assert resp_err.status_code == 500
    assert resp_err.get_json() == {'error': 'Upload failed'}


def test_api_upload_rejects_oversized_seekable_payload_before_opening_remote_file(
        app, signed_in, monkeypatch):
    """QA-PR3-1: a spoofed small file_size or omitted file_size on a seekable
    FileStorage larger than MAX_UPLOAD_SIZE must return HTTP 413 BEFORE opening
    sftp.file (never truncating/corrupting an existing remote file)."""
    from contextlib import contextmanager
    import config
    from app import sftp_handler
    from app.models import db, SSHSession, User

    with app.app_context():
        u = User.query.filter_by(username='sizeuser').first()
        db.session.add(SSHSession(session_id='s-spoof', user_id=u.id, host='h',
                                  port=22, username='root', connected=True))
        db.session.commit()

    monkeypatch.setattr(config, 'MAX_UPLOAD_SIZE', 1024)

    written = {}

    class FakeRF:
        _reqs = ()
        def __init__(self, path):
            self.path = path
            written[path] = bytearray()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def set_pipelined(self, on):
            pass

        def write(self, data):
            written[self.path].extend(data)

    class FakeSFTP:
        def file(self, path, mode):
            return FakeRF(path)

    @contextmanager
    def fake_sess(_sid):
        yield FakeSFTP()

    monkeypatch.setattr(sftp_handler, 'transfer_session', fake_sess)

    from flask import request as flask_request

    # (0) Werkzeug RequestEntityTooLarge inside api_upload must return 413 (never 500).
    resp_werkzeug = signed_in.post('/api/upload', data={
        'file': (io.BytesIO(b'w' * 2048), 'werkzeug.bin'),
        'file_size': '10',
        'session_id': 's-spoof',
        'remote_path': '/tmp/existing-target.bin',
    })
    assert resp_werkzeug.status_code == 413
    assert written == {}

    def _widen_request_cap():
        flask_request.max_content_length = 16384

    app.before_request_funcs.setdefault(None, []).append(_widen_request_cap)
    try:
        # (a) Spoofed small file_size='10' with 2048-byte seekable stream
        resp_spoof = signed_in.post('/api/upload', data={
            'file': (io.BytesIO(b'x' * 2048), 'spoof.bin'),
            'file_size': '10',
            'session_id': 's-spoof',
            'remote_path': '/tmp/existing-target.bin',
        })
        assert resp_spoof.status_code == 413
        assert written == {}

        # (b) Omitted file_size with 2048-byte seekable stream
        resp_omit = signed_in.post('/api/upload', data={
            'file': (io.BytesIO(b'y' * 2048), 'omit.bin'),
            'session_id': 's-spoof',
            'remote_path': '/tmp/existing-target.bin',
        })
        assert resp_omit.status_code == 413
        assert written == {}
    finally:
        app.before_request_funcs[None].remove(_widen_request_cap)


# ---- a WebSocket is asked who it is before it may send anything -------------

WEBSOCKET = {'Upgrade': 'websocket', 'Connection': 'Upgrade'}


def in_place_of_engineio(app, monkeypatch):
    """The list of paths that got past the guard."""
    passed = []

    def inner(environ, start_response):
        passed.append(environ['PATH_INFO'])
        start_response('200 OK', [('Content-Type', 'text/plain')])
        return [b'ok']

    monkeypatch.setattr(app.wsgi_app, 'wsgi_app', inner)
    return passed


@pytest.mark.parametrize('url', [
    '/socket.io/?EIO=4&transport=websocket',
    '/socket.io/?EIO=4&transport=websocket&sid=a-polling-sid',
    '/socket.io/below?EIO=4&transport=websocket',
])
def test_a_websocket_nobody_signed_in_for_is_refused(app, client, monkeypatch, url):
    """Its frames were decoded under the 10 MB signed-in limit from the first."""
    passed = in_place_of_engineio(app, monkeypatch)
    assert client.get(url, headers=WEBSOCKET).status_code == 401
    assert passed == []


@pytest.mark.parametrize('cookies_gone, status', [
    ([], 200),
    (['sshdeck_session'], 200),
    (['sshdeck_remember'], 200),
    (['sshdeck_session', 'sshdeck_remember'], 401),
])
def test_a_signed_in_websocket_passes_by_either_cookie(
        app, client, monkeypatch, cookies_gone, status):
    """The Flask session ends after 30 minutes; a page then reconnects with the
    remember cookie alone."""
    from flask import g
    from app.auth import register_user
    from app.models import User, db

    def handshake():
        # The app fixture keeps one application context for the whole test, and
        # Flask-Login its answer in it; a real handshake has a context of its own.
        g.pop('_login_user', None)
        return client.get('/socket.io/?EIO=4&transport=websocket',
                          headers=WEBSOCKET).status_code

    register_user('sockuser', PASSWORD)
    client.post('/login', data={'username': 'sockuser', 'password': PASSWORD,
                                'remember': 'on'})
    for name in cookies_gone:
        client.delete_cookie(name)
    in_place_of_engineio(app, monkeypatch)
    assert handshake() == status

    User.query.filter_by(username='sockuser').update({'is_locked': True})
    db.session.commit()
    assert handshake() == 401


def test_a_page_whose_sign_in_lapsed_still_gets_its_answer_by_polling(app, client, monkeypatch):
    passed = in_place_of_engineio(app, monkeypatch)
    assert client.get('/socket.io/?EIO=4&transport=polling').status_code == 200
    assert passed == ['/socket.io/']


def test_the_polling_cap_covers_everything_engineio_answers(client):
    response, body = post_body(client, '/socket.io/below?EIO=4&transport=polling',
                               128 * 1024, 'text/plain')
    assert response.status_code == 413
    assert body.read_bytes == 0
