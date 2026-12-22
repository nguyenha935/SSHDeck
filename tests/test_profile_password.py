"""A profile may save its passwords (OWNER RULING 2026-12-08).

They are stored encrypted with the per-user key, never sent back to a page,
and used by the server alone: for the profile the page launched, or by
endpoint for the reconnect routes, which carry no profile id.
"""
import json
from types import SimpleNamespace

import pytest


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


def test_changing_endpoint_with_blank_password_drops_saved_password(app, monkeypatch):
    from app import profile_manager

    user_id, sid = create_socket_user(app, 'pw_retarget')
    profile, _ = save(app, monkeypatch, sid, profile_payload(password=SECRET))
    pid = profile['id']

    for change in ({'host': 'other.example.com'}, {'port': 2222}, {'username': 'root'}):
        save(app, monkeypatch, sid, profile_payload(id=pid, password=SECRET))
        updated, _ = save(app, monkeypatch, sid, profile_payload(id=pid, **change))
        assert updated['has_password'] is False, change
        assert 'password_enc' not in stored_profiles(app, user_id), change
        with app.app_context():
            assert profile_manager.saved_password(
                user_id,
                change.get('host', 'example.com'),
                change.get('port', 22),
                change.get('username', 'deploy'),
                pid,
            ) is None


def test_bastion_profile_password_never_leaks_to_direct_connect_or_offer(app, monkeypatch):
    from app import jump_host_manager, profile_manager
    import app.socket_events as socket_events

    user_id, sid = create_socket_user(app, 'pw_bastion_iso')
    with app.app_context():
        jump, err = jump_host_manager.add_jump_host(
            user_id, 'Bastion', 'bastion.example.com', 22, 'hop', 'password')
        assert err is None
    profile, _ = save(app, monkeypatch, sid, profile_payload(
        password=SECRET, jump_host_id=jump['id'], jump_password='jump-secret'))

    # Direct endpoint lookup (profile_id=None) must ignore bastion profiles.
    with app.app_context():
        assert profile_manager.has_saved_password(user_id, 'example.com', 22, 'deploy') is False
        assert profile_manager.saved_password(user_id, 'example.com', 22, 'deploy') is None

    # Direct connect naming the bastion profile_id WITHOUT proxy_jump must refuse.
    calls, emitted = connect(app, monkeypatch, sid, {
        'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password', 'profile_id': profile['id']})
    assert calls == [] and errors(emitted) == ['Password required']

    # Direct connect with a foreign jump_host_id is refused.
    other_id, _ = create_socket_user(app, 'pw_bastion_other')
    with app.app_context():
        foreign_jump, _ = jump_host_manager.add_jump_host(
            other_id, 'Foreign', 'bastion.example.com', 22, 'hop', 'password')
    calls, emitted = connect(app, monkeypatch, sid, {
        'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password', 'password': 'typed',
        'jump_host_id': foreign_jump['id'],
        'proxy_jump': {'host': 'bastion.example.com', 'port': 22,
                       'username': 'hop', 'password': 'x'}})
    assert calls == [] and errors(emitted) == ['Selected jump host not found']

    # Valid bastion connect resolves both target and bastion passwords.
    calls, emitted = connect(app, monkeypatch, sid, {
        'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password', 'profile_id': profile['id'],
        'jump_host_id': jump['id'],
        'proxy_jump': {'host': 'bastion.example.com', 'port': 22, 'username': 'hop'}})
    assert 'Password required' not in errors(emitted)
    assert 'Selected jump host not found' not in errors(emitted)
    assert calls[0]['password'] == SECRET
    assert calls[0]['proxy_jump_password'] == 'jump-secret'

    # Persistent offer with via_jump/jump_host_id carries bastion fields and saved_password=False
    # even when a direct profile also exists for the same target endpoint.
    save(app, monkeypatch, sid, profile_payload(name='DirectBox', password=SECRET))
    offers = []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, data=None, **_kw: offers.append(data))
    row = SimpleNamespace(
        session_id='s-jh', host='example.com', port=22, username='deploy',
        key_id=None, auth_type='password', tmux_session_name='t',
        display_name=None, pane_index=None, user_id=user_id,
        via_jump='bastion.example.com', jump_host_id=jump['id'])
    with app.app_context():
        socket_events._offer_persistent_session(row, 'room')
    assert offers[0]['via_jump'] == 'bastion.example.com'
    assert offers[0]['jump_host_id'] == jump['id']
    assert offers[0]['saved_password'] is False


