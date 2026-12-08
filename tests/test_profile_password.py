"""A profile may save its passwords (OWNER RULING 2026-12-08).

They are stored encrypted with the per-user key, never sent back to a page,
and used by the server alone: for the profile the page launched, or by
endpoint for the reconnect routes, which carry no profile id.
"""
import json
from types import SimpleNamespace


def create_socket_user(app, username):
    from app.auth import register_socket_session, register_user
    from app.models import db

    with app.app_context():
        user, error = register_user(username, 'socket-password-123')
        assert error is None
        register_socket_session(user.id, f'{username}-socket')
        db.session.commit()
        return user.id, f'{username}-socket'


def call_socket_handler(app, monkeypatch, handler, sid, payload):
    from flask import request
    import app.socket_events as socket_events

    emitted = []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, data=None, **_kw: emitted.append((event, data)))
    with app.test_request_context('/socket.io'):
        request.sid = sid
        acknowledgement = handler(payload)
    return acknowledgement, emitted

SECRET = 'correct horse battery staple'


def save(app, monkeypatch, sid, payload):
    import app.socket_events as socket_events

    ack, emitted = call_socket_handler(
        app, monkeypatch, socket_events.handle_save_profile, sid, payload)
    assert ack['success'] is True, ack
    return ack['profile'], emitted


def profile_payload(**extra):
    payload = {'name': 'Box', 'host': 'example.com', 'port': 22,
               'username': 'deploy', 'auth_type': 'password'}
    payload.update(extra)
    return payload


def stored_profiles(app, user_id):
    from app import profile_manager

    with app.app_context():
        path = profile_manager.get_user_profiles_file(user_id)
        return path.read_text(encoding='utf-8')


def connect(app, monkeypatch, sid, payload):
    from flask import request
    from app import ssh_manager
    import app.socket_events as socket_events

    calls, emitted = [], []
    monkeypatch.setattr(ssh_manager, 'create_ssh_connection',
                        lambda **kw: (calls.append(kw) or ('pw-session', None)))
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, data=None, **_kw: emitted.append((event, data)))
    with app.test_request_context('/socket.io',
                                  environ_base={'REMOTE_ADDR': '127.0.0.1'}):
        request.sid = sid
        socket_events.handle_ssh_connect(payload)
    return calls, emitted


def errors(emitted):
    return [data['error'] for event, data in emitted if event == 'ssh_error']


def test_saved_password_is_encrypted_and_never_sent_to_the_page(app, monkeypatch):
    user_id, sid = create_socket_user(app, 'pw_store')
    profile, emitted = save(app, monkeypatch, sid, profile_payload(password=SECRET))

    raw = stored_profiles(app, user_id)
    assert SECRET not in raw
    assert json.loads(raw)['profiles'][0]['password_enc']
    for event, data in emitted:
        assert SECRET not in json.dumps(data)
        assert 'password_enc' not in json.dumps(data), event
    assert profile['has_password'] is True
    assert 'password' not in profile and 'password_enc' not in profile
    listed = [data for event, data in emitted if event == 'profiles_list'][0]
    assert listed['profiles'][0]['has_password'] is True


def test_blank_keeps_new_replaces_clear_forgets_and_other_auth_drops(app, monkeypatch):
    from app import profile_manager

    user_id, sid = create_socket_user(app, 'pw_edit')
    profile, _ = save(app, monkeypatch, sid, profile_payload(password=SECRET))
    pid = profile['id']

    def password():
        with app.app_context():
            return profile_manager.saved_password(
                user_id, 'example.com', 22, 'deploy', pid)

    save(app, monkeypatch, sid, profile_payload(id=pid, name='Renamed'))
    assert password() == SECRET
    save(app, monkeypatch, sid, profile_payload(id=pid, password='second'))
    assert password() == 'second'
    profile, _ = save(app, monkeypatch, sid,
                      profile_payload(id=pid, clear_password=True))
    assert profile['has_password'] is False and password() is None

    save(app, monkeypatch, sid, profile_payload(id=pid, password=SECRET))
    keyed, _ = save(app, monkeypatch, sid, profile_payload(
        id=pid, auth_type='key', key_id='some-key'))
    assert keyed['has_password'] is False
    assert 'password_enc' not in stored_profiles(app, user_id)


def test_rejects_a_non_string_or_oversized_password(app, monkeypatch):
    import app.socket_events as socket_events

    _, sid = create_socket_user(app, 'pw_bad')
    for bad in ({'x': 1}, 'x' * 1025):
        ack, _ = call_socket_handler(app, monkeypatch, socket_events.handle_save_profile,
                                     sid, profile_payload(password=bad))
        assert ack['success'] is False


