import codecs
import hashlib
import shlex
import socket
import stat
import secrets
import time
import posixpath
import uuid
from collections import deque
from itertools import islice
from pathlib import Path
from threading import Lock, Timer
from contextlib import closing, contextmanager
import paramiko
from paramiko.sftp import (CMD_CLOSE, CMD_OPENDIR, CMD_READ, CMD_READDIR,
                           CMD_STATUS, int64)
import config
from . import ssh_manager
from .audit_logger import log_info, log_warning, log_error, log_debug
from .models import release_db_connection

# == W13 SFTP cache ownership and serialization ==============================
#
# A session_id can be reused by a DIFFERENT session object after
# close+reconnect. To prevent a retired session A from closing the
# replacement B handle, every session cache entry carries the owning session
# _sftp_owner_token (a UUID assigned once at SSH session registration).
#
# DATA SHAPES:
#   _sftp_cache[session_id]          = (sftp_client, owner_token)
#   _sftp_pool_cache[connection_id]  = sftp_client        (pool namespace)
#   _sftp_session_locks[session_id] = Lock (STABLE, never removed)
#
# ONE REGISTRY MUTEX: _sftp_cache_lock protects all three dicts. No other
# mutex touches them, so lock lookup/creation is atomic and a second Lock can
# never be minted for an id whose first Lock is still reachable.
#
# STABLE LOCKS: the per-session Lock is created once and NEVER removed or
# replaced, even when its session retires. A reused id gets the same Lock, so
# waiters and new callers always contend on one object.
#
# SERIALIZATION BOUNDARY (one non-reentrant per-session Lock, no bypass):
#   Sftp_session acquires the Lock, calls get_any_sftp_client.
#   Get_sftp_client PUBLIC: acquires the Lock, calls
#                         _resolve_session_sftp_locked.
#   Close_sftp_cache PUBLIC: acquires the Lock, calls
#                         _close_sftp_cache_locked.
#   Get_any_sftp_client LOCKED helper: caller must already hold the Lock
#                         (sftp_session does).
# The locked helpers never reacquire the per-session Lock. Session identity,
# connected state, client and owner token are all resolved INSIDE the locked
# boundary, so a caller that waited while A was replaced by B resolves B.

_sftp_cache = {}
_sftp_cache_lock = Lock()

# STABLE per-session lock registry. A Lock is created once per session_id and
# NEVER removed or replaced, even when the session retires: a reused id gets
# the SAME Lock object, so two Lock objects can never coexist for one id.
# Entries are bounded by the number of distinct session/connection ids seen;
# pruning is deliberately deferred because safe deletion would require proving
# no waiter can still reach the old Lock. _sftp_cache_lock is the ONE registry
# mutex: it protects _sftp_cache, _sftp_pool_cache and _sftp_session_locks.
# No other mutex ever touches these dicts.
_sftp_session_locks = {}

# Pool/legacy handles cached for close-time cleanup, keyed by connection_id.
# Kept SEPARATE from _sftp_cache so close_sftp_cache(expected_owner=None) can
# never detach or close a session-owned entry: pool ids and session ids share
# one namespace at the call sites, so the isolation must be structural.
_sftp_pool_cache = {}


def _get_sftp_lock(session_id):
    """Get or create the STABLE per-session Lock serializing SFTP operations.

    Always returns the same Lock object for a given id, atomically created
    under _sftp_cache_lock (the single registry mutex) and never removed.
    """
    with _sftp_cache_lock:
        lock = _sftp_session_locks.get(session_id)
        if lock is None:
            lock = Lock()
            _sftp_session_locks[session_id] = lock
        return lock


def sftp_in_use(session_id):
    """Is an SFTP operation running on this session right now?"""
    with _sftp_cache_lock:
        lock = _sftp_session_locks.get(session_id)
    return lock is not None and lock.locked()


# == Every SFTP wait ends ====================================================
#
# paramiko waits on the network with no limit: open_sftp() opens the channel
# with no timeout, waits for the subsystem reply on a bare Event, and reads
# every response from a channel whose timeout is None. One server that stops
# answering therefore held its Files request forever -- and the per-session
# Lock, so every later request on that session queued behind it. On
# 2026-10-08 that queue took the database pool with it (see
# models.release_db_connection). The owner set the limit: 20 seconds in which
# nothing at all arrives.
SFTP_IO_TIMEOUT_S = 20
SERVER_SILENT = (f"The server stopped answering (nothing received for "
                 f"{SFTP_IO_TIMEOUT_S} s)")
SESSION_NOT_FOUND = "Session not found"

# What every SFTP server accepts in one read, and how many reads one download
# keeps in flight: 2 MB, all the memory it may hold on this side.
READ_REQUEST_SIZE = 32768
READS_IN_FLIGHT = 64


class _Answers(dict):
    """Replies to asynchronous requests, by request number. The one method is
    what paramiko calls with each."""

    def _async_response(self, kind, message, number):
        self[number] = (kind, message)


