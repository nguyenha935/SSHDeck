from types import SimpleNamespace

from sqlalchemy import inspect, text


def _set_policy(monkeypatch, *, enabled=True, users=(), targets=(), remote_users=()):
    import config

    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', enabled)
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_SSHDECK_USERS', frozenset(users))
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_TARGETS', frozenset(targets))
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_REMOTE_USERS', frozenset(remote_users))


def test_tailscale_ssh_disabled_by_default(monkeypatch):
    from app.tailscale_ssh import validate_tailscale_ssh_access

    _set_policy(monkeypatch, enabled=False)
    user = SimpleNamespace(username='admin', is_admin=True)

    assert validate_tailscale_ssh_access(user, 'tiny-server', 'root') == (
        'Tailscale SSH is not enabled for this account'
    )


def test_tailscale_ssh_allows_admin_when_enabled(monkeypatch):
    from app.tailscale_ssh import validate_tailscale_ssh_access

    _set_policy(monkeypatch)
    user = SimpleNamespace(username='admin', is_admin=True)

    assert validate_tailscale_ssh_access(user, 'tiny-server', 'root') is None


def test_tailscale_ssh_allows_explicit_sshdeck_user(monkeypatch):
    from app.tailscale_ssh import validate_tailscale_ssh_access

    _set_policy(monkeypatch, users={'operator'})
    user = SimpleNamespace(username='operator', is_admin=False)

    assert validate_tailscale_ssh_access(user, 'tiny-server', 'root') is None


def test_tailscale_ssh_rejects_unlisted_sshdeck_user(monkeypatch):
    from app.tailscale_ssh import validate_tailscale_ssh_access

    _set_policy(monkeypatch, users={'operator'})
    user = SimpleNamespace(username='viewer', is_admin=False)

    assert validate_tailscale_ssh_access(user, 'tiny-server', 'root') == (
        'Tailscale SSH is not enabled for this account'
    )


def test_tailscale_ssh_enforces_target_and_remote_user_allowlists(monkeypatch):
    from app.tailscale_ssh import validate_tailscale_ssh_access

    _set_policy(monkeypatch, targets={'tiny-server'}, remote_users={'root'})
    user = SimpleNamespace(username='admin', is_admin=True)

    assert validate_tailscale_ssh_access(user, 'TINY-SERVER', 'root') is None
    assert validate_tailscale_ssh_access(user, 'other-server', 'root') == (
        'Tailscale SSH target is not allowed'
    )
    assert validate_tailscale_ssh_access(user, 'tiny-server', 'ubuntu') == (
        'Tailscale SSH remote username is not allowed'
    )


def test_profile_launch_authorization_tracks_target_policy(monkeypatch):
    from app.tailscale_ssh import profile_is_authorized_for_launch

    _set_policy(
        monkeypatch,
        enabled=True,
        targets=('tiny-server',),
        remote_users=('root',),
    )
    user = SimpleNamespace(id=1, is_admin=True, username='admin')

    assert profile_is_authorized_for_launch(user, {
        'auth_type': 'tailscale',
        'host': 'tiny-server',
        'username': 'root',
    }) is True
    assert profile_is_authorized_for_launch(user, {
        'auth_type': 'tailscale',
        'host': 'other-server',
        'username': 'root',
    }) is False
    assert profile_is_authorized_for_launch(user, {
        'auth_type': 'key',
        'host': 'other-server',
        'username': 'root',
    }) is True


def test_profile_list_includes_transient_tailscale_authorization(
        monkeypatch):
    import app.socket_events as socket_events

    _set_policy(
        monkeypatch,
        enabled=True,
        targets=('tiny-server',),
        remote_users=('root',),
    )
    user = SimpleNamespace(id=7, is_admin=True, username='admin')
    stored_profiles = [
        {
            'id': 'allowed',
            'auth_type': 'tailscale',
            'host': 'tiny-server',
            'username': 'root',
        },
        {
            'id': 'denied',
            'auth_type': 'tailscale',
            'host': 'other-server',
            'username': 'root',
        },
        {
            'id': 'key',
            'auth_type': 'key',
            'host': 'server.example',
            'username': 'root',
        },
    ]
    monkeypatch.setattr(
        socket_events.profile_manager,
        'load_profiles',
        lambda _user_id: stored_profiles,
    )
    emitted = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload: emitted.append((event, payload)),
    )

    socket_events.handle_list_profiles.__wrapped__(current_user=user)

    profiles = emitted[0][1]['profiles']
    assert profiles[0]['tailscale_authorized'] is True
    assert profiles[1]['tailscale_authorized'] is False
    assert 'tailscale_authorized' not in profiles[2]
    assert all('tailscale_authorized' not in profile for profile in stored_profiles)


