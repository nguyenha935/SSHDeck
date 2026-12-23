"""Central cleanup helpers for revoking a user's live access."""

import json
import os
import shutil
from uuid import uuid4

import config

from .audit_logger import log_error, log_info, log_warning
from .models import db, SocketSession, SSHSession, User, WorkerClaim
from .profile_manager import SECRET_FIELDS
from .ssh_target import Account, note_revocation
from .storage_utils import atomic_write_json
from .tailscale_ssh import user_can_use_tailscale_ssh
from . import (connection_pool, jump_host_manager, profile_manager, ssh_manager,
               user_tailscale)


def disconnect_sockets(socket_sids, socketio_instance=None):
    """Close browser sockets by sid. Returns one error text per failure."""
    if socketio_instance is None:
        from . import socketio as socketio_instance
    from . import socket_events

    server = getattr(socketio_instance, 'server', None)
    errors = []
    for sid in socket_sids:
        socket_events.unmark_authenticated_socket(sid)
        if server is None:
            continue
        try:
            server.disconnect(sid, namespace='/')
        except Exception as exc:
            errors.append(f'socket:{sid}:{exc}')
            log_warning("Failed to disconnect a Socket.IO session",
                        sid=sid, error=str(exc))
    return errors


def _sockets_without_row(user_id, rows):
    """Sockets in the account's room that are not in its SocketSession `rows`.
    The room is what delivers events, so a socket is not gone because its row is."""
    from .socket_events import _other_live_sids_for_user

    return sorted(_other_live_sids_for_user(user_id) - {row.socket_sid for row in rows})


def revoke_user_access(user_id, socketio_instance=None):
    """Disconnect and remove all live resources owned by ``user_id``.

    Cleanup is deliberately best-effort across resource types: one broken SSH
    connection must not prevent the user's sockets, pooled connections, or
    database session metadata from being revoked.

    LOCALITY GATE (S2 step 4). The SSH registry is process-local, so only the
    worker holding the single-worker guard can revoke live transports. Revoking
    from any other process used to report ``ssh_sessions=0, errors=[]`` --
    indistinguishable from success -- which is exactly how the capacity incident
    silently leaked. Now: if a claim exists, its holder is alive, and THIS
    process is not the holder, revoke refuses loudly and touches nothing.
    (If the holder is DEAD -- proved via R2's pid/starttime evidence -- the call
    proceeds: the registry is genuinely empty because transports died with the
    worker, and the divergence report below says so honestly.)
    """
    user_id = int(user_id)
    result = {
        'sockets': 0,
        'ssh_sessions': 0,
        'pool_connections': 0,
        'divergent_session_ids': [],
        'errors': [],
    }

    from . import worker_guard

    claim = db.session.get(WorkerClaim, worker_guard.CLAIM_ROW_ID)
    if (claim is not None
            and not worker_guard.guard_is_held()
            and not worker_guard._claim_is_dead(claim)):
        result['errors'].append(f"locality:{claim.pid}:{claim.boot_id}")
        log_error(
            "Refusing revoke from a non-serving process: another live worker "
            "holds the single-worker guard",
            user_id=user_id, holder_pid=claim.pid,
            holder_boot_id=claim.boot_id, pid=os.getpid())
        return result

    rows = SocketSession.query.filter_by(user_id=user_id).all()
    socket_sids = [row.socket_sid for row in rows] + _sockets_without_row(user_id, rows)
    result['sockets'] = len(socket_sids)
    result['errors'] += disconnect_sockets(socket_sids, socketio_instance)

    with ssh_manager.sessions_lock:
        note_revocation(user_id)
        # S2 step 4 (expected_session forwarding): capture the session OBJECT
        # inside the same lock as the id, so a concurrent re-registration under
        # a reused id cannot be closed by this revoke (R3-A window).
        ssh_entries = [
            (session_id, session)
            for session_id, session in ssh_manager.sessions.items()
            if str(session.get('user_id')) == str(user_id)
        ]

    # S2 step 4: DB-vs-registry divergence report. A row claiming connected
    # with no registry entry means either a restart race or a stale registry;
    # report it honestly instead of silently closing nothing. Runs on ALL
    # paths, in-process included. Disconnected rows are expected to lack
    # registry entries (reconnect candidates), so they are not divergence.
    registry_ids = {session_id for session_id, _ in ssh_entries}
    for row in SSHSession.query.filter_by(user_id=user_id, connected=True).all():
        if row.session_id not in registry_ids:
            result['divergent_session_ids'].append(row.session_id)
            result['errors'].append(
                f"divergence:{row.session_id}:row-without-registry")

    for session_id, session_obj in ssh_entries:
        try:
            if ssh_manager.close_session(
                    session_id, kill_tmux=True, expected_session=session_obj):
                result['ssh_sessions'] += 1
            else:
                result['errors'].append(f'ssh:{session_id}:close failed')
        except Exception as exc:
            result['errors'].append(f'ssh:{session_id}:{exc}')
            log_warning(
                "Failed to close revoked SSH session",
                user_id=user_id,
                session_id=session_id,
                error=str(exc),
            )

    try:
        result['pool_connections'] = (
            connection_pool.temp_connection_pool.close_all_user_connections(str(user_id))
        )
    except Exception as exc:
        result['errors'].append(f'pool:{exc}')
        log_warning(
            "Failed to close revoked temporary connections",
            user_id=user_id,
            error=str(exc),
        )

    user_tailscale.stop(user_id)

    try:
        SocketSession.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        SSHSession.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        result['errors'].append(f'database:{exc}')
        log_warning(
            "Failed to remove revoked session metadata",
            user_id=user_id,
            error=str(exc),
        )

    log_info(
        "User access revoked",
        user_id=user_id,
        sockets=result['sockets'],
        ssh_sessions=result['ssh_sessions'],
        pool_connections=result['pool_connections'],
        cleanup_errors=len(result['errors']),
        divergent_session_ids=result['divergent_session_ids'],
    )
    return result