class BoundedSFTPClient(paramiko.SFTPClient):
    """An SFTP client whose reads and writes give up after SFTP_IO_TIMEOUT_S.

    The timeout itself is the channel's. What this adds is that the first one
    CLOSES the channel: callers catch OSError freely (_exists, _link_details),
    so a timeout swallowed there would let the next request wait a full period
    again on a link already known dead -- and a read abandoned partway through
    a packet leaves the stream unreadable anyway. `timed_out` lets
    sftp_session say why the operation failed, whoever caught what.
    """

    timed_out = False

    # A file name is bytes. paramiko takes and gives only valid UTF-8, so one
    # old latin-1 name made its whole directory unlistable and could not be
    # renamed or deleted. These two carry such bytes through as surrogates.
    def _adjust_cwd(self, path):
        if isinstance(path, str):
            path = path.encode('utf-8', 'surrogateescape')
        return super()._adjust_cwd(path)

    def _read_response(self, waitfor=None):
        t, msg = super()._read_response(waitfor)
        if msg is not None:
            msg.get_text = lambda: msg.get_string().decode('utf-8', 'surrogateescape')
        return t, msg

    def _read_all(self, n):
        try:
            return super()._read_all(n)
        except socket.timeout:
            self._give_up()
            raise

    def _write_all(self, out):
        try:
            return super()._write_all(out)
        except socket.timeout:
            self._give_up()
            raise

    def _give_up(self):
        self.timed_out = True
        try:
            self.sock.close()
        except Exception:
            pass

    def read_ahead(self, remote_file, size):
        """Yield the first `size` bytes of an open file, or all it has if fewer.

        One read at a time costs a round trip per 32 KB, 1 MB/s at 20 ms, so
        the next pieces are requested before the current one arrives. Not
        paramiko's prefetch(): that requests the whole file at once from a
        second thread, and spins on a lock, which under eventlet never yields,
        when an answer overtakes that thread's bookkeeping.
        """
        answers = _Answers()
        in_flight = deque()
        request_size = READ_REQUEST_SIZE
        asked = received = 0
        while received < size:
            while asked < size and len(in_flight) < READS_IN_FLIGHT:
                length = min(request_size, size - asked)
                in_flight.append((self._async_request(
                    answers, CMD_READ, remote_file.handle, int64(asked), length),
                    length))
                asked += length
            number, length = in_flight.popleft()
            while number not in answers:
                self._read_response()
            kind, message = answers.pop(number)
            if kind == CMD_STATUS:
                try:
                    self._convert_status(message)
                except EOFError:
                    return
            data = message.get_string()
            if not data:
                return
            received += len(data)
            yield data
            if len(data) < length:
                # The server gives less at a time than was asked for. The reads
                # in flight start past the gap: drop them, and ask from where
                # this one stopped, for as much as it gives.
                in_flight.clear()
                answers = _Answers()
                request_size = len(data)
                asked = received

    def entries(self, path):
        """Yield a directory's entries as the server sends them.

        listdir_attr holds the whole directory before it returns, whatever its
        size. (paramiko's listdir_iter does not, but leaves the handle open on
        the server when it is not read to the end.)
        """
        _kind, message = self._request(CMD_OPENDIR, self._adjust_cwd(path))
        handle = message.get_binary()
        try:
            while True:
                try:
                    _kind, message = self._request(CMD_READDIR, handle)
                except EOFError:
                    return
                for _ in range(message.get_int()):
                    name, long_name = message.get_text(), message.get_text()
                    entry = paramiko.SFTPAttributes._from_msg(message, name, long_name)
                    if name not in ('.', '..'):
                        yield entry
        finally:
            if not self.sock.closed:
                self._request(CMD_CLOSE, handle)


@contextmanager
def pipelined(remote_file):
    """Write to an open file without waiting for the reply to each piece.

    The replies are read at the end, and the first refusal is raised: paramiko
    drops them when the file is closed, so 1 MB written to a full disk raised
    nothing at all.
    """
    remote_file.set_pipelined(True)
    yield
    while remote_file._reqs:
        remote_file.sftp._read_response(remote_file._reqs.popleft())


def open_bounded_sftp(client):
    """Open an SFTP channel on `client` without any unbounded wait.

    The same three steps as paramiko's open_sftp, each with an end: the channel
    open has a timeout, the subsystem request -- which paramiko waits for on an
    Event with none -- is cut by closing the channel, and the version handshake
    reads through BoundedSFTPClient under the channel's timeout.
    """
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        raise SFTPOperationError("The SSH connection is closed")
    channel = transport.open_session(timeout=SFTP_IO_TIMEOUT_S)
    channel.settimeout(SFTP_IO_TIMEOUT_S)
    stalled = []

    def give_up():
        stalled.append(True)
        channel.close()

    guard = Timer(SFTP_IO_TIMEOUT_S, give_up)
    guard.daemon = True
    guard.start()
    try:
        channel.invoke_subsystem('sftp')
    except Exception as exc:
        channel.close()
        if stalled:
            raise SFTPOperationError(SERVER_SILENT) from exc
        raise
    finally:
        guard.cancel()
    try:
        return BoundedSFTPClient(channel)
    except Exception as exc:
        channel.close()
        if isinstance(exc, socket.timeout):
            raise SFTPOperationError(SERVER_SILENT) from exc
        raise


# ── Internal helpers: caller MUST hold the per-session Lock ──────────────────

