"""Shared helpers for per-user JSON storage: atomic writes and per-key locks.

Writes go to a temp file and are swapped in with os.replace, so a crash mid-write
can never leave a truncated (and thus silently emptied) file. A per-key lock
serializes the load-modify-save cycle so two concurrent events for the same user
(e.g. two browser tabs) cannot lose an update. The locks are cooperative greenlet
locks under eventlet's monkey-patched threading.
"""
import json
import os
import threading

_locks = {}
_locks_guard = threading.Lock()


def storage_lock(key):
    """Return a process-wide lock for a logical storage key (e.g. 'profiles:3').

    Use as a context manager around a full load-modify-save cycle:
        with storage_lock(f'profiles:{user_id}'):
            items = load(...); items.append(...); save(...)
    """
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
    return lock


class LimitExceeded(ValueError):
    """An item refused before it is written; the message is for the user.

    Every one of these files is read and rewritten whole, so what one account
    may put in it is bounded. The bounds apply to writes only: an item already
    stored past one still loads and can be deleted.
    """


def check_text(label, value, max_length):
    """Raise LimitExceeded unless value is text of at most max_length characters."""
    if not isinstance(value, str):
        raise LimitExceeded(f'{label} must be text')
    if len(value) > max_length:
        raise LimitExceeded(f'{label} must be {max_length} characters or fewer')


def check_room(items, label, maximum):
    """Raise LimitExceeded when a list of saved items already holds the maximum."""
    if len(items) >= maximum:
        raise LimitExceeded(f'At most {maximum} {label} can be saved')


def atomic_write_json(path, data, indent=2):
    """Atomically write ``data`` as JSON to ``path`` via a temp file + os.replace.

    Callers should hold the relevant storage_lock so the fixed .tmp name cannot
    be contended by a concurrent writer to the same file.
    """
    path = str(path)
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            fd = -1
            json.dump(data, f, indent=indent)
    finally:
        if fd >= 0:
            os.close(fd)
    os.replace(tmp, path)