def test_profile_launch_connects_with_the_saved_password(app, monkeypatch):
    _, sid = create_socket_user(app, 'pw_launch')
    profile, _ = save(app, monkeypatch, sid, profile_payload(password=SECRET))

    calls, emitted = connect(app, monkeypatch, sid, {
        'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password', 'profile_id': profile['id']})
    assert 'Password required' not in errors(emitted)
    assert calls[0]['password'] == SECRET


def test_a_typed_password_wins_over_the_saved_one(app, monkeypatch):
    _, sid = create_socket_user(app, 'pw_typed')
    profile, _ = save(app, monkeypatch, sid, profile_payload(password=SECRET))
    calls, _ = connect(app, monkeypatch, sid, {
        'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password', 'password': 'typed', 'profile_id': profile['id']})
    assert calls[0]['password'] == 'typed'


def test_a_profile_password_is_never_sent_to_another_endpoint(app, monkeypatch):
    _, sid = create_socket_user(app, 'pw_mismatch')
    profile, _ = save(app, monkeypatch, sid, profile_payload(password=SECRET))
    for change in ({'host': 'example.org'}, {'port': 2222}, {'username': 'root'}):
        payload = {'host': 'example.com', 'port': 22, 'username': 'deploy',
                   'auth_type': 'password', 'profile_id': profile['id']}
        payload.update(change)
        calls, emitted = connect(app, monkeypatch, sid, payload)
        assert calls == [], change
        assert errors(emitted) == ['Password required'], change


def test_reconnect_route_finds_the_password_by_endpoint(app, monkeypatch):
    _, sid = create_socket_user(app, 'pw_endpoint')
    save(app, monkeypatch, sid, profile_payload(password=SECRET))
    calls, emitted = connect(app, monkeypatch, sid, {
        'host': 'EXAMPLE.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password'})
    assert 'Password required' not in errors(emitted)
    assert calls[0]['password'] == SECRET


def test_another_user_cannot_use_or_decrypt_it(app, monkeypatch):
    from app import profile_manager

    owner_id, owner_sid = create_socket_user(app, 'pw_owner')
    save(app, monkeypatch, owner_sid, profile_payload(password=SECRET))
    _, other_sid = create_socket_user(app, 'pw_other')
    calls, emitted = connect(app, monkeypatch, other_sid, {
        'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password'})
    assert calls == [] and errors(emitted) == ['Password required']

    token = json.loads(stored_profiles(app, owner_id))['profiles'][0]['password_enc']
    with app.app_context():
        assert profile_manager._decrypt(owner_id + 1, token) is None


def test_saved_jump_password_only_for_its_own_jump_host(app, monkeypatch):
    from app import jump_host_manager

    user_id, sid = create_socket_user(app, 'pw_jump')
    with app.app_context():
        jump, error = jump_host_manager.add_jump_host(
            user_id, 'Bastion', 'bastion.example.com', 22, 'hop', 'password')
        assert error is None
    profile, _ = save(app, monkeypatch, sid, profile_payload(
        jump_host_id=jump['id'], jump_password=SECRET))
    assert profile['has_jump_password'] is True

    def attempt(bastion_host):
        return connect(app, monkeypatch, sid, {
            'host': 'example.com', 'port': 22, 'username': 'deploy',
            'auth_type': 'password', 'password': 'typed', 'profile_id': profile['id'],
            'proxy_jump': {'host': bastion_host, 'port': 22, 'username': 'hop'}})

    calls, emitted = attempt('bastion.example.com')
    assert 'Password required' not in errors(emitted)
    assert calls[0]['proxy_jump_password'] == SECRET
    calls, emitted = attempt('other.example.com')
    assert calls == []
    assert errors(emitted) == ['Jump host password or SSH key required']


def test_offer_says_whether_the_password_is_saved(app, monkeypatch):
    import app.socket_events as socket_events

    user_id, sid = create_socket_user(app, 'pw_offer')
    save(app, monkeypatch, sid, profile_payload(password=SECRET))
    offers = []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, data=None, **_kw: offers.append(data))

    def row(**extra):
        values = dict(session_id='s', host='example.com', port=22, username='deploy',
                      key_id=None, auth_type='password', tmux_session_name='t',
                      display_name=None, pane_index=None, user_id=user_id)
        values.update(extra)
        return SimpleNamespace(**values)

    with app.app_context():
        socket_events._offer_persistent_session(row(), 'room')
        socket_events._offer_persistent_session(row(username='root'), 'room')
        socket_events._offer_persistent_session(row(auth_type='key'), 'room')
    assert [offer['saved_password'] for offer in offers] == [True, False, False]
    assert all(SECRET not in json.dumps(offer) for offer in offers)