def test_live_reconnect_refuses_jump_session_before_decrypt(app, monkeypatch):
    from app import profile_manager, ssh_manager
    from app.models import SSHSession, db
    import app.socket_events as socket_events

    user_id, sid = create_socket_user(app, 'pw_recon_jh')
    save(app, monkeypatch, sid, profile_payload(password=SECRET))
    with app.app_context():
        db.session.add(SSHSession(
            session_id='s-live-jh', user_id=user_id, host='example.com',
            port=22, username='deploy', connected=True, auth_type='password',
            via_jump='bastion.example.com', jump_host_id='jh-1'))
        db.session.commit()

    monkeypatch.setitem(ssh_manager.sessions, 's-live-jh', {
        'user_id': user_id, 'host': 'example.com', 'port': 22, 'username': 'deploy',
        'auth_type': 'password', 'connected': True,
        'via_jump': 'bastion.example.com', 'jump_host_id': 'jh-1'})
    decrypt_calls = []
    monkeypatch.setattr(profile_manager, 'saved_password',
                        lambda *a, **k: decrypt_calls.append((a, k)) or SECRET)
    _, emitted = call_socket_handler(
        app, monkeypatch, socket_events.handle_ssh_reconnect, sid,
        {'session_id': 's-live-jh'})
    assert decrypt_calls == []
    assert any(ev == 'ssh_reconnect_failed' and d.get('code') == 'password_required'
               for ev, d in emitted)


def test_delete_jump_host_cleans_profiles_and_session_jump_id_but_keeps_via_jump(app, monkeypatch):
    from app import jump_host_manager, profile_manager, ssh_manager
    from app.models import SSHSession, db
    import app.socket_events as socket_events

    user_id, sid = create_socket_user(app, 'pw_del_jh')
    with app.app_context():
        jump, _ = jump_host_manager.add_jump_host(
            user_id, 'Bastion', 'bastion.example.com', 22, 'hop', 'password')
        db.session.add(SSHSession(
            session_id='s-del-jh', user_id=user_id, host='example.com',
            port=22, username='deploy', connected=True, auth_type='password',
            via_jump='bastion.example.com', jump_host_id=jump['id']))
        db.session.commit()
    save(app, monkeypatch, sid, profile_payload(
        password=SECRET, jump_host_id=jump['id'], jump_password='jump-secret'))
    monkeypatch.setitem(ssh_manager.sessions, 's-del-jh', {
        'user_id': user_id, 'via_jump': 'bastion.example.com',
        'jump_host_id': jump['id']})

    room_emits = []
    monkeypatch.setattr(socket_events.socketio, 'emit',
                        lambda event, data=None, **kw: room_emits.append((event, data, kw)))
    call_socket_handler(
        app, monkeypatch, socket_events.handle_delete_jump_host, sid,
        {'jump_host_id': jump['id']})

    with app.app_context():
        profs = profile_manager.load_profiles(user_id)
        assert profs[0].get('jump_host_id') is None
        assert 'jump_password_enc' not in profs[0]
        assert 'password_enc' not in profs[0], 'direct, the address may be another machine'
        row = SSHSession.query.filter_by(session_id='s-del-jh').first()
        assert row.jump_host_id is None
        assert row.via_jump == 'bastion.example.com'
    assert ssh_manager.sessions['s-del-jh']['jump_host_id'] is None
    assert ssh_manager.sessions['s-del-jh']['via_jump'] == 'bastion.example.com'
    assert any(ev == 'profiles_list' and kw.get('room') == f'user_{user_id}'
               for ev, _, kw in room_emits)