def logout_browser_session(user_id, browser_id=None, socket_sid=None,
                           socketio_instance=None):
    """Sign out ONE browser cleanly while preserving remote tmux sessions (Q1-A).

    OWNER RULING 2026-09-19 (docs/DECISIONS.md): logging out only ends
    connections that have no tmux session; persistent tmux sessions survive
    logout and are offered back on the next login.

    Socket selection uses the dual key ``sshdeck_browser_id`` (HttpOnly, 1 year
    so it outlives remember_token self-heal after the 30 min Flask session
    expires) UNION ``form.socket_sid`` (for tabs open before the cookie existed).
    When no browser_id is present and socket_sid is missing or unmatched,
    revocation fails CLOSED and disconnects every SocketSession of the user
    (still with ``kill_tmux=False`` and keeping persistent SSHSession rows).
    If other devices of the same user remain connected, their SSH transports
    are left untouched.
    """
    from .auth import is_valid_browser_id
    from . import worker_guard

    user_id = int(user_id)
    result = {
        'sockets': 0,
        'remaining_sockets': 0,
        'ssh_sessions': 0,
        'pool_connections': 0,
        'fail_closed': False,
        'errors': [],
    }

    claim = db.session.get(WorkerClaim, worker_guard.CLAIM_ROW_ID)
    if (claim is not None
            and not worker_guard.guard_is_held()
            and not worker_guard._claim_is_dead(claim)):
        result['errors'].append(f"locality:{claim.pid}:{claim.boot_id}")
        log_error(
            "Refusing logout cleanup from a non-serving process: another live "
            "worker holds the single-worker guard",
            user_id=user_id, holder_pid=claim.pid,
            holder_boot_id=claim.boot_id, pid=os.getpid())
        return result

    valid_bid = browser_id if is_valid_browser_id(browser_id) else None
    valid_sid = (socket_sid.strip()[:128]
                 if isinstance(socket_sid, str) and socket_sid.strip() else None)

    all_rows = SocketSession.query.filter_by(user_id=user_id).all()
    if not valid_bid and not valid_sid:
        target_rows = list(all_rows)
        result['fail_closed'] = True
    elif valid_bid:
        target_rows = [
            row for row in all_rows
            if row.browser_id == valid_bid
            or (valid_sid and row.socket_sid == valid_sid)
        ]
    else:
        target_rows = [row for row in all_rows if row.socket_sid == valid_sid]
        if not target_rows and all_rows:
            # No browser_id cookie and socket_sid did not match any live socket:
            # fail closed so an unlabelled/stale logout cannot leave a socket open.
            target_rows = list(all_rows)
            result['fail_closed'] = True

    # A socket without a row cannot be tied to another browser: it goes too.
    target_sids = ([row.socket_sid for row in target_rows]
                   + _sockets_without_row(user_id, all_rows))
    result['sockets'] = len(target_sids)

    if socketio_instance is None:
        from . import socketio as socketio_instance

    for sid in target_sids:
        try:
            ssh_manager.close_views_for_socket(sid, socketio_instance=socketio_instance)
            ssh_manager.forget_input_turns(sid)
        except Exception as exc:
            result['errors'].append(f'view:{sid}:{exc}')
    result['errors'] += disconnect_sockets(target_sids, socketio_instance)

    if target_sids:
        try:
            SocketSession.query.filter(
                SocketSession.user_id == user_id,
                SocketSession.socket_sid.in_(target_sids),
            ).delete(synchronize_session=False)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            result['errors'].append(f'database:sockets:{exc}')

    remaining = SocketSession.query.filter_by(user_id=user_id).count()
    result['remaining_sockets'] = remaining

    if remaining == 0:
        with ssh_manager.sessions_lock:
            ssh_entries = [
                (session_id, session_obj)
                for session_id, session_obj in ssh_manager.sessions.items()
                if str(session_obj.get('user_id')) == str(user_id)
            ]

        for session_id, session_obj in ssh_entries:
            try:
                if ssh_manager.close_session(
                        session_id, kill_tmux=False, expected_session=session_obj):
                    result['ssh_sessions'] += 1
                else:
                    result['errors'].append(f'ssh:{session_id}:close failed')
            except Exception as exc:
                result['errors'].append(f'ssh:{session_id}:{exc}')
                log_warning(
                    "Failed to detach SSH session on logout",
                    user_id=user_id, session_id=session_id, error=str(exc),
                )

        try:
            result['pool_connections'] = (
                connection_pool.temp_connection_pool.close_all_user_connections(str(user_id))
            )
        except Exception as exc:
            result['errors'].append(f'pool:{exc}')

        try:
            SSHSession.query.filter_by(
                user_id=user_id, is_persistent=False
            ).delete(synchronize_session=False)
            SSHSession.query.filter_by(
                user_id=user_id, is_persistent=True
            ).update({'connected': False}, synchronize_session=False)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            result['errors'].append(f'database:ssh:{exc}')

    log_info(
        "Browser session logged out",
        user_id=user_id,
        sockets=result['sockets'],
        remaining_sockets=result['remaining_sockets'],
        ssh_sessions=result['ssh_sessions'],
        fail_closed=result['fail_closed'],
    )
    return result