def test_backend_rejects_unauthorized_tailscale_connection(app, monkeypatch):
    from flask import request
    from app import ssh_manager
    from app.auth import register_socket_session, register_user
    from app.models import db
    import app.socket_events as socket_events

    _set_policy(monkeypatch)
    with app.app_context():
        admin, error = register_user('policyadmin', 'password-123')
        assert error is None and admin.is_admin
        viewer, error = register_user('policyviewer', 'password-123')
        assert error is None and not viewer.is_admin
        register_socket_session(viewer.id, 'unauthorized-socket')
        db.session.commit()

    def fail_create_ssh_connection(**kwargs):
        raise AssertionError('SSH manager must not be called')

    monkeypatch.setattr(ssh_manager, 'create_ssh_connection', fail_create_ssh_connection)
    emitted = []
    audits = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload=None, **kwargs: emitted.append((event, payload)),
    )
    monkeypatch.setattr(
        socket_events,
        'log_tailscale_ssh_usage',
        lambda *args, **kwargs: audits.append((args, kwargs)),
    )

    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'unauthorized-socket'
        socket_events.handle_ssh_connect({
            'host': 'tiny-server',
            'port': 22,
            'username': 'root',
            'auth_type': 'tailscale',
        })

    assert emitted == [(
        'ssh_error',
        {'error': 'Tailscale SSH is not enabled for this account', 'client_request_id': None},
    )]
    assert audits[0][1] == {
        'allowed': False,
        'error': 'Tailscale SSH is not enabled for this account',
    }


def test_tailscale_option_is_visible_only_to_authorized_users(app, client, monkeypatch):
    from app.auth import register_user

    with app.app_context():
        user, error = register_user('visibleadmin', 'password-123')
        assert error is None and user.is_admin

    response = client.post('/login', data={
        'username': 'visibleadmin',
        'password': 'password-123',
    })
    assert response.status_code == 302

    _set_policy(monkeypatch, enabled=False)
    assert b'<option value="tailscale"' not in client.get('/').data

    _set_policy(monkeypatch, enabled=True)
    assert b'<option value="tailscale"' in client.get('/').data


def test_auth_type_migration_backfills_persistent_key_sessions(app):
    from app.models import db, ensure_ssh_session_columns

    with app.app_context():
        db.session.execute(text('DROP TABLE ssh_sessions'))
        db.session.execute(text(
            'CREATE TABLE ssh_sessions ('
            'id INTEGER PRIMARY KEY, session_id VARCHAR(36) NOT NULL, '
            'user_id INTEGER NOT NULL, host VARCHAR(256) NOT NULL, '
            'port INTEGER NOT NULL, username VARCHAR(128) NOT NULL, '
            'connected BOOLEAN DEFAULT 1, created_at DATETIME, last_activity DATETIME, '
            'is_persistent BOOLEAN NOT NULL DEFAULT 0, key_id VARCHAR(64), '
            'tmux_session_name VARCHAR(256), display_name VARCHAR(128))'
        ))
        db.session.execute(text(
            "INSERT INTO ssh_sessions "
            "(id, session_id, user_id, host, port, username, is_persistent, key_id) "
            "VALUES (1, 'password-session', 1, 'one', 22, 'root', 1, NULL), "
            "(2, 'key-session', 1, 'two', 22, 'root', 1, 'key-1')"
        ))
        db.session.commit()

        ensure_ssh_session_columns()

        columns = {column['name'] for column in inspect(db.engine).get_columns('ssh_sessions')}
        rows = db.session.execute(text(
            'SELECT session_id, auth_type FROM ssh_sessions ORDER BY id'
        )).all()

        assert 'auth_type' in columns
        assert rows == [('password-session', 'password'), ('key-session', 'key')]


