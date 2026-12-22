"""Reading and writing remote files, against OpenSSH's own sftp-server.

The server runs as a subprocess on a temporary directory, so modes, links and
renames are the real ones. As root it runs as `nobody`: root may write
anywhere, and an ordinary account is what half of these cases are about.
"""
import io
import os
import shutil
import socket
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from app import exec_fs, sftp_handler, socket_events
from tests.test_s2s_exec_transport import _NoSFTPClient

SFTP_SERVER = next((path for path in (
    '/usr/lib/openssh/sftp-server', '/usr/libexec/openssh/sftp-server',
    '/usr/libexec/sftp-server') if os.path.exists(path)), None)
NOBODY = 65534


class Channel(socket.socket):
    """A local socket where paramiko expects an SSH channel."""

    def get_name(self):
        return 'local'


@pytest.fixture
def home(monkeypatch):
    assert SFTP_SERVER, 'OpenSSH sftp-server is needed (package openssh-sftp-server)'
    folder = Path(tempfile.mkdtemp(prefix='sshdeck-writes-', dir='/tmp'))
    folder.chmod(0o755)
    account = {}
    if os.getuid() == 0:
        os.chown(folder, NOBODY, NOBODY)
        account = {'user': NOBODY, 'group': NOBODY, 'extra_groups': []}
    ours, theirs = socket.socketpair()
    server = subprocess.Popen([SFTP_SERVER], stdin=theirs, stdout=theirs,
                              cwd=folder, **account)
    theirs.close()
    channel = Channel(fileno=ours.detach())
    client = sftp_handler.BoundedSFTPClient(channel)

    @contextmanager
    def session(_identifier):
        yield client, 'session'

    @contextmanager
    def transfer(_identifier):
        yield client

    monkeypatch.setattr(sftp_handler, 'sftp_session', session)
    monkeypatch.setattr(sftp_handler, 'transfer_session', transfer)
    monkeypatch.setattr(exec_fs, 'get_ssh_client', lambda _id: (_NoSFTPClient(), None))
    yield SimpleNamespace(path=folder, sftp=client)
    channel.close()
    server.wait(timeout=5)
    shutil.rmtree(folder)


def put(home, name, content, mode=0o644):
    path = home.path / name
    path.write_bytes(content)
    path.chmod(mode)
    if os.getuid() == 0:
        os.chown(path, NOBODY, NOBODY)
    return path


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def temp_files(home):
    return [name for name in os.listdir(home.path) if name.startswith('.sshdeck-tmp-')]


def save(path, text, **kwargs):
    _done, error = sftp_handler.write_file_text('s', str(path), text, **kwargs)
    return error


def upload(path, content, **kwargs):
    stream = content if hasattr(content, 'read') else io.BytesIO(content)
    return sftp_handler.upload_file_stream('s', path.name, stream, str(path), **kwargs)


# ── what a save or an overwriting upload must not change ─────────────────────

def overwrite_by_upload(path, text):
    return upload(path, text.encode(), overwrite=True)[1]


WRITERS = {'editor': save, 'upload': overwrite_by_upload}


@pytest.fixture(params=sorted(WRITERS))
def write(request):
    return WRITERS[request.param]


@pytest.mark.parametrize('mode', [0o755, 0o600, 0o664])
def test_the_mode_is_kept(home, write, mode):
    path = put(home, 'run.sh', b'old\n', mode)
    assert write(path, 'new\n') is None
    assert (path.read_bytes(), oct(mode_of(path))) == (b'new\n', oct(mode))
    assert temp_files(home) == []


def test_a_link_still_leads_to_its_file(home, write):
    (home.path / 'real').mkdir()
    if os.getuid() == 0:
        os.chown(home.path / 'real', NOBODY, NOBODY)
    target = put(home, 'real/target.conf', b'old\n')
    link = home.path / 'link.conf'
    link.symlink_to('real/target.conf')
    assert write(link, 'new\n') is None
    assert link.is_symlink()
    assert target.read_bytes() == b'new\n'


def test_a_hard_link_stays_one_file(home, write):
    first = put(home, 'first.txt', b'old\n')
    second = home.path / 'second.txt'
    os.link(first, second)
    assert write(first, 'new\n') is None
    assert second.read_bytes() == b'new\n'
    assert first.stat().st_ino == second.stat().st_ino