def _resolve_session_sftp_locked(session_id):
    """Owner-aware cache get/create. CALLER HOLDS the per-session Lock.

    Resolves the CURRENT ssh_manager session INSIDE the locked boundary: the
    registered session, its connected state, its client and its owner token
    are all read here, after the per-session Lock was acquired. A caller that
    waited on the Lock while session A was replaced by B therefore resolves B,
    never a stale pre-lock snapshot of A.

    Returns (sftp_client, error). A cache hit is valid only when the cached
    entry owner equals the current session owner. On mismatch (A->B), A stale
    handle is detached under _sftp_cache_lock and closed exactly once OUTSIDE
    it, then B fresh handle is opened and published. The per-session Lock the
    caller holds serializes concurrent calls, so exactly one caller opens the
    fresh handle and exactly one displaced handle is closed.
    """
    try:
        with ssh_manager.sessions_lock:
            session = ssh_manager.sessions.get(session_id)
            if session is None:
                return None, SESSION_NOT_FOUND
            if not session['connected']:
                return None, "Session not connected"
            # Files requests are the user's clicks: the idle sweep counts them.
            session['last_interaction'] = time.time()
            client = session['client']
            current_owner = session.get('_sftp_owner_token')

        cached_sftp = None
        stale_handle_to_close = None
        with _sftp_cache_lock:
            entry = _sftp_cache.get(session_id)
            if entry is not None:
                cached_sftp, cached_owner = entry
                if cached_owner != current_owner:
                    # OWNER MISMATCH (A -> B): detach A entry under the cache
                    # lock; close A handle outside it.
                    del _sftp_cache[session_id]
                    stale_handle_to_close = cached_sftp
                    cached_sftp = None

        if stale_handle_to_close is not None:
            try:
                stale_handle_to_close.close()
            except Exception:
                pass

        if cached_sftp is not None:
            was_silent = getattr(cached_sftp, 'timed_out', False)
            try:
                cached_sftp.stat('.')
                return cached_sftp, None
            except Exception:
                # Handle is stale/broken: detach atomically, close outside.
                with _sftp_cache_lock:
                    current = _sftp_cache.get(session_id)
                    if current is not None and current[0] is cached_sftp:
                        del _sftp_cache[session_id]
                try:
                    cached_sftp.close()
                except Exception:
                    pass
                if not was_silent and getattr(cached_sftp, 'timed_out', False):
                    # This check itself waited the full period: the server is
                    # silent now, and a fresh channel would wait it again.
                    return None, SERVER_SILENT

        # Open a fresh SFTP channel for the current session and publish it.
        sftp = open_bounded_sftp(client)
        with _sftp_cache_lock:
            _sftp_cache[session_id] = (sftp, current_owner)

        return sftp, None
    except Exception as e:
        return None, str(e)


def _close_sftp_cache_locked(session_id, expected_owner):
    """Owner-aware cache close. CALLER HOLDS the per-session Lock.

    Detaches entries atomically under _sftp_cache_lock, then closes the
    detached handles only AFTER releasing it (Paramiko close can block on
    network I/O and must never run under the registry mutex).

    expected_owner semantics:
      * a session owner token  -- detach+close the session cache entry only
        when its cached owner EQUALS the token, so a retired session can never
        close a reused-id replacement handle;
      * None (pool/legacy)     -- detach+close the pool cache entry for this
        id, and a session cache entry only when that entry itself has owner
        None. Session-owned entries are never affected by a None caller.

    The STABLE per-session Lock is never removed here (or anywhere): removing
    it while a waiter still holds or awaits it would let a new caller mint a
    second Lock for the same id. Returns True when a handle was closed.
    """
    to_close = []
    with _sftp_cache_lock:
        entry = _sftp_cache.get(session_id)
        if entry is not None:
            sftp, cached_owner = entry
            if cached_owner == expected_owner:
                del _sftp_cache[session_id]
                to_close.append(sftp)
        if expected_owner is None:
            pool_sftp = _sftp_pool_cache.pop(session_id, None)
            if pool_sftp is not None:
                to_close.append(pool_sftp)

    for handle in to_close:
        try:
            handle.close()
        except Exception:
            pass
    return bool(to_close)


# ── Public API ───────────────────────────────────────────────────────────────

@contextmanager
def sftp_session(identifier):
    """Context manager: acquire per-session lock and provide SFTP client.

    Ensures only one greenthread uses the cached SFTPClient at a time,
    preventing Paramiko internal request/response queue corruption.

    Acquires the exact stable per-session Lock, then calls get_any_sftp_client
    -- a LOCKED helper that never reacquires. There is no thread-local or
    greenlet-local bypass anywhere: the lock discipline is explicit.

    Usage:
        with sftp_session(session_id) as (sftp, source_type):
            files = sftp.listdir_attr(path)

    Raises SFTPOperationError if no connection is available, and with
    SERVER_SILENT when the server stopped answering during the operation --
    whatever the body caught along the way.

    The database connection goes back to the pool BEFORE the Lock is waited
    for: both the wait and the operation can last as long as the server
    takes.
    """
    release_db_connection()
    lock = _get_sftp_lock(identifier)
    with lock:
        sftp, error, source_type = get_any_sftp_client(identifier)
        if error:
            raise SFTPOperationError(error)
        with _silence_named(sftp):
            yield sftp, source_type


@contextmanager
def _silence_named(sftp):
    """Raise SERVER_SILENT if the server stopped answering during the block."""
    try:
        yield
    except Exception as exc:
        if getattr(sftp, 'timed_out', False):
            raise SFTPOperationError(SERVER_SILENT) from exc
        raise
    if getattr(sftp, 'timed_out', False):
        raise SFTPOperationError(SERVER_SILENT)


@contextmanager
def transfer_session(identifier):
    """An SFTP channel of its own for one upload or download.

    The channel sftp_session hands out carries one operation at a time, so a
    transfer on it made every listing of that session wait until the page gave
    up. Nothing is cached or locked here: closing the SSH session closes the
    channel under the transfer, which ends it.
    """
    from . import exec_fs
    release_db_connection()
    client, error = exec_fs.get_ssh_client(identifier)
    if error:
        raise SFTPOperationError(error)
    sftp = open_bounded_sftp(client)
    try:
        with _silence_named(sftp):
            yield sftp
    finally:
        sftp.close()


class SFTPOperationError(Exception):
    """Raised when an SFTP operation cannot be performed (no connection, etc.)."""
    pass


