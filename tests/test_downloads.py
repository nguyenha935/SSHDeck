"""Downloads stream over HTTP, each on an SFTP channel of its own.

Until this, a file travelled as ONE Socket.IO message on the socket that also
carries the terminals: they froze while it was on the wire, a message longer
than the ping limit lost the file, the whole file sat in memory, and its SFTP
channel was the one every listing waited for. A folder was read with no bound,
so /dev/zero inside it never ended, and what could not be read was left out
without a word.

Every row runs against a real SFTP server in this process (tests/sftp_host.py)
and through the real event, route and generator.
"""
import io
import os
import stat
import threading
import time
import zipfile

import pytest
from flask import g, request

from tests.sftp_host import Host


@pytest.fixture
def host(tmp_path):
    root = tmp_path / 'host'
    root.mkdir()
    host = Host(root)
    yield host
    host.close()


@pytest.fixture
def page(app, client, host, monkeypatch):
    """A signed-in page with one SSH session on `host`."""
    from app import downloads, socket_events, ssh_manager
    from app.auth import register_socket_session, register_user
    from app.models import db

    class Page:
        events = []

        def ask(self, path, sid='sock-1', session='s1'):
            with app.test_request_context('/socket.io'):
                request.sid = sid
                return socket_events.handle_request_download(
                    {'session_id': session, 'remote_path': path})

        def follow(self, tokens, sid):
            with app.test_request_context('/socket.io'):
                request.sid = sid
                socket_events.handle_follow_downloads({'tokens': tokens})

        def fetch(self, token, **kwargs):
            return client.get(f'/api/files/download/{token}', **kwargs)

        def ended(self):
            return [p for name, p, _to in self.events if name == 'download_ended']

    page = Page()
    page.events = []
    user, error = register_user('downloader', 'download-password-1')
    assert error is None
    other, error = register_user('someoneelse', 'download-password-2')
    assert error is None
    register_socket_session(user.id, 'sock-1')
    register_socket_session(user.id, 'sock-2')
    register_socket_session(other.id, 'sock-other')
    db.session.commit()
    client.post('/login', data={'username': 'downloader',
                                'password': 'download-password-1'})
    monkeypatch.setattr(downloads.socketio, 'emit',
                        lambda name, payload, to=None: page.events.append((name, payload, to)))
    with ssh_manager.sessions_lock:
        ssh_manager.sessions['s1'] = {
            'connected': True, 'client': host.client, 'user_id': str(user.id),
            '_sftp_owner_token': 'owner'}
    yield page
    with ssh_manager.sessions_lock:
        ssh_manager.sessions.pop('s1', None)
    downloads._downloads.clear()


def put(host, path, data=b'x'):
    real = host.real(path)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, 'wb') as f:
        f.write(data)
    return data


def someone_else(app):
    # The app fixture keeps one app context open, and Flask-Login caches the
    # user there; a real request starts with none.
    g.pop('_login_user', None)
    return app.test_client()


def names(response):
    return zipfile.ZipFile(io.BytesIO(response.data)).namelist()


# ── one file ─────────────────────────────────────────────────────────────────

def test_a_file_arrives_whole_under_its_own_name(host, page):
    data = put(host, '/home/u/Báo cáo "quý" 3.bin', os.urandom(700_001))
    ticket = page.ask('/home/u/Báo cáo "quý" 3.bin')
    assert (ticket['success'], ticket['size']) == (True, len(data))

    response = page.fetch(ticket['token'])
    assert response.status_code == 200
    assert response.data == data
    assert response.headers['Content-Length'] == str(len(data))
    assert response.headers['Content-Type'] == 'application/octet-stream'
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['Cache-Control'] == 'no-store'
    disposition = response.headers['Content-Disposition']
    assert disposition.startswith('attachment;')
    assert "filename*=UTF-8''B%C3%A1o%20c%C3%A1o%20%22qu%C3%BD%22%203.bin" in disposition
    assert disposition.isascii()
    assert page.ended() == [{
        'token': ticket['token'], 'status': 'complete', 'error': None,
        'filename': 'Báo cáo "quý" 3.bin', 'skipped': 0}]
    assert {to for _name, _payload, to in page.events} == {'sock-1'}


def test_a_name_cannot_add_a_header(host, page):
    put(host, '/home/u/a\r\nSet-Cookie: x=1')
    response = page.fetch(page.ask('/home/u/a\r\nSet-Cookie: x=1')['token'])
    assert response.data == b'x'
    assert 'x=1' not in str(response.headers.getlist('Set-Cookie'))
    assert 'filename="a__Set-Cookie: x=1"' in response.headers['Content-Disposition']