def test_an_owner_this_account_cannot_give_back_is_kept(home, write, monkeypatch):
    path = put(home, 'shared.conf', b'old\n')
    inode = path.stat().st_ino
    real_stat = home.sftp.stat

    def owned_by_root(name):
        info = real_stat(name)
        if os.path.basename(name) == 'shared.conf':
            info.st_uid = info.st_gid = 0
        return info

    monkeypatch.setattr(home.sftp, 'stat', owned_by_root)
    assert write(path, 'new\n') is None
    # Written in place: the same file, so the same owner.
    assert (path.read_bytes(), path.stat().st_ino) == (b'new\n', inode)
    assert temp_files(home) == []


def test_a_writable_file_in_a_folder_that_is_not(home, write):
    path = put(home, 'index.php', b'old\n')
    home.path.chmod(0o555)
    try:
        assert write(path, 'new\n') is None
        assert path.read_bytes() == b'new\n'
    finally:
        home.path.chmod(0o755)


def test_a_name_as_long_as_a_name_can_be(home, write):
    path = put(home, 'n' * 251 + '.txt', b'old\n')
    assert write(path, 'new\n') is None
    assert path.read_bytes() == b'new\n'


# ── uploads ──────────────────────────────────────────────────────────────────

def test_an_upload_does_not_replace_a_file_unasked(home):
    path = put(home, 'report.txt', b'the only copy')
    assert upload(path, b'new local') == (False, 'report.txt already exists')
    assert path.read_bytes() == b'the only copy'
    assert upload(path, b'new local', overwrite=True) == (True, None)
    assert path.read_bytes() == b'new local'


def test_an_upload_onto_a_folder_says_so(home):
    (home.path / 'site').mkdir()
    for overwrite in (False, True):
        assert upload(home.path / 'site', b'x', overwrite=overwrite) == (
            False, 'site is a folder')


def test_a_broken_upload_leaves_the_old_file_whole(home):
    path = put(home, 'doc.bin', b'the only copy')

    class Broken(io.BytesIO):
        def read(self, size=-1):
            chunk = super().read(size)
            if not chunk:
                raise OSError('connection lost')
            return chunk

    ok, _error = upload(path, Broken(b'n' * 200_000), overwrite=True)
    assert ok is False
    assert path.read_bytes() == b'the only copy'
    assert temp_files(home) == []


def test_a_secret_is_never_readable_by_others_while_it_is_written(home):
    path = put(home, '.env', b'KEY=old', 0o600)
    seen = []

    class Watched(io.BytesIO):
        def read(self, size=-1):
            seen.extend(oct(mode_of(home.path / name)) for name in temp_files(home))
            return super().read(size)

    assert upload(path, Watched(b'KEY=new'), overwrite=True) == (True, None)
    assert set(seen) == {'0o600'}


def test_the_upload_route_asks_before_replacing(app, client, monkeypatch):
    from app.auth import register_user
    from app.models import SSHSession, User, db
    with app.app_context():
        register_user('writer', 'writer-password-1')
        user = User.query.filter_by(username='writer').first()
        db.session.add(SSHSession(session_id='s1', user_id=user.id, host='h', port=22,
                                  username='root', connected=True))
        db.session.commit()
    client.post('/login', data={'username': 'writer', 'password': 'writer-password-1'})

    asked = []

    def stream(overwrite=False, **_kwargs):
        asked.append(overwrite)
        return (True, None) if overwrite else (False, 'a.txt already exists')

    monkeypatch.setattr(sftp_handler, 'upload_file_stream', stream)

    def post(**extra):
        return client.post('/api/upload', data={
            'file': (io.BytesIO(b'x'), 'a.txt'), 'session_id': 's1',
            'remote_path': '/srv/private/a.txt', **extra})

    first = post()
    assert (first.status_code, first.get_json()) == (409, {'error': 'a.txt already exists'})
    assert post(overwrite='1').status_code == 200
    assert asked == [False, True]


def test_an_upload_works_when_the_page_outlives_its_session_cookie(app, client, monkeypatch):
    """The cookie lives 30 minutes from when it was written. The page asks for
    a token before an upload, and that answer has to renew the cookie too."""
    from itsdangerous import TimestampSigner
    from app.auth import register_user
    with app.app_context():
        register_user('longpage', 'longpage-password-1')
    client.post('/login', data={'username': 'longpage', 'password': 'longpage-password-1'})
    app.config['WTF_CSRF_ENABLED'] = True
    minutes = 28
    real = TimestampSigner.get_timestamp
    monkeypatch.setattr(TimestampSigner, 'get_timestamp', lambda self: real(self) + minutes * 60)
    token = client.get('/api/auth/csrf').get_json()['csrf_token']
    minutes = 32
    response = client.post('/api/upload', headers={'X-CSRFToken': token}, data={
        'file': (io.BytesIO(b'x'), 'f.bin'),
        'session_id': 'no-such-session', 'remote_path': '/tmp/f.bin'})
    assert (response.status_code, response.get_json()) == (403, {'error': 'Unauthorized'})