def get_sftp_client(session_id):
    """Get cached or create new SFTP client from existing SSH session.

    PUBLIC entry: acquires the stable per-session Lock, then resolves the
    CURRENT session entirely inside the locked boundary (see
    _resolve_session_sftp_locked). A caller that waited here while session A
    was replaced by B resolves and publishes B, never a stale A snapshot.

    Owner-aware cache: a hit is valid only when the cached entry owner equals
    the current session owner token. On mismatch the stale handle is detached
    and closed exactly once, then the fresh handle is opened and cached.
    """
    lock = _get_sftp_lock(session_id)
    with lock:
        return _resolve_session_sftp_locked(session_id)


def close_sftp_cache(session_id, expected_owner=None):
    """Close and remove the cached SFTP client for a session/connection.

    PUBLIC entry: acquires the stable per-session Lock so an in-flight
    sftp_session operation completes before the cache is touched, then calls
    the locked close helper.

    `expected_owner` is the retiring session owner token: the handle is closed
    only when the cached entry owner matches, so a reused-id replacement is
    never closed by the retired session cleanup. None (pool/legacy callers)
    affects only the isolated pool cache and ownerless entries. The stable
    per-session Lock itself is never removed.
    """
    lock = _get_sftp_lock(session_id)
    with lock:
        return _close_sftp_cache_locked(session_id, expected_owner)


def sftp_operation_running(identifier):
    """Whether an SFTP operation holds this connection's Lock right now."""
    return _get_sftp_lock(identifier).locked()


def cached_pool_sftp(connection_id):
    """The SFTP handle a quick connection keeps open between operations."""
    with _sftp_cache_lock:
        return _sftp_pool_cache.get(connection_id)


# PATH_MAX on Linux: no host accepts a longer one.
MAX_PATH_LENGTH = 4096


def sanitize_path(remote_path):
    """Sanitize and validate remote path to prevent path traversal attacks.

    SECURITY: Blocks path traversal attempts (../) and null bytes.
    Absolute paths are ALLOWED for SFTP operations on remote servers.
    Returns None if path is invalid/malicious.
    """
    if not remote_path or remote_path.strip() == '':
        return '.'

    if len(remote_path) > MAX_PATH_LENGTH:
        log_warning("Path longer than any host accepts refused", length=len(remote_path))
        return None

    if '\x00' in remote_path:
        log_warning(f"SECURITY: Null byte in path BLOCKED", path=repr(remote_path))
        return None

    # SFTP/remote paths are always POSIX-style, regardless of the OS this
    # process runs on. Use posixpath so normalization stays correct even when
    # the server itself is hosted on Windows (os.path would emit backslashes).
    normalized = posixpath.normpath(remote_path)

    # Traversal is '..' as a path COMPONENT. Inside a name it is just part of
    # the name: the substring test this replaced refused file..txt and v1..2,
    # so such a file could not be listed into, renamed, deleted or downloaded.
    if '..' in normalized.split('/'):
        log_warning(f"SECURITY: Path traversal attempt blocked", path=remote_path)
        return None

    return normalized


# Symlinks whose target is resolved in one listing. Each costs two round trips
# (readlink + stat), paid by every listing, the Files panel's too. Measured
# 2026-10-02 from tiny-server to goclaw (4 ms ping): 64 links took 274-297 ms,
# which made /etc/alternatives 18 times slower to list than without them. So
# the work stops at a count AND at a time budget; a link past either is listed
# without its target and treated as a file, as it was before.
LINK_DETAIL_LIMIT = 64
LINK_DETAIL_BUDGET_S = 0.15


def _owner_group(entry):
    """Owner and group names from the server's ls-style long name.

    OpenSSH writes `-rw-r--r--  1 root  root  18 Oct  2 14:05 app.py`, with
    the name columns as wide as the names. Any other shape, or no long name at
    all, falls back to the numeric ids the attributes carry.
    """
    parts = (getattr(entry, 'longname', None) or '').split(None, 4)
    if len(parts) >= 4 and parts[0][:1] in '-dlcbps':
        return parts[2], parts[3]
    uid = getattr(entry, 'st_uid', None)
    gid = getattr(entry, 'st_gid', None)
    return (None if uid is None else str(uid), None if gid is None else str(gid))


def _link_details(sftp, path):
    """Where a symlink points and whether that is a directory.

    The listing's attributes are lstat-shaped, so a link to a directory was
    listed as a file and could not be opened as one.
    """
    details = {'link_target': None, 'target_is_dir': False, 'broken': False}
    try:
        details['link_target'] = sftp.readlink(path)
    except (IOError, OSError):
        pass
    try:
        details['target_is_dir'] = stat.S_ISDIR(sftp.stat(path).st_mode)
    except (IOError, OSError):
        details['broken'] = True
    return details


def list_directory(session_id, remote_path='.'):
    """List files via SFTP for the single-session Files feature.

    This is intentionally separate from the dual-pane S2S route. Files keeps
    its existing SFTP behavior unchanged; File Transfer calls
    ``list_directory_exec`` instead and never requests the subsystem.
    """
    try:
        safe_path = sanitize_path(remote_path)
        if safe_path is None:
            return None, "Invalid path: path traversal detected"

        with sftp_session(session_id) as (sftp, source_type):
            files = []
            resolved = 0
            with closing(sftp.entries(safe_path)) as listing:
                entries = list(islice(listing, config.MAX_LISTING_ENTRIES))
            deadline = time.monotonic() + LINK_DETAIL_BUDGET_S
            for entry in entries:
                is_symlink = stat.S_ISLNK(entry.st_mode)
                owner, group = _owner_group(entry)
                row = {
                    'name': entry.filename,
                    'size': entry.st_size,
                    'mode': entry.st_mode,
                    'is_dir': stat.S_ISDIR(entry.st_mode),
                    'is_symlink': is_symlink,
                    'modified': entry.st_mtime,
                    'owner': owner,
                    'group': group,
                }
                if (is_symlink and resolved < LINK_DETAIL_LIMIT
                        and time.monotonic() < deadline):
                    resolved += 1
                    row.update(_link_details(
                        sftp, posixpath.join(safe_path, entry.filename)))
                files.append(row)
        return files, None
    except SFTPOperationError as e:
        return None, str(e)
    except Exception as e:
        return None, str(e)