def test_an_image_can_fill_an_img_and_nothing_can_be_a_page(host, page):
    for name, mimetype in (('pic.PNG', 'image/png'), ('logo.svg', 'image/svg+xml'),
                           ('page.html', 'application/octet-stream')):
        put(host, f'/home/u/{name}', b'<script>')
        response = page.fetch(page.ask(f'/home/u/{name}')['token'])
        assert (response.data, response.mimetype) == (b'<script>', mimetype)
        assert response.headers['Content-Disposition'].startswith('attachment;')


def test_the_link_works_once_and_only_for_the_user_it_was_made_for(app, host, page):
    put(host, '/home/u/a.txt', b'secret')
    ticket = page.ask('/home/u/a.txt')

    stranger = someone_else(app)
    stranger.post('/login', data={'username': 'someoneelse',
                                  'password': 'download-password-2'})
    assert stranger.get(f"/api/files/download/{ticket['token']}").status_code == 404
    g.pop('_login_user', None)

    assert page.fetch(ticket['token']).data == b'secret'
    assert page.fetch(ticket['token']).status_code == 404


def test_another_users_session_cannot_be_asked(host, page):
    put(host, '/home/u/a.txt')
    assert page.ask('/home/u/a.txt', sid='sock-other') == {
        'success': False, 'error': 'Unauthorized access to session/connection'}


def test_an_unused_link_expires_after_a_minute(host, page, monkeypatch):
    from app import downloads
    put(host, '/home/u/a.txt')
    token = page.ask('/home/u/a.txt')['token']
    real = time.monotonic
    monkeypatch.setattr(downloads.time, 'monotonic', lambda: real() + 61)
    assert page.fetch(token).status_code == 404


def test_an_expired_sign_in_ends_the_download_with_the_reason(app, host, page):
    """A redirect would be saved: the login page, under the file's name."""
    put(host, '/home/u/a.txt', b'secret')
    ticket = page.ask('/home/u/a.txt')
    response = someone_else(app).get(f"/api/files/download/{ticket['token']}")
    assert response.status_code == 401
    assert b'secret' not in response.data
    assert [(e['status'], e['error']) for e in page.ended()] == [
        ('failed', 'Your sign-in has expired. Sign in again')]


def test_a_refusal_is_the_reply_to_the_request(host, page):
    """silent-18: the error used to be a separate frame naming no file."""
    for name in ('locked.txt', 'pipe', 'huge.iso'):
        put(host, f'/home/u/{name}')
    host.unreadable.add('/home/u/locked.txt')
    host.modes['/home/u/pipe'] = stat.S_IFIFO | 0o644
    host.sizes['/home/u/huge.iso'] = 101 * 1024 * 1024
    for path, reason in (
            ('/home/u/gone.txt', 'No such file'),
            ('/home/u/locked.txt', 'Permission denied'),
            ('/home/u/pipe', 'This is not a file or a folder'),
            ('/home/u/huge.iso', 'File too large for download. Maximum: 100 MB'),
            ('../../etc/shadow', 'Invalid remote path')):
        reply = page.ask(path)
        assert reply['success'] is False
        assert reason in reply['error']
    assert '/home/u/pipe' not in host.opened
    assert page.events == []


def test_a_file_that_reports_no_size_is_read_to_its_end(host, page):
    """files-38: /proc/cpuinfo answered 'division by zero'."""
    data = put(host, '/proc/cpuinfo', b'model name\n' * 600)
    host.sizes['/proc/cpuinfo'] = 0
    response = page.fetch(page.ask('/proc/cpuinfo')['token'])
    assert response.data == data
    assert 'Content-Length' not in response.headers


def test_a_file_that_never_ends_stops_at_the_limit(host, page, monkeypatch):
    """LIM-6: only the reported size was compared with the limit."""
    import config
    monkeypatch.setattr(config, 'MAX_DOWNLOAD_SIZE', 300_000)
    put(host, '/dev/zeroish')
    host.sizes['/dev/zeroish'] = 0
    host.endless.add('/dev/zeroish')
    ticket = page.ask('/dev/zeroish')
    with pytest.raises(Exception, match='Stopped at the maximum'):
        page.fetch(ticket['token']).data
    assert sum(length for _path, _offset, length in host.reads) < 500_000
    assert page.ended()[0]['status'] == 'failed'


def test_a_file_that_got_shorter_is_a_failure_not_a_short_file(host, page):
    put(host, '/home/u/log', b'x' * 100_000)
    host.sizes['/home/u/log'] = 150_000
    with pytest.raises(Exception, match='got shorter'):
        page.fetch(page.ask('/home/u/log')['token']).data
    assert page.ended()[0]['status'] == 'failed'