def test_the_list_after_a_jump_host_is_deleted_is_the_list_every_page_loads(app, monkeypatch):
    """The broadcast had no ``tailscale_authorized``, which a page reads as "not
    authorized": every Tailscale profile lost its one-tap connect until a reload."""
    import config
    from app import jump_host_manager
    import app.socket_events as socket_events
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ENABLED', True)
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_SSHDECK_USERS', frozenset())
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_TARGETS', frozenset())
    monkeypatch.setattr(config, 'TAILSCALE_SSH_ALLOWED_REMOTE_USERS', frozenset())

    user_id, sid = create_socket_user(app, 'pw_del_jh_ts')
    with app.app_context():
        jump, _ = jump_host_manager.add_jump_host(
            user_id, 'Bastion', 'bastion.example.com', 22, 'hop', 'password')
    payload = profile_payload(auth_type='tailscale')
    payload.pop('password', None)
    save(app, monkeypatch, sid, payload)

    room_emits = []
    monkeypatch.setattr(socket_events.socketio, 'emit',
                        lambda event, data=None, **kw: room_emits.append((event, data)))
    call_socket_handler(app, monkeypatch, socket_events.handle_delete_jump_host, sid,
                        {'jump_host_id': jump['id']})
    _answer, listed = call_socket_handler(
        app, monkeypatch, socket_events.handle_list_profiles, sid, {})

    broadcast = [data for event, data in room_emits if event == 'profiles_list']
    loaded = [data for event, data in listed if event == 'profiles_list']
    assert broadcast == loaded
    assert broadcast[0]['profiles'][0]['tailscale_authorized'] is True


def test_duplicate_endpoint_picks_most_recently_updated_profile(app, monkeypatch):
    from app import profile_manager

    user_id, sid = create_socket_user(app, 'pw_dup_q2a')
    p1, _ = save(app, monkeypatch, sid, profile_payload(name='First', password='pw-old'))
    p2, _ = save(app, monkeypatch, sid, profile_payload(name='Second', password='pw-new'))
    # Explicitly order timestamps to verify updated_at wins deterministically.
    with app.app_context():
        profs = profile_manager.load_profiles(user_id)
        for p in profs:
            if p['id'] == p1['id']:
                p['updated_at'] = '2026-12-08T10:00:00+00:00'
            else:
                p['updated_at'] = '2026-12-08T11:00:00+00:00'
        profile_manager.save_profiles(user_id, profs)
        assert profile_manager.saved_password(user_id, 'example.com', 22, 'deploy') == 'pw-new'
        # Now update First later and verify First wins.
        for p in profs:
            if p['id'] == p1['id']:
                p['updated_at'] = '2026-12-08T12:00:00+00:00'
        profile_manager.save_profiles(user_id, profs)
        assert profile_manager.saved_password(user_id, 'example.com', 22, 'deploy') == 'pw-old'


@pytest.mark.parametrize('next_jump', ['other', None])
def test_another_jump_host_is_another_machine(app, monkeypatch, next_jump):
    """The same address behind another jump host, or none: the target password
    saved for the first machine is not kept for the second."""
    from app import jump_host_manager

    user_id, sid = create_socket_user(app, f'pw_moved_{next_jump}')
    with app.app_context():
        jumps = [jump_host_manager.add_jump_host(
            user_id, name, f'{name}.example.com', 22, 'hop', 'password')[0]['id']
            for name in ('first', 'other')]
    saved, _ = save(app, monkeypatch, sid, profile_payload(
        password=SECRET, jump_host_id=jumps[0], jump_password='jump-secret'))
    assert saved['has_password'] is True
    kept, _ = save(app, monkeypatch, sid, profile_payload(
        id=saved['id'], jump_host_id=jumps[0]))
    assert kept['has_password'] is True
    moved, _ = save(app, monkeypatch, sid, profile_payload(
        id=saved['id'], jump_host_id=jumps[1] if next_jump else None))
    assert moved['has_password'] is False