def list_directory_exec(session_id, remote_path='.'):
    """List for dual-pane File Transfer via SSH exec (never SFTP)."""
    from . import exec_fs
    return exec_fs.list_directory(session_id, remote_path)

def _exists(sftp, path):
    try:
        sftp.lstat(path)
        return True
    except (IOError, OSError):
        return False


# An SFTP v3 server answers "exists" with the generic SSH_FX_FAILURE, which
# paramiko raises as "Failure"; asking first is what lets the reply say why.
def _already_exists(path):
    return f"{posixpath.basename(path) or path} already exists"


def create_directory(session_id, remote_path):
    """Create a directory on remote server."""
    try:
        safe_path = sanitize_path(remote_path)
        if safe_path is None:
            return False, "Invalid path: path traversal detected"

        with sftp_session(session_id) as (sftp, source_type):
            if _exists(sftp, safe_path):
                return False, _already_exists(safe_path)
            sftp.mkdir(safe_path)
        return True, None
    except SFTPOperationError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)


def create_file(session_id, remote_path):
    """Create an EMPTY file, and never touch one that is already there.

    Mode 'x' is O_EXCL: if the name appears between the check and the open,
    the open fails instead of truncating it.
    """
    try:
        safe_path = sanitize_path(remote_path)
        if safe_path is None:
            return False, "Invalid path: path traversal detected"

        with sftp_session(session_id) as (sftp, source_type):
            if _exists(sftp, safe_path):
                return False, _already_exists(safe_path)
            sftp.open(safe_path, 'x').close()
        return True, None
    except SFTPOperationError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)

def emit_transfer_event(socketio_instance, to_sid, event, payload):
    """Send a transfer's progress or completion to the ONE socket that asked.

    These events used to be emitted with no recipient, which Flask-SocketIO
    broadcasts to every connected client: each signed-in user received every
    transfer's file name, remote path and session id, and the file manager
    counted another user's uploads against its own batch. No socket, no event.
    """
    if socketio_instance is not None and to_sid:
        socketio_instance.emit(event, payload, to=to_sid)


def _rename_loses_links_or_acl(session_id, path):
    """True when `path` has a second hard link or an ACL: a file renamed over
    it would have neither.

    SFTP v3 reports neither, and `ls -ld` prints both in its first two fields.
    A host that will not run it is taken to have none.
    """
    from . import exec_fs
    try:
        client, error = exec_fs.get_ssh_client(session_id)
        if error:
            return False
        _status, out, _err = exec_fs._run_exec(client, 'ls -ldn -- ' + shlex.quote(path))
        mode, links = out.split(None, 2)[:2]
        return mode.endswith(b'+') or int(links) > 1
    except Exception as e:
        log_debug("Link count not read", path=path, error=str(e))
        return False


def _write_beside_and_rename(sftp, path, old, write):
    """Write a temp file beside `path` and rename it over it.

    False, with nothing changed, where that cannot give the file back as it
    was: a folder this account may not write to, or an owner it may not set.
    """
    # The name is the token alone: with the original in it, a long one passed
    # the 255 bytes a filesystem allows.
    tmp_path = posixpath.join(posixpath.dirname(path),
                              '.sshdeck-tmp-' + secrets.token_hex(8))
    try:
        tmp = sftp.file(tmp_path, 'wx')
    except PermissionError:
        if old is None:
            raise
        return False
    renamed = False
    try:
        with tmp:
            if old is not None:
                new = sftp.stat(tmp_path)
                try:
                    if (new.st_uid, new.st_gid) != (old.st_uid, old.st_gid):
                        sftp.chown(tmp_path, old.st_uid, old.st_gid)
                    # Before the first byte: the content may be a secret.
                    sftp.chmod(tmp_path, stat.S_IMODE(old.st_mode))
                except (IOError, OSError):
                    return False
            write(tmp)
        if old is None:
            sftp.rename(tmp_path, path)     # SFTP's own rename never replaces
        else:
            try:
                sftp.posix_rename(tmp_path, path)
            except (IOError, OSError):      # an extension the server may lack
                return False
        renamed = True
        return True
    finally:
        if not renamed:
            try:
                sftp.remove(tmp_path)
            except Exception:
                pass


def _replace_file(sftp, session_id, path, write, overwrite=True):
    """Give `path` the content that `write(remote_file)` produces, whole or not
    at all, and leave everything else about the file as it was: its mode, its
    owner and group, the link that points to it.

    Where a rename would lose one of those the file is written in place, so
    `write` can be called a second time and must start from the beginning.
    """
    target = sftp.normalize(path)
    try:
        old = sftp.stat(target)
    except FileNotFoundError:
        old = None
    if old is not None:
        if stat.S_ISDIR(old.st_mode):
            raise SFTPOperationError(f"{posixpath.basename(path)} is a folder")
        if not overwrite:
            raise SFTPOperationError(_already_exists(path))
    replaceable = old is None or (stat.S_ISREG(old.st_mode)
                                  and not _rename_loses_links_or_acl(session_id, target))
    if replaceable and _write_beside_and_rename(sftp, target, old, write):
        return
    with sftp.file(target, 'wb') as remote_file:
        write(remote_file)


