"""Who a login belongs to, when it ends, and what a guess costs."""
from types import SimpleNamespace

import pytest

# Imported before any app is made: the handlers then go on every app's server.
from app import socket_events  # noqa: F401

PASSWORD = 'password123'


@pytest.fixture
def limits(app, monkeypatch):
    """The login limits on, and nothing counted yet."""
    import config
    from app import auth
    from app.rate_limiter import InMemoryRateLimiter

    monkeypatch.setattr(config, 'RATELIMIT_ENABLED', True)
    monkeypatch.setattr(auth, '_rate_limiter', InMemoryRateLimiter())
    return config


def create(username, **fields):
    from app.auth import register_user
    from app.models import db
    user, error = register_user(username, PASSWORD)
    assert error is None
    for name, value in fields.items():
        setattr(user, name, value)
    db.session.commit()
    return user


def request(app, client, method, path, **kwargs):
    """One request that knows no signed-in user but its own: flask-login keeps
    the user on the app context, and the app fixture holds one for the test."""
    from flask import g
    g.pop('_login_user', None)
    try:
        return client.open(path, method=method, **kwargs)
    finally:
        g.pop('_login_user', None)


def sign_in(app, username, password=PASSWORD, remember=True, client=None, **kwargs):
    client = client or app.test_client()
    data = {'username': username, 'password': password}
    if remember:
        data['remember'] = 'on'
    reply = request(app, client, 'POST', '/login', data=data, **kwargs)
    return client, reply


def is_signed_in(app, client):
    reply = request(app, client, 'GET', '/')
    assert reply.status_code in (200, 302)
    return reply.status_code == 200


def open_socket(app, client):
    from flask import g
    from app import socketio
    g.pop('_login_user', None)
    try:
        return socketio.test_client(app, flask_test_client=client)
    finally:
        g.pop('_login_user', None)


def forget_session(client):
    client.delete_cookie('sshdeck_session')
    assert client.get_cookie('sshdeck_remember') is not None


# ── ACC-1: a login ends with its account ────────────────────────────────────

def test_a_deleted_accounts_login_does_not_open_the_next_account(app):
    from app.models import User

    create('boss')
    target_id = create('leaver').id
    admin, _ = sign_in(app, 'boss')
    with_session, _ = sign_in(app, 'leaver')
    with_remember, _ = sign_in(app, 'leaver')
    forget_session(with_remember)
    assert is_signed_in(app, with_session)

    reply = request(app, admin, 'POST', f'/admin/api/users/{target_id}/delete')
    assert reply.status_code == 200
    assert create('newcomer').id == target_id

    assert not is_signed_in(app, with_session)
    assert not is_signed_in(app, with_remember)
    newcomer, _ = sign_in(app, 'newcomer')
    assert open_socket(app, newcomer).is_connected()
    assert not open_socket(app, with_session).is_connected()
    assert User.query.count() == 2


def test_a_cookie_from_before_the_login_token_is_refused_not_an_error(app):
    from app.auth import load_user
    user = create('oldcookie')
    for token in (str(user.id), '', 'abc', f'{user.id}.', f'{user.id}..1',
                  f'{user.id}.{user.login_epoch}', f'{user.id}.{user.login_epoch}.x'):
        assert load_user(token) is None, token
    assert load_user(user.login_token()) is user


def test_the_upgrade_gives_every_existing_account_an_epoch(app):
    """A database from before the column, and rows an older image added after a
    rollback: both are filled at the next start, one value per account."""
    from sqlalchemy import text
    from app.models import db, User, ensure_user_columns

    create('first')
    create('second')
    db.session.execute(text('ALTER TABLE users DROP COLUMN login_epoch'))
    db.session.commit()
    ensure_user_columns()
    # What the older image writes: it does not know the column.
    db.session.execute(text(
        "INSERT INTO users (username, password_hash, is_admin, is_locked) "
        "VALUES ('added_by_old_image', 'x', 0, 0)"))
    db.session.commit()
    ensure_user_columns()

    db.session.expire_all()
    epochs = [user.login_epoch for user in User.query.all()]
    assert len(epochs) == 3 and len(set(epochs)) == 3
    assert all(len(epoch) == 32 for epoch in epochs)
    ensure_user_columns()
    db.session.expire_all()
    assert [user.login_epoch for user in User.query.all()] == epochs


# ── ACC-2: a login can be ended, and ends by itself ─────────────────────────

def test_sign_out_other_devices_keeps_only_this_browser(app, monkeypatch):
    from app.models import SocketSession, db

    user_id = create('traveller').id
    here, _ = sign_in(app, 'traveller')
    lost, _ = sign_in(app, 'traveller')
    lost_session_only, _ = sign_in(app, 'traveller', remember=False)
    forget_session(lost)
    mine = here.get_cookie('sshdeck_browser_id').value
    db.session.add_all([
        SocketSession(user_id=user_id, socket_sid='here', browser_id=mine),
        SocketSession(user_id=user_id, socket_sid='lost', browser_id='a' * 32),
    ])
    db.session.commit()
    closed = []
    monkeypatch.setattr('app.socketio', SimpleNamespace(server=SimpleNamespace(
        disconnect=lambda sid, namespace='/': closed.append(sid))))

    reply = request(app, here, 'POST', '/api/account/sign-out-others')
    assert (reply.status_code, reply.get_json()) == (200, {'ok': True})

    assert closed == ['lost']
    assert [row.socket_sid for row in SocketSession.query.all()] == ['here']
    assert is_signed_in(app, here)
    forget_session(here)
    assert is_signed_in(app, here), 'this browser keeps "remember me"'
    assert not is_signed_in(app, lost)
    assert not is_signed_in(app, lost_session_only)