def test_a_file_of_exactly_the_limit_is_taken(app, client, monkeypatch):
    from app.auth import register_user
    with app.app_context():
        register_user('limituser', 'limit-password-1')
    client.post('/login', data={'username': 'limituser', 'password': 'limit-password-1'})
    monkeypatch.setattr(config, 'MAX_UPLOAD_SIZE', 200_000)
    statuses = [client.post('/api/upload', data={
        'file': (io.BytesIO(b'x' * size), 'f.bin'),
        'session_id': 'no-such-session', 'remote_path': '/tmp/f.bin'}).status_code
        for size in (200_000, 200_001)]
    # 403: past the size check, refused for the session this test has not got.
    assert statuses == [403, 413]


# ── the editor ───────────────────────────────────────────────────────────────

def edit(path):
    return sftp_handler.read_file_for_edit('s', str(path))


@pytest.mark.parametrize('content, newline', [
    (b'one\ntwo\n', 'lf'), (b'one\r\ntwo\r\n', 'crlf'), (b'no line end', 'lf'), (b'', 'lf')])
def test_line_endings_come_back_as_they_were(home, content, newline):
    path = put(home, 'a.txt', content)
    data, error = edit(path)
    assert (error, data['newline']) == (None, newline)
    assert save(path, data['content'], newline=data['newline']) is None
    assert path.read_bytes() == content


@pytest.mark.parametrize('content', [
    b'#!/bin/sh\necho a\r\necho b\n', b'p1\rp2\rp3\n', b'a\r\nb\r\r\n'])
def test_mixed_line_endings_are_not_opened_for_editing(home, content):
    data, error = edit(put(home, 'mixed.sh', content))
    assert data is None and 'mixes line endings' in error


def test_a_change_made_meanwhile_is_not_overwritten(home):
    path = put(home, 'race.txt', b'base\n')
    version = edit(path)[0]['version']
    path.write_bytes(b'base\nwritten by a program\n')
    assert save(path, 'base\nmine\n', version=version) == sftp_handler.CHANGED_ON_SERVER
    assert path.read_bytes() == b'base\nwritten by a program\n'
    # Told about it, the user may still choose to.
    assert save(path, 'base\nmine\n') is None
    assert path.read_bytes() == b'base\nmine\n'


def test_the_version_follows_each_save(home):
    path = put(home, 'a.txt', b'one\n')
    first = edit(path)[0]['version']
    second, error = sftp_handler.write_file_text('s', str(path), 'two\n', version=first)
    assert error is None and second != first
    assert save(path, 'three\n', version=second) is None
    # A save whose answer was lost with the connection, sent again.
    assert save(path, 'three\n', version=second) is None
    assert path.read_bytes() == b'three\n'


def test_text_the_encoding_cannot_hold_is_not_saved(home):
    # Valid UTF-8 but for one byte: opened as latin-1, one character per byte.
    content = 'Cấu hình\n'.encode() * 200 + b'\xff\n'
    path = put(home, 'cau-hinh.txt', content)
    data, error = edit(path)
    assert (error, data['encoding']) == (None, 'latin-1')
    refused = save(path, data['content'] + 'ạ', encoding='latin-1')
    assert 'not UTF-8' in refused and 'ạ' in refused
    assert path.read_bytes() == content


# ── every answer names the file and the session it is about ─────────────────

@pytest.fixture
def ask(home, monkeypatch):
    """Run a socket handler and return what it emitted."""
    emitted = []
    monkeypatch.setattr(socket_events, 'verify_session_ownership', lambda *_a: True)
    monkeypatch.setattr(socket_events, 'request',
                        SimpleNamespace(sid='sock', remote_addr='127.0.0.1'))
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, payload: emitted.append((event, payload)))

    def run(handler, **data):
        emitted.clear()
        getattr(socket_events, handler).__wrapped__(
            {'session_id': 's', **data}, current_user=SimpleNamespace(id=1, username='u'))
        (event, payload), = emitted
        return event, payload

    return run


