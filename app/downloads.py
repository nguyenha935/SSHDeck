"""Downloads: one remote file, or a folder as a ZIP, streamed over HTTP.

The page asks over its socket (request_download). prepare() looks at the path,
refuses in words what cannot be sent, and returns a single-use token, bound to
the user and good for TOKEN_TTL_S. GET /api/files/download/<token> then streams
it over an SFTP channel of its own, so neither the socket that carries the
terminals nor the Files listing waits for the transfer. The page is told how it
goes (download_progress) and how it ended (download_ended), by token.
"""
import posixpath
import re
import secrets
import stat
import time
import zipfile
from collections import namedtuple
from urllib.parse import quote

import paramiko
from flask import Response

import config
from . import exec_fs, socketio, sftp_handler
from .audit_logger import log_file_download

TOKEN_TTL_S = 60
# How long an ended download is remembered, for a page whose socket was away.
OUTCOME_KEPT_S = 600
PROGRESS_EVERY_S = 0.5
SKIPPED_LIST = '_sshdeck_skipped.txt'
ENDED = ('complete', 'failed', 'cancelled')

# What an <img> has to be told. Anything else is sent as octet-stream, and
# every response is an attachment: no remote file is ever rendered as a page.
IMAGE_TYPES = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.gif': 'image/gif', '.webp': 'image/webp', '.bmp': 'image/bmp',
    '.ico': 'image/x-icon', '.svg': 'image/svg+xml',
}

# One member of the ZIP; `path` is None for a folder.
Entry = namedtuple('Entry', 'name path size')

_downloads = {}  # token -> Download


class DownloadRefused(Exception):
    """This cannot be downloaded; the text says why."""


class Download:
    def __init__(self, session_id, path, user_id, username, to_sid, ip_address):
        self.token = secrets.token_urlsafe(32)
        self.session_id = session_id
        self.path = path
        self.user_id = user_id
        self.username = username
        self.to_sid = to_sid
        self.ip_address = ip_address
        self.filename = ''
        self.mimetype = 'application/octet-stream'
        self.size = 0        # what the host reports; 0 can also mean "unknown"
        self.entries = None  # what the ZIP will hold; None for a file
        self.skipped = []    # (name, reason) for what it will not
        self.received = 0
        self.error = None
        self.finished = False
        self.reported_at = 0
        self.enter('preparing')

    def enter(self, status):
        """preparing -> ready -> running -> one of ENDED."""
        self.status = status
        self.since = time.monotonic()

    def body(self):
        """The bytes of the response."""
        try:
            self.report()
            with sftp_handler.transfer_session(self.session_id) as sftp:
                pieces = (_file_pieces(self, sftp) if self.entries is None
                          else _zip_pieces(self, sftp))
                yield from _joined(pieces)
            self.enter('complete')
        except Exception as exc:
            self.error = _reason(exc)
            self.enter('failed')
            raise  # cuts the response short, so the browser reports a failure
        finally:
            self.finish()

    def finish(self):
        """Settle it, once. Still running at this point: the browser went away."""
        if self.finished:
            return
        self.finished = True
        self.entries = None
        if self.status not in ENDED:
            self.enter('cancelled')
        log_file_download(self.username, target_host='via-sftp',
                          filename=self.filename, size=self.received,
                          success=self.status == 'complete',
                          ip_address=self.ip_address, error=self.error)
        self.announce()

    def count(self, piece):
        self.received += len(piece)
        if time.monotonic() - self.reported_at >= PROGRESS_EVERY_S:
            self.report()

    def report(self):
        self.reported_at = time.monotonic()
        # A transfer that moves is use of its connection, which is closed when idle.
        exec_fs.get_ssh_client(self.session_id)
        percent = self.received * 100 // self.size if self.size else 0
        socketio.emit('download_progress', {
            'token': self.token, 'percent': min(100, percent)}, to=self.to_sid)

    def announce(self):
        socketio.emit('download_ended', {
            'token': self.token, 'status': self.status, 'error': self.error,
            'filename': self.filename, 'skipped': len(self.skipped),
        }, to=self.to_sid)