def test_a_remembered_login_ends_after_seven_days(app, monkeypatch):
    import config
    from app import auth

    user = create('weekold')
    token = user.login_token()
    now = auth.time.time()
    limit = config.REMEMBER_COOKIE_DURATION.total_seconds()
    monkeypatch.setattr(auth.time, 'time', lambda: now + limit - 5)
    assert auth.load_user(token) is user
    monkeypatch.setattr(auth.time, 'time', lambda: now + limit + 5)
    assert auth.load_user(token) is None


def test_a_password_change_leaves_other_devices_signed_in(app):
    # OWNER RULING 2026-10-05.
    create('changer')
    here, _ = sign_in(app, 'changer')
    other, _ = sign_in(app, 'changer')
    reply = request(app, here, 'POST', '/api/account/password', json={
        'current_password': PASSWORD, 'new_password': 'another-password',
        'confirm_password': 'another-password'})
    assert reply.status_code == 200
    assert is_signed_in(app, here) and is_signed_in(app, other)


def test_a_lock_ends_the_logins_for_good(app):
    create('boss')
    target_id = create('locked').id
    admin, _ = sign_in(app, 'boss')
    old, _ = sign_in(app, 'locked')
    for action in ('lock', 'unlock'):
        reply = request(app, admin, 'POST', f'/admin/api/users/{target_id}/{action}')
        assert reply.status_code == 200
    assert not is_signed_in(app, old)
    again, _ = sign_in(app, 'locked')
    assert is_signed_in(app, again)


# ── ACC-3: guesses are counted per name, network and account ────────────────

def refused_by_limit(reply):
    return b'Too many login attempts' in reply.data


def test_one_name_has_one_allowance_whatever_the_address(app, limits):
    limits.RATELIMIT_LOGIN_NAME_LIMIT = '4 per hour'
    create('target')
    create('bystander')
    for attempt in range(4):
        _, reply = sign_in(app, 'target', password='wrong-password',
                           environ_base={'REMOTE_ADDR': f'198.51.100.{attempt}'})
        assert not refused_by_limit(reply)
    _, reply = sign_in(app, 'target', environ_base={'REMOTE_ADDR': '203.0.113.9'})
    assert refused_by_limit(reply)
    _, reply = sign_in(app, 'bystander', environ_base={'REMOTE_ADDR': '203.0.113.9'})
    assert reply.status_code == 302


def test_a_name_without_an_account_is_limited_the_same(app, limits):
    """Otherwise the refusal would tell which names exist."""
    limits.RATELIMIT_LOGIN_NAME_LIMIT = '2 per hour'
    replies = [sign_in(app, 'nobody', environ_base={'REMOTE_ADDR': f'198.51.100.{n}'})[1]
               for n in range(3)]
    assert [refused_by_limit(reply) for reply in replies] == [False, False, True]


def test_an_ipv6_network_is_one_address_to_the_limiter(limits):
    from app.auth import check_rate_limit
    blocked = [check_rate_limit(f'2001:db8:1:2::{n}', 'login', '2 per minute')
               for n in range(1, 4)]
    assert blocked == [False, False, True]
    assert not check_rate_limit('2001:db8:1:3::1', 'login', '2 per minute')
    assert not check_rate_limit('198.51.100.1', 'login', '1 per minute')
    assert not check_rate_limit('198.51.100.2', 'login', '1 per minute')


def test_the_password_change_limit_follows_the_account(app, limits):
    limits.RATELIMIT_LOGIN_LIMIT = '3 per minute'
    create('guessed')
    client, _ = sign_in(app, 'guessed')
    codes = [request(app, client, 'POST', '/api/account/password',
                     environ_base={'REMOTE_ADDR': f'198.51.100.{n}'},
                     json={'current_password': 'wrong', 'new_password': 'x' * 10,
                           'confirm_password': 'x' * 10}).status_code
             for n in range(4)]
    assert codes == [400, 400, 400, 429]


# ── ACC-4: the way back after signing in stays on this site ─────────────────

@pytest.mark.parametrize('target, location', [
    ('/settings?tab=1#x', '/settings?tab=1#x'),
    ('//elsewhere.example', '/'),
    ('/\t/elsewhere.example', '/'),
    ('/\n/elsewhere.example', '/'),
    ('/ /elsewhere.example', '/'),
    ('/\\elsewhere.example', '/'),
    ('https://elsewhere.example/', '/'),
])
def test_next_only_leads_to_a_path_of_this_site(app, target, location):
    create('reader')
    client, _ = sign_in(app, 'reader')
    reply = request(app, client, 'GET', '/login', query_string={'next': target})
    assert (reply.status_code, reply.headers['Location']) == (302, location)