def upload_file_stream(session_id, filename, stream, remote_path, total_size=0,
                       max_bytes=None, socketio_instance=None, to_sid=None,
                       overwrite=False):
    """Stream an uploaded file directly to SFTP in CHUNK_SIZE increments.

    Never buffers the whole file in memory, handles 0-byte files cleanly
    without division by zero, and enforces ``max_bytes`` while reading. A name
    that is already there is refused unless ``overwrite`` is set.
    """
    from . import exec_fs
    try:
        safe_path = sanitize_path(remote_path)
        if safe_path is None:
            return False, "Invalid remote path"

        chunk_size = getattr(config, 'CHUNK_SIZE', 65536)
        declared_total = max(0, int(total_size or 0))

        def write(remote_file):
            stream.seek(0)
            transferred = 0
            reported = None
            with pipelined(remote_file):
                while True:
                    chunk = stream.read(chunk_size)
                    if not chunk:
                        break
                    transferred += len(chunk)
                    if max_bytes is not None and transferred > max_bytes:
                        max_mb = max_bytes // (1024 * 1024)
                        raise SFTPOperationError(f"File too large. Maximum: {max_mb}MB")
                    remote_file.write(chunk)

                    denom = max(declared_total, transferred)
                    percent = min(100, int((transferred * 100) // denom))
                    # Pipelined writes only wait when the link is full.
                    time.sleep(0)
                    if percent == reported:
                        continue
                    reported = percent
                    # A transfer that moves is use of its connection, which is
                    # closed when idle.
                    exec_fs.get_ssh_client(session_id)
                    emit_transfer_event(socketio_instance, to_sid, 'file_progress', {
                        'session_id': session_id,
                        'type': 'upload',
                        'filename': filename,
                        'transferred': transferred,
                        'total': denom,
                        'percent': percent,
                    })

            if transferred == 0:
                emit_transfer_event(socketio_instance, to_sid, 'file_progress', {
                    'session_id': session_id,
                    'type': 'upload',
                    'filename': filename,
                    'transferred': 0,
                    'total': 0,
                    'percent': 100,
                })

        with transfer_session(session_id) as sftp:
            _replace_file(sftp, session_id, safe_path, write, overwrite)

        emit_transfer_event(socketio_instance, to_sid, 'file_complete', {
            'session_id': session_id,
            'type': 'upload',
            'filename': filename,
            'remote_path': safe_path,
        })

        return True, None
    except SFTPOperationError as e:
        return False, str(e)
    except PermissionError:
        return False, "Permission denied: Cannot write to remote path"
    except FileNotFoundError:
        return False, "Remote directory not found"
    except Exception as e:
        return False, str(e)

def rename_item(session_id, old_path, new_path):
    """Rename a file or directory on remote server."""
    try:
        safe_old = sanitize_path(old_path)
        safe_new = sanitize_path(new_path)
        if safe_old is None or safe_new is None:
            return False, "Invalid path"

        with sftp_session(session_id) as (sftp, source_type):
            if _exists(sftp, safe_new):
                return False, _already_exists(safe_new)
            sftp.rename(safe_old, safe_new)
        return True, None
    except SFTPOperationError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)

def _protected_directory(sftp, path):
    """Refuse to delete the home directory, the root, or any directory
    that contains home.

    A path of " " sanitised to "." -- the SFTP working directory, which is
    home -- so one malformed payload recursively deleted the user's home, and
    "/" was accepted as it stands. Resolved by the server (normalize), so
    "sub/.." and "/home/u/." are caught as well. A symlink never reaches here:
    removing a link does not touch its target.
    """
    real = sftp.normalize(path)
    home = sftp.normalize('.')
    if real == home or home.startswith(real.rstrip('/') + '/'):
        return f"Refusing to delete {real}: it is the home directory or contains it"
    return None


def delete_directory_recursive(session_id, path):
    """Recursively delete a directory and all its contents."""
    import stat as stat_module

    try:
        safe_path = sanitize_path(path)
        if safe_path is None:
            return False, "Invalid path"

        def _delete_recursive(sftp_client, dir_path, base_path, depth=0):
            """
            Internal recursive delete function with security checks.

            SECURITY: Validates each path to prevent symlink attacks and
            limits recursion depth to prevent stack overflow.
            """
            if depth > 50:
                raise ValueError("Maximum recursion depth exceeded")

            for entry in sftp_client.listdir_attr(dir_path):
                full_path = f"{dir_path}/{entry.filename}"

                if stat_module.S_ISLNK(entry.st_mode):
                    sftp_client.remove(full_path)
                    continue

                if stat_module.S_ISDIR(entry.st_mode):
                    _delete_recursive(sftp_client, full_path, base_path, depth + 1)
                    sftp_client.rmdir(full_path)
                else:
                    sftp_client.remove(full_path)

        with sftp_session(session_id) as (sftp, source_type):
            stat_result = sftp.lstat(safe_path)
            if stat_module.S_ISDIR(stat_result.st_mode):
                refusal = _protected_directory(sftp, safe_path)
                if refusal:
                    return False, refusal
                _delete_recursive(sftp, safe_path, safe_path)
                sftp.rmdir(safe_path)
            elif stat_module.S_ISLNK(stat_result.st_mode):
                sftp.remove(safe_path)
            else:
                sftp.remove(safe_path)

        return True, None
    except SFTPOperationError as e:
        return False, str(e)
    except FileNotFoundError:
        return False, "File or directory not found"
    except Exception as e:
        return False, str(e)

def get_home_directory(session_id):
    """Get home directory via SFTP for the single-session Files feature."""
    try:
        with sftp_session(session_id) as (sftp, source_type):
            home_path = sftp.normalize('.')
        return home_path, None
    except SFTPOperationError as e:
        return None, str(e)
    except Exception as e:
        return None, str(e)


def get_home_directory_exec(session_id):
    """Get home directory for dual-pane File Transfer via exec (never SFTP)."""
    from . import exec_fs
    return exec_fs.get_home_directory(session_id)


def _decode_piece(data, cut_start, cut_end):
    """UTF-8 text of one piece of a file. A character the piece's own edge cut
    in half is left out; anything else that is not UTF-8 still raises."""
    start = 0
    if cut_start:
        while start < min(3, len(data)) and data[start] & 0xC0 == 0x80:
            start += 1
    return codecs.getincrementaldecoder('utf-8')().decode(data[start:], final=not cut_end)


def read_file_preview(session_id, path, max_bytes=512000, offset=0, tail_lines=None):
    """
    Read file content for preview purposes.

    Args:
        session_id: Session ID or connection ID
        path: File path on remote server
        max_bytes: Maximum bytes to read (default 500KB)
        offset: Byte offset to start reading from
        tail_lines: If set, read last N lines instead of from beginning

    Returns:
        tuple: (content_dict, error)
               content_dict contains: content, size, truncated, is_binary,
               tail (the content is the end of the file, not its start)
    """
    try:
        safe_path = sanitize_path(path)
        if safe_path is None:
            return None, "Invalid path"

        with sftp_session(session_id) as (sftp, source_type):
            file_stat = sftp.stat(safe_path)
            file_size = file_stat.st_size

            # These three come from the page. A negative count reaches read()
            # as "to the end of the file", past every limit here.
            max_preview_size = getattr(config, 'MAX_PREVIEW_SIZE', 512000)
            max_bytes = min(max(int(max_bytes), 1), max_preview_size)
            offset = max(int(offset), 0)
            tail_lines = max(int(tail_lines or 0), 0)

            max_supported_file = getattr(config, 'MAX_SUPPORTED_FILE_SIZE', 1024 * 1024 * 1024)
            if file_size > max_supported_file:
                return None, f"File too large ({file_size} bytes). Maximum supported size is {max_supported_file} bytes."

            truncated = file_size > max_bytes

            content = b''
            start = max(0, offset)

            with sftp.file(safe_path, 'rb') as remote_file:
                if tail_lines:
                    start = max(0, file_size - max_bytes)
                    remote_file.seek(start)
                    content = remote_file.read(max_bytes)

                    lines = content.split(b'\n')
                    if len(lines) > tail_lines:
                        content = b'\n'.join(lines[-tail_lines:])
                        truncated = True
                        start = file_size - len(content)
                else:
                    if start > 0:
                        remote_file.seek(start)
                    # Not the reported size: files under /proc report 0.
                    content = remote_file.read(max_bytes)

        cut_start = start > 0
        # A log can be growing, so its end is wherever the read happened to stop.
        cut_end = bool(tail_lines) or start + len(content) < file_size

        is_binary = False
        try:
            sample = content[:1024]
            if b'\x00' in sample:
                is_binary = True
            else:
                _decode_piece(sample, cut_start, cut_end or len(content) > len(sample))
        except UnicodeDecodeError:
            is_binary = True

        if is_binary:
            content_str = None
        else:
            try:
                content_str = _decode_piece(content, cut_start, cut_end)
            except UnicodeDecodeError:
                try:
                    content_str = content.decode('latin-1')
                except Exception:
                    is_binary = True
                    content_str = None

        return {
            'content': content_str,
            'size': max(file_size, len(content)),
            'read_size': len(content),
            'truncated': truncated,
            'is_binary': is_binary,
            'tail': bool(tail_lines) and truncated,
            'offset': offset
        }, None

    except SFTPOperationError as e:
        return None, str(e)
    except FileNotFoundError:
        return None, "File not found"
    except PermissionError:
        return None, "Permission denied"
    except Exception as e:
        return None, str(e)

CHANGED_ON_SERVER = "This file was changed on the server after it was opened here"


def _content_version(raw):
    return hashlib.sha256(raw).hexdigest()


def read_file_for_edit(session_id, path, max_bytes=None):
    """
    Read a full text file for editing.

    Unlike read_file_preview, this never truncates: files larger than the
    editor limit or detected as binary are rejected, so that a later save
    cannot silently shorten or corrupt the original file.

    Returns:
        tuple: (content_dict, error)
               content_dict contains: content, size, encoding, newline,
               version (write_file_text uses it to see a change made meanwhile)
    """
    try:
        safe_path = sanitize_path(path)
        if safe_path is None:
            return None, "Invalid path"

        if max_bytes is None:
            max_bytes = getattr(config, 'MAX_EDITOR_FILE_SIZE', 5 * 1024 * 1024)

        with sftp_session(session_id) as (sftp, source_type):
            file_stat = sftp.stat(safe_path)
            file_size = file_stat.st_size

            if file_size > max_bytes:
                max_mb = max_bytes // (1024 * 1024)
                return None, (f"File too large to edit ({file_size // (1024 * 1024)}MB). "
                              f"Maximum: {max_mb}MB")

            with sftp.file(safe_path, 'rb') as remote_file:
                raw = remote_file.read(file_size)

        # Binary detection mirrors read_file_preview.
        is_binary = b'\x00' in raw[:1024]

        encoding = 'utf-8'
        content_str = None
        if not is_binary:
            try:
                content_str = raw.decode('utf-8')
            except UnicodeDecodeError:
                try:
                    content_str = raw.decode('latin-1')
                    encoding = 'latin-1'
                except Exception:
                    is_binary = True

        if is_binary or content_str is None:
            return None, "Binary file cannot be edited"

        # The browser textarea knows LF alone. A file that is all CRLF gets it
        # back on save; one that mixes endings could not be put back as it was.
        crlf = raw.count(b'\r\n')
        if raw.count(b'\r') != crlf or (crlf and raw.count(b'\n') != crlf):
            return None, ("This file mixes line endings (LF with CRLF or CR), "
                          "and saving it here would change them")
        newline = 'crlf' if crlf else 'lf'
        content_str = content_str.replace('\r\n', '\n')

        return {
            'content': content_str,
            'size': file_size,
            'encoding': encoding,
            'newline': newline,
            'version': _content_version(raw)
        }, None

    except SFTPOperationError as e:
        return None, str(e)
    except FileNotFoundError:
        return None, "File not found"
    except PermissionError:
        return None, "Permission denied"
    except Exception as e:
        return None, str(e)

def write_file_text(session_id, path, content_str, encoding='utf-8', newline='lf',
                    version=None):
    """
    Write edited text content back to a remote file (see _replace_file).

    With the `version` that read_file_for_edit gave, a file that has changed
    since is left alone and the error is CHANGED_ON_SERVER.

    Returns:
        tuple: (version of what is now in the file, error)
    """
    try:
        safe_path = sanitize_path(path)
        if safe_path is None:
            return None, "Invalid path"

        # The browser textarea always uses LF; restore the original style.
        text = content_str.replace('\r\n', '\n')
        if newline == 'crlf':
            text = text.replace('\n', '\r\n')

        if encoding not in ('utf-8', 'latin-1'):
            encoding = 'utf-8'
        try:
            data = text.encode(encoding)
        except UnicodeEncodeError as e:
            # The file was read as latin-1 because it is not valid UTF-8.
            # Writing it as UTF-8 now would garble every accent it already has.
            return None, (f"This file is not UTF-8 and cannot hold "
                          f"“{text[e.start]}”; nothing was saved")

        saved = _content_version(data)
        with sftp_session(session_id) as (sftp, source_type):
            if version:
                try:
                    with sftp.file(safe_path, 'rb') as remote_file:
                        current = _content_version(remote_file.read())
                except FileNotFoundError:
                    current = None
                # Equal to what is being saved: an earlier answer was lost.
                if current not in (version, saved):
                    return None, CHANGED_ON_SERVER
            _replace_file(sftp, session_id, safe_path,
                          lambda remote_file: remote_file.write(data))

        return saved, None
    except SFTPOperationError as e:
        return None, str(e)
    except PermissionError:
        return None, "Permission denied"
    except Exception as e:
        return None, str(e)

def get_sftp_client_from_pool(connection_id):
    """Get SFTP client from temporary connection pool."""
    from . import connection_pool
    return connection_pool.temp_connection_pool.get_sftp_client(connection_id)

def get_any_sftp_client(identifier):
    """
    Get SFTP client from either an SSH session or temporary connection pool.

    LOCKED HELPER: the caller MUST already hold the per-session Lock obtained
    via _get_sftp_lock(identifier), as sftp_session does in its with-block.
    This function never acquires the per-session Lock, so there is no reacquire
    and no deadlock.

    Pool clients are recorded in the ISOLATED _sftp_pool_cache (never the
    session cache) so close_sftp_cache(expected_owner=None) can clean them up
    without ever touching a session-owned entry.

    Args:
        identifier (str): Session ID or connection ID

    Returns:
        tuple: (sftp_client, error, source_type)
               source_type is 'session' or 'pool'
    """
    sftp, error = _resolve_session_sftp_locked(identifier)
    if sftp:
        return sftp, None, 'session'
    if error != SESSION_NOT_FOUND:
        # One of our sessions, whose SFTP could not be had: its own reason is
        # the answer, as exec_fs.get_ssh_client gives it. The pool cannot hold
        # this id, and "no active connection" would hide a server that stopped
        # answering.
        return None, error, None

    sftp, error = get_sftp_client_from_pool(identifier)
    if sftp:
        with _sftp_cache_lock:
            _sftp_pool_cache[identifier] = sftp
        return sftp, None, 'pool'

    return None, f"No active connection found for: {identifier}", None

def transfer_server_to_server(source_session_id, source_path, dest_session_id,
                              dest_path, transfer_id, socketio_instance=None,
                              is_dir=False, user_room=None, cancel_event=None,
                              max_bytes=None, max_members=None,
                              chunk_size=None, overwrite=True):
    """
    Direct server-to-server transfer over SSH EXEC channels (never SFTP).

    This is the production S2S File Transfer transport. It streams data from
    the source SSH host to the destination SSH host over two already-
    authenticated sessions' exec channels without buffering the whole file
    locally, and without requesting the SFTP subsystem at any point. Hosts
    without ``Subsystem sftp`` (e.g. the host) work unchanged.

    The implementation lives in ``app.exec_fs`` (cat relay with sha256 + size
    verification into ``.sshdeck-transfer-<token>.tmp`` and atomic rename for
    files; capability-checked tar streaming for directories). This wrapper
    keeps the historical signature and event contract so the socket layer,
    transfer registry and tests that drive this entry point are unchanged:

      * emits ``s2s_transfer_started`` and ``s2s_transfer_progress`` only;
      * emits NEITHER s2s_transfer_complete NOR s2s_transfer_error — the
        socket layer owns terminal emission because only it can consult the
        transfer registry to decide whether this outcome actually won the
        cancel/complete race;
      * returns ``(success: bool, error: str or None)``.
    """
    from . import exec_fs
    return exec_fs.transfer_server_to_server(
        source_session_id, source_path, dest_session_id, dest_path,
        transfer_id, socketio_instance=socketio_instance,
        is_dir=is_dir, user_room=user_room, cancel_event=cancel_event,
        max_bytes=max_bytes, max_members=max_members, chunk_size=chunk_size,
        overwrite=overwrite)