def prepare(session_id, remote_path, user_id, username, to_sid, ip_address):
    """Look at the path and return a Download that is ready to be fetched.

    Raises DownloadRefused or SFTPOperationError with the reason otherwise.
    """
    path = sftp_handler.sanitize_path(remote_path)
    if path is None:
        raise DownloadRefused('Invalid remote path')
    _forget_old()
    open_now = sum(1 for d in _downloads.values()
                   if d.user_id == user_id and d.status not in ENDED)
    if open_now >= config.MAX_DOWNLOADS_PER_USER:
        raise DownloadRefused(f'{open_now} downloads are already running. '
                              'Wait for one of them to finish')
    download = Download(session_id, path, user_id, username, to_sid, ip_address)
    _downloads[download.token] = download
    try:
        with sftp_handler.transfer_session(session_id) as sftp:
            _inspect(download, sftp)
        download.enter('ready')
    except (OSError, EOFError, UnicodeDecodeError, paramiko.SSHException) as exc:
        raise DownloadRefused(_reason(exc)) from exc
    finally:
        if download.status != 'ready':
            del _downloads[download.token]
    return download


def respond(token, user_id):
    """The response that streams a prepared download, or None. Uses the token up."""
    _forget_old()
    download = _downloads.get(token)
    if (download is None or download.user_id != user_id
            or download.status != 'ready'):
        return None
    download.enter('running')
    response = Response(download.body(), mimetype=download.mimetype)
    # A body that is never started has no `finally` to run.
    response.call_on_close(download.finish)
    if download.size and download.entries is None:
        response.content_length = download.size
    response.headers['Cache-Control'] = 'no-store'
    response.headers.set(
        'Content-Disposition', 'attachment',
        filename=re.sub(r'[^\x20-\x7e]', '_', download.filename),
        **{'filename*': "UTF-8''" + quote(download.filename, safe='')})
    return response


def fail(token, reason):
    """End a download that was not allowed to start."""
    download = _downloads.get(token)
    if download is not None and download.status == 'ready':
        download.error = reason
        download.enter('failed')
        download.finish()


def follow(tokens, user_id, to_sid):
    """Send the events of these downloads to the page's new socket."""
    for token in (t for t in tokens or () if isinstance(t, str)):
        download = _downloads.get(token)
        if download is None or download.user_id != user_id:
            socketio.emit('download_ended', {
                'token': token, 'status': 'failed',
                'error': 'The server no longer knows this download'}, to=to_sid)
            continue
        download.to_sid = to_sid
        if download.finished:
            download.announce()


def _forget_old():
    now = time.monotonic()
    for token, download in list(_downloads.items()):
        kept = (TOKEN_TTL_S if download.status == 'ready'
                else OUTCOME_KEPT_S if download.finished else float('inf'))
        if now - download.since > kept:
            del _downloads[token]


def _reason(exc):
    if isinstance(exc, UnicodeDecodeError):
        return 'It holds a name that is not valid UTF-8'
    if isinstance(exc, (EOFError, paramiko.SSHException)):
        return 'The SSH connection was closed'
    return getattr(exc, 'strerror', None) or str(exc)


def _as_text(name):
    """A name for the reader. One that is not UTF-8 arrives with its bytes as
    surrogates, which neither a header nor a ZIP can hold."""
    return name.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')


def _megabytes(limit):
    return f'{limit // (1024 * 1024)} MB'


def _inspect(download, sftp):
    info = sftp.stat(download.path)
    name = posixpath.basename(download.path)
    if name in ('', '.'):
        name = posixpath.basename(sftp.normalize(download.path)) or 'root'
    name = _as_text(name)
    if stat.S_ISDIR(info.st_mode):
        download.filename = f'{name}.zip'
        download.mimetype = 'application/zip'
        _plan_zip(download, sftp, name)
        return
    if not stat.S_ISREG(info.st_mode):
        raise DownloadRefused('This is not a file or a folder')
    if info.st_size > config.MAX_DOWNLOAD_SIZE:
        raise DownloadRefused('File too large for download. Maximum: '
                              + _megabytes(config.MAX_DOWNLOAD_SIZE))
    sftp.file(download.path, 'rb').close()  # may it be read? Said now, in words
    download.filename = name
    download.mimetype = IMAGE_TYPES.get(
        posixpath.splitext(name)[1].lower(), download.mimetype)
    download.size = info.st_size