def test_editor_and_preview_answers_name_their_file_and_session(home, ask):
    path = str(put(home, 'a.txt', b'one\n'))
    gone = str(home.path / 'gone.txt')
    opened = ask('handle_open_file_for_edit', path=path)
    answers = [
        ask('handle_preview_file', path=path), ask('handle_preview_file', path=gone),
        opened, ask('handle_open_file_for_edit', path=gone),
        ask('handle_save_file', path=path, content='two\n', version=opened[1]['version']),
        ask('handle_save_file', path=path, content='three\n', version=opened[1]['version']),
        ask('handle_save_file', path=gone + '/x', content='x'),
    ]
    assert [event for event, _payload in answers] == [
        'preview_data', 'preview_error', 'edit_data', 'edit_error',
        'file_saved', 'save_error', 'save_error']
    assert [(p['path'], p['session_id']) for _event, p in answers] == [
        (path, 's'), (gone, 's'), (path, 's'), (gone, 's'),
        (path, 's'), (path, 's'), (gone + '/x', 's')]
    assert [answers[k][1].get('changed') for k in (5, 6)] == [True, False]


def test_an_image_that_cannot_be_read_answers_its_preview(home, ask):
    path = str(home.path / 'gone.png')
    event, payload = ask('handle_download_file_binary', remote_path=path, for_preview=True)
    assert (event, payload['path'], payload['session_id']) == ('preview_error', path, 's')
    assert ask('handle_download_file_binary', remote_path=path)[0] == 'error'
    put(home, 'pic.png', b'png')
    shown = str(home.path / 'pic.png')
    event, payload = ask('handle_download_file_binary', remote_path=shown, for_preview=True)
    assert (event, payload['path']) == ('file_download_ready_binary', shown)


def test_closing_a_quick_connection_that_timed_out_is_not_an_error(ask):
    assert ask('handle_quick_disconnect', connection_id='expired') == (
        'quick_disconnect_success', {'connection_id': 'expired'})


# ── the preview ──────────────────────────────────────────────────────────────

def preview(path, **kwargs):
    data, error = sftp_handler.read_file_preview('s', str(path), **kwargs)
    assert error is None
    return data


@pytest.mark.parametrize('pad', range(4))
def test_vietnamese_text_is_text_wherever_a_piece_ends(home, pad):
    text = 'x' * pad + 'Dòng nhật ký ấề ' * 2000
    data = preview(put(home, 'ghichu.md', text.encode()), max_bytes=20_000 + pad)
    assert (data['is_binary'], data['truncated'], data['tail']) == (False, True, False)
    assert len(data['content']) > 10_000 and text.startswith(data['content'])


@pytest.mark.parametrize('pad', range(4))
def test_the_end_of_a_vietnamese_log_is_text(home, pad):
    text = 'nhật ký ấề ' * 3000 + 'x' * pad
    data = preview(put(home, 'app.log', text.encode()), max_bytes=20_000, tail_lines=1000)
    assert (data['is_binary'], data['tail']) == (False, True)
    assert len(data['content']) > 10_000 and text.endswith(data['content'])


def test_a_whole_log_is_not_a_tail(home):
    data = preview(put(home, 'app.log', b'one\ntwo\n'), tail_lines=1000)
    assert (data['content'], data['truncated'], data['tail']) == ('one\ntwo\n', False, False)


@pytest.mark.parametrize('content', [b'\x7fELF\x00\x01', b'\xff\xfe' + b'z' * 2000])
def test_binary_is_still_binary(home, content):
    assert preview(put(home, 'a.bin', content))['is_binary'] is True


# ── names that are not UTF-8 ─────────────────────────────────────────────────

def test_names_that_are_not_utf8_are_listed_renamed_and_deleted(home):
    root = os.fsencode(home.path)
    folder = root + b'/old'
    os.mkdir(folder)
    os.mkdir(folder + b'/inn\xe9')
    for name in (b'/caf\xe9.txt', b'/inn\xe9/\xf6l.txt'):
        with open(folder + name, 'wb') as handle:
            handle.write(b'x')
    os.symlink('/etc', folder + b'/etclink')
    if os.getuid() == 0:
        for path in (b'', b'/inn\xe9', b'/caf\xe9.txt', b'/inn\xe9/\xf6l.txt'):
            os.chown(folder + path, NOBODY, NOBODY)
    old = str(home.path / 'old')

    files, error = sftp_handler.list_directory('s', old)
    rows = {row['name']: row for row in files}
    assert (error, sorted(rows)) == (None, ['caf\udce9.txt', 'etclink', 'inn\udce9'])
    assert (rows['etclink']['target_is_dir'], rows['etclink']['link_target']) == (True, '/etc')

    assert sftp_handler.rename_item('s', old + '/caf\udce9.txt', old + '/café.txt') == (True, None)
    assert os.path.exists(folder + '/café.txt'.encode())
    assert sftp_handler.delete_directory_recursive('s', old) == (True, None)
    assert not os.path.exists(folder)