def disconnect_other_browsers(user_id, browser_id, socketio_instance=None):
    """Close every socket of the account outside ONE browser. Returns how many.

    For "Sign out other devices": their SSH sessions belong to the account and
    stay, their logins were ended by the caller.
    """
    rows = SocketSession.query.filter_by(user_id=int(user_id)).all()
    socket_sids = ([row.socket_sid for row in rows if row.browser_id != browser_id]
                   + _sockets_without_row(user_id, rows))
    disconnect_sockets(socket_sids, socketio_instance)
    SocketSession.query.filter(
        SocketSession.socket_sid.in_(socket_sids)).delete(synchronize_session=False)
    db.session.commit()
    return len(socket_sids)


def close_unreachable_connections(user, socketio_instance):
    """Close the account's connections that its rights no longer allow, after a
    right was taken away: those into the server's private networks and those on
    its shared Tailscale identity. The tmux work on the hosts stays."""
    account = Account.of(user)

    def unreachable(connection):
        return bool(
            connection.get('private_network') and account.public_only
            or connection.get('shared_identity') and not user_can_use_tailscale_ssh(account))

    _close_connections(account.id, unreachable, socketio_instance,
                       reason='Closed by an administrator', code='admin')


def leave_own_tailnet(user_id, socketio_instance):
    """Close what the account has open through its own Tailscale and sign SSHDeck
    out of it. False when Tailscale still lists this machine. The tmux work on
    the hosts stays."""
    _close_connections(user_id, lambda connection: connection.get('own_tailnet'),
                       socketio_instance,
                       reason='Your Tailscale was disconnected', code='tailscale')
    return user_tailscale.sign_out(user_id)


def _close_connections(user_id, which, socketio_instance, reason, code):
    """Close the account's sessions and file connections that `which` says True
    for, and drop the ones still being opened."""
    with ssh_manager.sessions_lock:
        note_revocation(user_id)
        entries = [
            (session_id, session)
            for session_id, session in ssh_manager.sessions.items()
            if str(session.get('user_id')) == str(user_id) and which(session)
        ]
    for session_id, session in entries:
        ssh_manager.retire_session(session_id, session, socketio_instance,
                                   reason=reason, code=code, delete_row=False)
    connection_pool.temp_connection_pool.close_all_user_connections(
        str(user_id), which=which)


def quarantine_user_data(user_id):
    """Atomically move a user's files outside the active user namespace."""
    user_id = int(user_id)
    original = config.DATA_DIR / 'users' / f'user_{user_id}'
    if not original.exists():
        return None, None

    quarantine_root = config.DATA_DIR / 'deleted_users'
    quarantine_root.mkdir(parents=True, exist_ok=True)
    quarantined = quarantine_root / f'user_{user_id}_{uuid4().hex}'
    original.replace(quarantined)
    return original, quarantined


def restore_quarantined_user_data(original, quarantined):
    """Restore a quarantined directory after a failed database deletion."""
    if original is None or quarantined is None or not quarantined.exists():
        return
    original.parent.mkdir(parents=True, exist_ok=True)
    quarantined.replace(original)