def _plan_zip(download, sftp, top):
    """List the whole tree before the first byte is sent.

    That is what lets a folder over a limit be refused in words, and gives the
    progress a total. Only folders and regular files go in: a device or a pipe
    has no end to read to, and a link can lead out of the folder or in circles.
    """
    download.entries, folders = [], [(top, download.path)]
    while folders:
        prefix, folder = folders.pop()
        download.entries.append(Entry(prefix + '/', None, 0))
        try:
            for item in sftp.entries(folder):
                name = f'{prefix}/{_as_text(item.filename)}'
                path = posixpath.join(folder, item.filename)
                mode, size = item.st_mode or 0, item.st_size or 0
                if not item.filename or set(item.filename) & set('/\\\0'):
                    # The server chose the name; unzipping must not follow it.
                    download.skipped.append((name, 'its name is not safe in a ZIP'))
                elif stat.S_ISDIR(mode):
                    folders.append((name, path))
                elif stat.S_ISREG(mode):
                    download.entries.append(Entry(name, path, size))
                    download.size += size
                else:
                    download.skipped.append((name, 'symbolic link'
                                             if stat.S_ISLNK(mode)
                                             else 'device, pipe or socket'))
                if (len(download.entries) + len(folders) + len(download.skipped)
                        > config.MAX_TRANSFER_MEMBERS):
                    raise DownloadRefused('The folder holds more than '
                                          f'{config.MAX_TRANSFER_MEMBERS} items')
                if download.size > config.MAX_ZIP_DOWNLOAD_SIZE:
                    raise DownloadRefused(
                        'The folder is larger than the maximum ZIP download size of '
                        + _megabytes(config.MAX_ZIP_DOWNLOAD_SIZE))
        except (OSError, UnicodeDecodeError) as exc:
            if folder == download.path or sftp.sock.closed:
                raise
            download.skipped.append((prefix + '/', _reason(exc)))


def _file_pieces(download, sftp):
    with sftp.file(download.path, 'rb') as remote:
        for piece in _read(sftp, remote, download.size, config.MAX_DOWNLOAD_SIZE):
            download.count(piece)
            yield piece
    if download.received < download.size:
        raise DownloadRefused('The file got shorter while it was being sent')


class _Sink:
    """What ZipFile writes to: a file that cannot seek, emptied by take()."""

    def __init__(self):
        self.held = bytearray()

    def write(self, data):
        self.held += data
        return len(data)

    def flush(self):
        pass

    def take(self):
        data = bytes(self.held)
        self.held.clear()
        return data


def _zip_pieces(download, sftp):
    sink = _Sink()
    with zipfile.ZipFile(sink, 'w', zipfile.ZIP_DEFLATED) as archive:
        for entry in download.entries:
            if entry.path is None:
                archive.writestr(entry.name, b'')
                continue
            before = download.received
            member = zipfile.ZipInfo(entry.name, time.localtime()[:6])
            member.compress_type = zipfile.ZIP_DEFLATED
            member.file_size = entry.size
            try:
                with sftp.file(entry.path, 'rb') as remote, \
                        archive.open(member, 'w') as target:
                    for piece in _read(sftp, remote, entry.size,
                                       config.MAX_ZIP_DOWNLOAD_SIZE - before):
                        target.write(piece)
                        download.count(piece)
                        yield sink.take()
            except OSError as exc:
                if sftp.sock.closed:
                    raise
                download.skipped.append((entry.name, _reason(exc)))
                continue
            if download.received - before < entry.size:
                download.skipped.append(
                    (entry.name, 'got shorter while it was being read'))
        if download.skipped:
            archive.writestr(
                download.entries[0].name + SKIPPED_LIST,
                'These items are missing from this ZIP, or incomplete:\n\n'
                + ''.join(f'{name!r}: {reason}\n'
                          for name, reason in download.skipped))
    yield sink.take()


def _read(sftp, remote, size, limit):
    """The bytes of an open remote file.

    A reported size of 0 is an empty file, or one that has no size, as under
    /proc: that one is read to its end, or to `limit`.
    """
    pieces = (sftp.read_ahead(remote, size) if size
              else iter(lambda: remote.read(config.CHUNK_SIZE), b''))
    total = 0
    for piece in pieces:
        total += len(piece)
        if total > limit:
            raise DownloadRefused('Stopped at the maximum download size of '
                                  + _megabytes(limit))
        yield piece
        socketio.sleep(0)  # bytes that are already here do not wait for anything


def _joined(pieces):
    """The same bytes in pieces of at least CHUNK_SIZE, except the last."""
    held = bytearray()
    for piece in pieces:
        held += piece
        if len(held) >= config.CHUNK_SIZE:
            yield bytes(held)
            held.clear()
    if held:
        yield bytes(held)