@pytest.mark.parametrize('longest_read', [1 << 20, 10_000])
def test_reads_are_requested_ahead_within_the_memory_bound(host, longest_read):
    """files-20: one 32 KB read per round trip. A server may answer a read with
    fewer bytes than asked; the rest must not be skipped."""
    from app import sftp_handler
    data = put(host, '/big', os.urandom(3_000_000))
    host.longest_read = longest_read
    sftp = sftp_handler.open_bounded_sftp(host.client)
    with sftp.file('/big', 'rb') as remote:
        pieces = sftp.read_ahead(remote, len(data))
        host.read_gate.clear()
        got = []
        reader = threading.Thread(target=lambda: got.extend(pieces), daemon=True)
        reader.start()
        time.sleep(0.3)
        in_flight = len(sftp._expecting)
        host.read_gate.set()
        reader.join(20)
    assert b''.join(got) == data
    assert in_flight == sftp_handler.READS_IN_FLIGHT


# ── the session stays usable, and everything ends ────────────────────────────

def test_a_listing_is_answered_while_a_download_runs(host, page):
    """files-21: both used one channel behind one lock."""
    from app import sftp_handler
    put(host, '/home/u/big', b'x' * 1_000_000)
    body = page.fetch(page.ask('/home/u/big')['token']).response
    started = iter(body)
    next(started)

    box = {}
    lister = threading.Thread(
        target=lambda: box.update(result=sftp_handler.list_directory('s1', '/home/u')),
        daemon=True)
    lister.start()
    lister.join(5)
    assert [f['name'] for f in box['result'][0]] == ['big']
    body.close()


def test_the_browser_going_away_frees_the_channel_and_the_slot(host, page, monkeypatch):
    import config
    monkeypatch.setattr(config, 'MAX_DOWNLOADS_PER_USER', 1)
    put(host, '/home/u/big', b'x' * 1_000_000)
    body = page.fetch(page.ask('/home/u/big')['token']).response
    next(iter(body))
    assert '1 downloads are already running' in page.ask('/home/u/big')['error']

    body.close()
    assert [e['status'] for e in page.ended()] == ['cancelled']
    deadline = time.monotonic() + 5
    while host.server_side._channels.values() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert host.server_side._channels.values() == []
    assert page.ask('/home/u/big')['success'] is True


def test_a_body_that_was_never_started_is_settled_too(host, page):
    from app import downloads
    put(host, '/home/u/a.txt')
    token = page.ask('/home/u/a.txt')['token']
    user_id = downloads._downloads[token].user_id
    downloads.respond(token, user_id).close()
    assert [e['status'] for e in page.ended()] == ['cancelled']


def test_a_host_that_goes_silent_ends_the_download(host, page, monkeypatch):
    from app import sftp_handler
    monkeypatch.setattr(sftp_handler, 'SFTP_IO_TIMEOUT_S', 0.5)
    put(host, '/home/u/big', b'x' * 1_000_000)
    token = page.ask('/home/u/big')['token']
    host.read_gate.clear()
    with pytest.raises(sftp_handler.SFTPOperationError):
        page.fetch(token).data
    assert page.ended()[0]['error'] == sftp_handler.SERVER_SILENT