def test_tailscale_tmux_reconnect_survives_sshdeck_restart(app, monkeypatch):
    import config
    from flask import request
    from app import ssh_manager
    from app.auth import register_socket_session, register_user
    from app.models import db, SSHSession
    import app.socket_events as socket_events

    _set_policy(monkeypatch)

    with app.app_context():
        user, error = register_user('tailscaleadmin', 'socket-password-123')
        assert error is None
        user_id = user.id
        db.session.add(SSHSession(
            session_id='old-tailscale-session',
            user_id=user_id,
            host='tiny-server',
            port=22,
            username='root',
            connected=False,
            is_persistent=True,
            auth_type='tailscale',
            tmux_session_name='sshdeck_tiny_root',
            display_name='Tiny root',
        ))
        register_socket_session(user_id, 'restart-socket')
        db.session.commit()

    calls = []
    registered = {}

    def fake_create_ssh_connection(**kwargs):
        calls.append(kwargs)
        session_id = kwargs.get('session_id') or 'new-tailscale-session'
        registered[session_id] = {
            'connected': True,
            'auth_type': 'tailscale',
            'tmux_session_name': 'sshdeck_tiny_root',
        }
        return session_id, None

    def fake_get_session(session_id):
        # The restart emptied the in-memory registry: nothing answers for the
        # saved id until the reattach registers it.
        return registered.get(session_id)

    monkeypatch.setattr(ssh_manager, 'create_ssh_connection', fake_create_ssh_connection)
    monkeypatch.setattr(ssh_manager, 'get_session', fake_get_session)
    monkeypatch.setattr(config, 'TMUX_ENABLED', True)
    emitted = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload=None, **kwargs: emitted.append((event, payload)),
    )

    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'restart-socket'
        socket_events.restore_user_sessions(user_id)
        persistent = next(
            payload for event, payload in emitted
            if event == 'persistent_session_available'
        )
        assert persistent['auth_type'] == 'tailscale'

        emitted.clear()
        socket_events.handle_ssh_connect({
            'host': persistent['host'],
            'port': persistent['port'],
            'username': persistent['username'],
            'auth_type': persistent['auth_type'],
            'use_tmux': True,
            'reconnect_tmux_name': persistent['tmux_session_name'],
            # W13-B5: a reattach claim carries the SOURCE session id, and the
            # server binds the claim to exactly that row. The restore offer
            # already publishes it, so the client has it to send.
            'session_id': persistent['session_id'],
            'display_name': persistent['display_name'],
        })

    connected = next(
        payload for event, payload in emitted
        if event == 'ssh_connected'
    )
    assert connected['auth_type'] == 'tailscale'
    assert calls[0]['auth_type'] == 'tailscale'
    assert calls[0]['reconnect_tmux_name'] == 'sshdeck_tiny_root'
    # Owner ruling 2026-10-02: the offer keeps its identity across the
    # restart -- the same id, the same row (it used to be re-inserted under a
    # fresh id, which lost the pane and replaced the chip on every device).
    assert calls[0]['session_id'] == 'old-tailscale-session'
    assert connected['session_id'] == 'old-tailscale-session'

    with app.app_context():
        rows = SSHSession.query.filter_by(user_id=user_id).all()
        assert [row.session_id for row in rows] == ['old-tailscale-session']
        assert rows[0].auth_type == 'tailscale'
        assert rows[0].connected is True


def test_socket_rejects_invalid_startup_commands_before_connect(app, monkeypatch):
    from flask import request
    from app import ssh_manager
    from app.auth import register_socket_session, register_user
    from app.models import db
    import app.socket_events as socket_events

    with app.app_context():
        user, error = register_user('startupinvalid', 'socket-password-123')
        assert error is None
        register_socket_session(user.id, 'startup-invalid-socket')
        db.session.commit()

    def fail_create_ssh_connection(**_kwargs):
        raise AssertionError('SSH manager must not be called')

    monkeypatch.setattr(ssh_manager, 'create_ssh_connection', fail_create_ssh_connection)
    emitted = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload=None, **kwargs: emitted.append((event, payload)),
    )

    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'startup-invalid-socket'
        socket_events.handle_ssh_connect({
            'host': 'tiny-server',
            'port': 22,
            'username': 'root',
            'password': 'secret',
            'startup_commands': ['echo unsafe'],
        })

    assert emitted == [(
        'ssh_error',
        {'error': 'Startup commands must be text', 'client_request_id': None},
    )]