# ── ACC-6 / ACC-7: rights that hang on a name or a role ─────────────────────

@pytest.mark.parametrize('allowlist, closed', [
    (frozenset(), [('ts', False)]),
    (frozenset({'second'}), []),
])
def test_a_demoted_administrator_loses_the_shared_identity(
        app, monkeypatch, allowlist, closed):
    import config
    from app import ssh_manager

    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', True)
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_SSHDECK_USERS', allowlist)
    create('boss')
    target_id = create('second', is_admin=True).id
    monkeypatch.setattr(ssh_manager, 'sessions', {
        'ts': {'user_id': target_id, 'shared_identity': True},
        'key': {'user_id': target_id, 'shared_identity': False},
    })
    calls = []
    monkeypatch.setattr(
        ssh_manager, 'close_session',
        lambda sid, kill_tmux=False, expected_session=None: calls.append((sid, kill_tmux)))
    admin, _ = sign_in(app, 'boss')
    reply = request(app, admin, 'POST', f'/admin/api/users/{target_id}/demote')
    assert reply.status_code == 200
    assert calls == closed


def register(app, username):
    return request(app, app.test_client(), 'POST', '/register', data={
        'username': username, 'password': PASSWORD, 'confirm_password': PASSWORD})


def test_a_name_with_rights_cannot_be_registered_by_anyone(app, monkeypatch):
    import config
    from app.models import User

    monkeypatch.setattr(config, 'ADMIN_USERS', ['operator'])
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_SSHDECK_USERS', frozenset({'netuser'}))
    names = lambda: sorted(user.username for user in User.query.all())

    assert register(app, 'operator').status_code == 302, 'the first account is the operator'
    reply = register(app, 'netuser')
    assert b'Username already exists' in reply.data
    assert register(app, 'someone').status_code == 302
    assert names() == ['operator', 'someone']

    admin, _ = sign_in(app, 'operator')
    reply = request(app, admin, 'POST', '/admin/api/users',
                    json={'username': 'netuser', 'password': PASSWORD})
    assert reply.status_code == 201
    listed = {row['username']: row['admin_by_config'] for row in
              request(app, admin, 'GET', '/admin/api/users').get_json()['users']}
    assert listed == {'operator': True, 'someone': False, 'netuser': False}


# ── ACC-8: a socket is found by its room, not only by its row ───────────────

@pytest.mark.parametrize('ending', ['revoke', 'logout', 'cleanup'])
def test_a_socket_without_a_fresh_row_is_closed_too(app, ending):
    from datetime import datetime, timedelta, timezone
    from app import socketio, user_lifecycle
    from app.auth import cleanup_inactive_socket_sessions
    from app.models import SocketSession, db

    user_id = create('listener').id
    client, _ = sign_in(app, 'listener')
    socket = open_socket(app, client)
    assert socket.is_connected()
    if ending == 'cleanup':
        SocketSession.query.update(
            {'last_activity': datetime.now(timezone.utc) - timedelta(minutes=31)})
        db.session.commit()
        assert cleanup_inactive_socket_sessions(timeout_minutes=30) == 1
    else:
        SocketSession.query.delete()
        db.session.commit()
        if ending == 'revoke':
            user_lifecycle.revoke_user_access(user_id, socketio)
        else:
            user_lifecycle.logout_browser_session(
                user_id, browser_id='b' * 32, socketio_instance=socketio)
    assert not socket.is_connected()
    assert SocketSession.query.count() == 0


# ── ACC-9: Secure cookies by the scheme of the request ──────────────────────

@pytest.mark.parametrize('scheme, secure', [('https', True), ('http', False)])
def test_auto_marks_every_cookie_by_its_own_request(app, scheme, secure):
    from app import SecureCookiesOverHttps
    app.wsgi_app = SecureCookiesOverHttps(app.wsgi_app)
    create('twoways')
    client, reply = sign_in(app, 'twoways', base_url=f'{scheme}://localhost')
    cookies = {line.split('=')[0]: '; secure' in line.lower()
               for line in reply.headers.getlist('Set-Cookie')}
    assert cookies == {'sshdeck_session': secure, 'sshdeck_remember': secure,
                       'sshdeck_browser_id': secure}
    page = request(app, client, 'GET', '/', base_url=f'{scheme}://localhost')
    assert page.status_code == 200


# ── LOGIN-NAME: a password in the name field ────────────────────────────────

def test_the_log_names_only_accounts_that_exist(app, monkeypatch):
    import app as application
    logged = []
    for name in ('log_login_attempt', 'log_registration'):
        monkeypatch.setattr(application, name, lambda user, ok, *rest: logged.append((user, ok)))
    create('known')
    sign_in(app, 'hunter2-typed-in-the-name-field', password='')
    sign_in(app, 'known', password='wrong')
    register(app, 'a name with my-password')
    register(app, 'known')
    assert logged == [('(unknown)', False), ('known', False),
                      ('(unknown)', False), ('known', False)]