def erase_quarantined_secrets(quarantined):
    """Remove a deleted account's SSH keys, saved passwords and Tailscale login.
    The rest of its files stays for the operator; these would open the account's
    machines."""
    if quarantined is None:
        return
    try:
        for folder in ('keys', 'tailscale'):
            if (quarantined / folder).exists():
                shutil.rmtree(quarantined / folder)
        profiles_file = quarantined / 'profiles.json'
        if profiles_file.exists():
            data = json.loads(profiles_file.read_text(encoding='utf-8'))
            for profile in data['profiles']:
                for stored in SECRET_FIELDS.values():
                    profile.pop(stored, None)
            atomic_write_json(profiles_file, data)
    except Exception as exc:
        log_error("Could not erase a deleted account's keys and passwords",
                  path=str(quarantined), error=str(exc))


def delete_user_account(user, socketio_instance=None):
    """Revoke a user and delete their row without exposing retained files."""
    user_id = int(user.id)
    # S2 step 4: inspect the revoke result. `or {}` normalizes once for any
    # caller/test stub that returns None; everything below reads the
    # Normalized dict with.get only -- no second guard needed.
    revoke_result = revoke_user_access(user_id, socketio_instance) or {}
    # A locality failure means the live resources were NOT revoked.
    # Abort BEFORE quarantine/delete so the operator sees why and can retry
    # from the serving process. Divergence alone does NOT abort: a dead worker
    # genuinely has nothing to close, and the admin's delete intent stands --
    # the orphan tmux is recorded in the result for manual follow-up.
    locality_errors = [
        e for e in revoke_result.get('errors', [])
        if e.startswith('locality:')
    ]
    if locality_errors:
        raise RuntimeError(
            f"Refusing to delete user {user_id}: revocation ran outside the "
            f"serving worker ({'; '.join(locality_errors)}). Live resources "
            "were not revoked.")
    user_tailscale.sign_out(user_id)
    original = quarantined = None

    try:
        original, quarantined = quarantine_user_data(user_id)
        # Once more, now that its folder is gone and it cannot start again: the
        # next account gets the same id.
        user_tailscale.stop(user_id)
        db.session.delete(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        try:
            restore_quarantined_user_data(original, quarantined)
        except Exception as restore_error:
            log_error(
                "Failed to restore quarantined user data",
                user_id=user_id,
                error=str(restore_error),
            )
        raise

    erase_quarantined_secrets(quarantined)
    from .key_encryption import clear_derived_key_cache
    clear_derived_key_cache()

    return quarantined


def split_known_hosts():
    """Give each account its own host keys out of the file all accounts shared.

    Runs once, and leaves a copy as the mark that it did. The shared file stays
    where it is, unused: an image from before this still reads it after a
    rollback. An administrator gets
    all of them. Anybody else gets the hosts they have saved or have a session
    on; the others would tell them where other accounts connect to. A copy, not
    a fresh start, because an empty list accepts whatever key a host shows next.
    """
    shared = config.DATA_DIR / 'known_hosts'
    done = config.DATA_DIR / 'known_hosts.shared'
    if done.exists() or not shared.exists():
        return
    lines = shared.read_text(encoding='utf-8').splitlines(keepends=True)
    users = User.query.all()
    for user in users:
        account = Account(user.id, user.username, user.is_admin)
        try:
            user.get_data_dir()
            if account.known_hosts.exists():
                continue
            kept = lines
            if not account.is_admin:
                used = _hosts_of(account.id)
                kept = [line for line in lines if _host_in(line) in used]
            _write_private(account.known_hosts, kept)
        except OSError as exc:
            # One folder that cannot be written must not keep the server down.
            log_error("Could not give an account its host keys",
                      path=str(account.known_hosts), error=str(exc))
    _write_private(done, lines)
    log_info("Host keys are now kept per account", accounts=len(users))


def _write_private(path, lines):
    draft = path.with_name(f'{path.name}.tmp')
    with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                   'w', encoding='utf-8') as out:
        out.writelines(lines)
    os.replace(draft, path)


def _hosts_of(user_id):
    """The hosts an account has saved or has a session on, in lower case."""
    places = (profile_manager.load_profiles(user_id)
              + jump_host_manager.load_jump_hosts(user_id))
    return ({str(place.get('host')).lower() for place in places}
            | {row.host.lower() for row in SSHSession.query.filter_by(user_id=user_id)})


def _host_in(line):
    """The host a known_hosts line is for: `host`, `host@jump:port` or
    `[either]:port`."""
    name = line.split(' ', 1)[0].lower()
    if name.startswith('['):
        name = name[1:].rsplit(']', 1)[0]
    return name.split('@', 1)[0]