def test_tmux_reconnect_does_not_pass_startup_commands_to_ssh_manager(app, monkeypatch):
    import config
    from flask import request
    from app import ssh_manager
    from app.auth import register_socket_session, register_user
    from app.models import db, SSHSession
    import app.socket_events as socket_events

    with app.app_context():
        user, error = register_user('startupreconnect', 'socket-password-123')
        assert error is None
        db.session.add(SSHSession(
            session_id='existing-startup-session',
            user_id=user.id,
            host='tiny-server',
            port=22,
            username='root',
            connected=False,
            is_persistent=True,
            tmux_session_name='sshdeck_tiny_root',
        ))
        register_socket_session(user.id, 'startup-reconnect-socket')
        db.session.commit()

    calls = []
    monkeypatch.setattr(
        ssh_manager,
        'create_ssh_connection',
        lambda **kwargs: (calls.append(kwargs) or ('new-startup-session', None)),
    )
    monkeypatch.setattr(
        ssh_manager,
        'get_session',
        # Nothing runs under the saved id before this connect: it is an offer.
        lambda _session_id: {'tmux_session_name': 'sshdeck_tiny_root'} if calls else None,
    )
    monkeypatch.setattr(config, 'TMUX_ENABLED', True)
    monkeypatch.setattr(socket_events, 'emit', lambda *_args, **_kwargs: None)

    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'startup-reconnect-socket'
        socket_events.handle_ssh_connect({
            'host': 'tiny-server',
            'port': 22,
            'username': 'root',
            'password': 'secret',
            'use_tmux': True,
            'reconnect_tmux_name': 'sshdeck_tiny_root',
            # W13-B5: the reattach claim is bound to this exact source row.
            'session_id': 'existing-startup-session',
            'startup_commands': 'echo should-not-run',
        })

    assert calls[0]['startup_commands'] == ''


def test_socket_rejects_invalid_startup_commands_without_dns_lookup(app, monkeypatch):
    import config
    from flask import request
    from app.auth import register_socket_session, register_user
    from app.models import db
    import app.socket_events as socket_events
    from app import ssh_target

    with app.app_context():
        user, error = register_user('startupnodns', 'socket-password-123')
        assert error is None
        register_socket_session(user.id, 'startup-no-dns-socket')
        db.session.commit()

    emitted = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload=None, **kwargs: emitted.append((event, payload)),
    )
    monkeypatch.setattr(config, 'BLOCK_INTERNAL_SSH', True)
    monkeypatch.setattr(
        ssh_target.socket,
        'getaddrinfo',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError('DNS must not be queried')
        ),
    )

    with app.test_request_context('/socket.io', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = 'startup-no-dns-socket'
        socket_events.handle_ssh_connect({
            'host': 'tiny-server',
            'port': 22,
            'username': 'root',
            'password': 'secret',
            'startup_commands': ['echo unsafe'],
        })

    assert emitted == [(
        'ssh_error',
        {'error': 'Startup commands must be text', 'client_request_id': None},
    )]


def test_socket_save_profile_stores_normalized_startup_commands(app, monkeypatch):
    from flask import request
    from app.auth import register_socket_session, register_user
    from app.models import db
    import app.socket_events as socket_events

    with app.app_context():
        user, error = register_user('startupprofile', 'socket-password-123')
        assert error is None
        register_socket_session(user.id, 'startup-profile-socket')
        db.session.commit()

    emitted = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload=None, **kwargs: emitted.append((event, payload)),
    )

    with app.test_request_context('/socket.io'):
        request.sid = 'startup-profile-socket'
        socket_events.handle_save_profile({
            'name': 'Production',
            'host': 'example.com',
            'port': 22,
            'username': 'deploy',
            'auth_type': 'password',
            'startup_commands': 'echo connected\r\nwhoami',
        })

    saved_profile = next(payload['profile'] for event, payload in emitted if event == 'profile_saved')
    assert saved_profile['startup_commands'] == 'echo connected\nwhoami'


def test_socket_save_profile_rejects_invalid_startup_commands(app, monkeypatch):
    from flask import request
    from app import profile_manager
    from app.auth import register_socket_session, register_user
    from app.models import db
    import app.socket_events as socket_events

    with app.app_context():
        user, error = register_user('startupprofilebad', 'socket-password-123')
        assert error is None
        user_id = user.id
        register_socket_session(user_id, 'startup-profile-invalid-socket')
        db.session.commit()

    emitted = []
    monkeypatch.setattr(
        socket_events,
        'emit',
        lambda event, payload=None, **kwargs: emitted.append((event, payload)),
    )

    with app.test_request_context('/socket.io'):
        request.sid = 'startup-profile-invalid-socket'
        answer = socket_events.handle_save_profile({
            'name': 'Production',
            'host': 'example.com',
            'port': 22,
            'username': 'deploy',
            'auth_type': 'password',
            'startup_commands': ['echo unsafe'],
        })

    # In the ack alone: an `error` event beside it showed the refusal twice.
    assert answer == {'success': False, 'error': 'Startup commands must be text'}
    assert emitted == []
    with app.app_context():
        assert profile_manager.load_profiles(user_id) == []