def test_a_moving_transfer_keeps_its_quick_connection_from_the_idle_cleanup(
        host, page, monkeypatch):
    """It was closed 5 minutes after the transfer STARTED."""
    from app import connection_pool, downloads, sftp_handler, ssh_manager
    pool = connection_pool.temp_connection_pool
    record = {'client': host.client, 'sftp': None, 'last_used': 0,
              'user_id': ssh_manager.sessions['s1']['user_id'], 'host': 'h',
              'port': 22, 'username': 'u', 'created_at': 0}
    monkeypatch.setitem(pool.connections, 'quick', record)
    monkeypatch.setattr(downloads, 'PROGRESS_EVERY_S', 0)
    put(host, '/home/u/big', b'x' * 500_000)
    pieces = iter(page.fetch(page.ask('/home/u/big', session='quick')['token']).response)
    next(pieces)
    record['last_used'] = 0
    list(pieces)
    assert record['last_used'] > 0

    class Watched(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                seen.append(record['last_used'])
                record['last_used'] = 0
            return super().read(size)

    seen = []
    assert sftp_handler.upload_file_stream(
        'quick', 'a', Watched(b'x' * 300_000), '/a', total_size=300_000)[0] is True
    assert len(seen) > 3 and all(seen)


def test_a_page_whose_socket_came_back_learns_the_outcome(host, page):
    put(host, '/home/u/a.txt')
    token = page.ask('/home/u/a.txt')['token']
    page.fetch(token).data
    page.events.clear()
    page.follow([token, 'made-up', {'not': 'a token'}], 'sock-2')
    assert [(e['token'], e['status']) for e in page.ended()] == [
        (token, 'complete'), ('made-up', 'failed')]
    assert {to for _name, _payload, to in page.events} == {'sock-2'}


# ── a folder ─────────────────────────────────────────────────────────────────

def test_a_folder_arrives_as_a_zip_of_its_tree(host, page):
    put(host, '/home/u/proj/a.txt', b'hello')
    big = put(host, '/home/u/proj/sub/big.bin', os.urandom(300_000))
    os.mkdir(host.real('/home/u/proj/empty'))
    ticket = page.ask('/home/u/proj')
    assert (ticket['filename'], ticket['size']) == ('proj.zip', 300_005)
    response = page.fetch(ticket['token'])
    archive = zipfile.ZipFile(io.BytesIO(response.data))
    assert archive.testzip() is None
    assert sorted(archive.namelist()) == [
        'proj/', 'proj/a.txt', 'proj/empty/', 'proj/sub/', 'proj/sub/big.bin']
    assert archive.read('proj/sub/big.bin') == big
    assert response.headers['Content-Type'] == 'application/zip'
    # CMD-2: the walk is the only path; nothing is run on the host.
    assert host.commands == []


def test_a_large_file_in_the_zip_gives_way_to_other_work(host, page, monkeypatch):
    """files-31: one zlib call per file held the only worker, 22 ms per MB."""
    from app import downloads
    turns = []
    monkeypatch.setattr(downloads.socketio, 'sleep', turns.append)
    put(host, '/home/u/proj/big.bin', os.urandom(3_000_000))
    response = page.fetch(page.ask('/home/u/proj')['token'])
    sizes = [len(piece) for piece in response.response]
    assert len(turns) >= 3_000_000 // 32768
    assert max(sizes) < 200_000 and sum(sizes) >= 3_000_000


def test_what_the_zip_leaves_out_is_named_in_it(host, page):
    """files-11 and files-12: these vanished without a word, and the device was
    read until the server ran out of memory."""
    for name in ('ok.txt', 'secret.txt', 'zero', 'pipe', 'locked/k.txt'):
        put(host, f'/home/u/proj/{name}')
    os.symlink('/etc', host.real('/home/u/proj/link'))
    host.modes['/home/u/proj/zero'] = stat.S_IFCHR | 0o666
    host.sizes['/home/u/proj/zero'] = 0
    host.endless.add('/home/u/proj/zero')
    host.modes['/home/u/proj/pipe'] = stat.S_IFIFO | 0o644
    host.unreadable |= {'/home/u/proj/secret.txt', '/home/u/proj/locked'}

    response = page.fetch(page.ask('/home/u/proj')['token'])
    archive = zipfile.ZipFile(io.BytesIO(response.data))
    assert sorted(archive.namelist()) == [
        'proj/', 'proj/_sshdeck_skipped.txt', 'proj/locked/', 'proj/ok.txt']
    listed = archive.read('proj/_sshdeck_skipped.txt').decode()
    for line in ("'proj/link': symbolic link", "'proj/zero': device, pipe or socket",
                 "'proj/pipe': device, pipe or socket",
                 "'proj/secret.txt': Permission denied",
                 "'proj/locked/': Permission denied"):
        assert line in listed
    assert not {'/home/u/proj/zero', '/home/u/proj/pipe'} & set(host.opened)
    assert (page.ended()[0]['status'], page.ended()[0]['skipped']) == ('complete', 5)


def test_a_name_that_leads_out_of_the_folder_never_enters_the_zip(host, page):
    """ZIP-1: the names come from the server."""
    put(host, '/home/u/proj/ok.txt')
    host.extra_names['/home/u/proj'] = ['../../.bashrc', '..\\evil', '/etc/passwd']
    response = page.fetch(page.ask('/home/u/proj')['token'])
    assert sorted(names(response)) == [
        'proj/', 'proj/_sshdeck_skipped.txt', 'proj/ok.txt']
    assert page.ended()[0]['skipped'] == 3


def test_a_name_that_is_not_utf8_can_still_be_written_down():
    from app import downloads
    assert downloads._as_text('h\udcf6he.txt') == 'h\ufffdhe.txt'
    assert downloads._as_text('Báo cáo.pdf') == 'Báo cáo.pdf'


@pytest.mark.parametrize('setting, value, reason', [
    ('MAX_ZIP_DOWNLOAD_SIZE', 1024 * 1024, 'maximum ZIP download size of 1 MB'),
    ('MAX_TRANSFER_MEMBERS', 3, 'more than 3 items'),
])
def test_a_folder_over_a_limit_is_refused_before_anything_is_read(
        host, page, monkeypatch, setting, value, reason):
    import config
    monkeypatch.setattr(config, setting, value)
    for i in range(4):
        put(host, f'/home/u/proj/{i}', b'x' * 400_000)
    reply = page.ask('/home/u/proj')
    assert reason in reply['error']
    assert host.reads == []


def test_a_lost_connection_ends_the_zip_instead_of_leaving_the_rest_out(host, page):
    """files-11: after the channel closed, every later file was "skipped"."""
    for i in range(3):
        put(host, f'/home/u/proj/{i}', os.urandom(200_000))
    body = page.fetch(page.ask('/home/u/proj')['token']).response
    pieces = iter(body)
    next(pieces)
    host.transport.close()
    with pytest.raises(Exception):
        list(pieces)
    assert page.ended()[0]['status'] == 'failed'


# ── preview and listing (LIM-6, files-38) ────────────────────────────────────

def test_a_preview_never_reads_past_its_cap(host, page):
    from app import sftp_handler
    put(host, '/home/u/log', b'line\n' * 200_000)
    for asked in ({'max_bytes': -1}, {'max_bytes': -1, 'tail_lines': 5},
                  {'offset': -7}, {'tail_lines': -3}, {'max_bytes': 10**9}):
        host.reads.clear()
        content, error = sftp_handler.read_file_preview('s1', '/home/u/log', **asked)
        assert error is None
        assert content['read_size'] <= 512_000
        assert sum(length for _p, _o, length in host.reads) <= 600_000


def test_the_preview_of_a_file_that_reports_no_size_has_its_text(host, page):
    from app import sftp_handler
    put(host, '/proc/uptime', b'123.4 567.8\n')
    host.sizes['/proc/uptime'] = 0
    content, error = sftp_handler.read_file_preview('s1', '/proc/uptime')
    assert (error, content['content'], content['size']) == (None, '123.4 567.8\n', 12)


def test_a_huge_folder_is_listed_up_to_a_limit_and_says_so(app, host, page, monkeypatch):
    import config
    from app import sftp_handler, socket_events
    monkeypatch.setattr(config, 'MAX_LISTING_ENTRIES', 5)
    for i in range(9):
        put(host, f'/home/u/many/{i}')
    sent = []
    monkeypatch.setattr(socket_events, 'emit', lambda name, payload: sent.append((name, payload)))
    with app.test_request_context('/socket.io'):
        request.sid = 'sock-1'
        for path in ('/home/u/many', '/home/u'):
            socket_events.handle_list_directory({'session_id': 's1', 'remote_path': path})
    assert [(name, len(p['files']), p['truncated']) for name, p in sent] == [
        ('directory_listing', 5, True), ('directory_listing', 1, False)]
    # Stopped early, and still a clean channel without an open handle.
    assert sftp_handler.get_home_directory('s1')[1] is None
    assert host.folders_open() == 0


# ── uploads share the fix ────────────────────────────────────────────────────

def test_a_full_disk_is_an_error_though_the_writes_are_pipelined(host, page):
    from app import sftp_handler
    host.full_after = 200_000
    ok, error = sftp_handler.upload_file_stream(
        's1', 'a.bin', io.BytesIO(os.urandom(1_000_000)), '/a.bin')
    assert ok is False and error
    host.full_after = None
    data = os.urandom(1_000_000)
    assert sftp_handler.upload_file_stream(
        's1', 'a.bin', io.BytesIO(data), '/a.bin') == (True, None)
    with open(host.real('/a.bin'), 'rb') as f:
        assert f.read() == data


def test_an_upload_does_not_hold_the_channel_the_listing_uses(host, page):
    from app import sftp_handler
    held = threading.Event()

    class Slow(io.BytesIO):
        def read(self, size=-1):
            held.wait(10)
            return super().read(size)

    upload = threading.Thread(target=sftp_handler.upload_file_stream, daemon=True,
                              args=('s1', 'a.bin', Slow(b'x' * 10), '/a.bin'))
    upload.start()
    box = {}
    lister = threading.Thread(
        target=lambda: box.update(result=sftp_handler.list_directory('s1', '/')),
        daemon=True)
    lister.start()
    lister.join(5)
    held.set()
    upload.join(5)
    assert box.get('result', (None, 'still waiting'))[1] is None