# --- Allowlist env-var resolution ------------------------------------------
#
# TAILSCALE_SSH_ALLOWED_SSHDECK_USERS is the ONE allowlist variable. The
# pre-standalone alias that used to be honoured as a fallback was removed at the
# standalone cutover (entry 9 superseded): SSHDeck is its own project,
# not a rename of a running deployment, and neither the container environment nor
# the operator env list defined the old name.
#
# The guarantees that survive that removal are asserted below, including the
# load-bearing one: a set-but-EMPTY variable is a deliberate revocation and must
# grant nobody. That was the reason the fallback keyed off presence in os.environ
# rather than the parsed value, and it must keep holding now that the single
# variable is read directly.

# Composed, not spelled: the standalone tree contains no predecessor identity
# string, while the retired variable is still exercised for inertness.
RETIRED_ALLOWLIST_ENV = 'TAILSCALE_SSH_ALLOWED_' + 'WEB' + 'SSH' + '_USERS'

def _resolve(monkeypatch, **environ):
    """Re-resolve the allowlist from a controlled environment."""
    import config

    monkeypatch.delenv('TAILSCALE_SSH_ALLOWED_SSHDECK_USERS', raising=False)
    # The retired pre-standalone allowlist name must have no effect even if some
    # environment still defines it. Its literal is composed rather than spelled so
    # the standalone tree carries no predecessor identity string, and cleared here
    # so the test below can prove it is inert.
    monkeypatch.delenv(RETIRED_ALLOWLIST_ENV, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    return config._csv_env('TAILSCALE_SSH_ALLOWED_SSHDECK_USERS')


def test_sshdeck_allowlist_is_used_when_only_the_new_name_is_set(monkeypatch):
    assert _resolve(
        monkeypatch, TAILSCALE_SSH_ALLOWED_SSHDECK_USERS='alice,bob'
    ) == frozenset({'alice', 'bob'})


def test_the_retired_alias_grants_nothing(monkeypatch):
    """The removed name must be inert, not a hidden second source of access."""
    assert _resolve(
        monkeypatch, **{RETIRED_ALLOWLIST_ENV: 'legacy-user'}
    ) == frozenset()


def test_explicitly_emptied_allowlist_revokes_everyone(monkeypatch):
    """Set-but-empty is a deliberate revocation, not an absence.

    Previously this had to defeat a fallback; it must still grant nobody now that
    the single canonical variable is read directly.
    """
    assert _resolve(
        monkeypatch, TAILSCALE_SSH_ALLOWED_SSHDECK_USERS=''
    ) == frozenset()


def test_whitespace_only_entries_are_not_users(monkeypatch):
    assert _resolve(
        monkeypatch, TAILSCALE_SSH_ALLOWED_SSHDECK_USERS=' , alice , '
    ) == frozenset({'alice'})


def test_neither_name_set_grants_nobody(monkeypatch):
    assert _resolve(monkeypatch) == frozenset()


def test_validator_honours_the_canonical_allowlist(monkeypatch):
    """End to end: the resolved allowlist actually reaches the access decision."""
    import config
    from app.tailscale_ssh import validate_tailscale_ssh_access

    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', True)
    monkeypatch.setattr(
        config, 'TAILSCALE_SSH_ALLOWED_SSHDECK_USERS',
        _resolve(monkeypatch,
                 TAILSCALE_SSH_ALLOWED_SSHDECK_USERS='legacy-user'))
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_TARGETS', frozenset({'tiny-server'}))
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_REMOTE_USERS', frozenset({'root'}))

    allowed = SimpleNamespace(username='legacy-user', is_admin=False)
    assert validate_tailscale_ssh_access(allowed, 'tiny-server', 'root') is None

    denied = SimpleNamespace(username='someone-else', is_admin=False)
    assert validate_tailscale_ssh_access(denied, 'tiny-server', 'root') is not None
