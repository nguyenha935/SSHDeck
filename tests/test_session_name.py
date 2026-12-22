"""A session's display name, given by one page and read by all of them.

The name lived in two places: the saved row and the live transport record. A
rename wrote only the row while the snapshot preferred the record, so a session
opened or reattached with a name went back to it on every reload, and the other
open pages were never told.
"""
import pytest


@pytest.fixture
def renamed(app, monkeypatch):
    """One live session called 'Old', and the handler to rename it."""
    from flask import request
    from app import ssh_manager
    from app.auth import register_socket_session, register_user
    from app.models import SSHSession, db
    import app.socket_events as socket_events

    with app.app_context():
        user, error = register_user('renamer', 'socket-password-123')
        assert error is None
        other, error = register_user('stranger', 'socket-password-123')
        assert error is None
        db.session.add(SSHSession(
            session_id='live-1', user_id=user.id, host='h', port=22,
            username='root', connected=True, display_name='Old'))
        register_socket_session(user.id, 'sock-renamer')
        register_socket_session(other.id, 'sock-stranger')
        db.session.commit()
        user_id = user.id
    monkeypatch.setitem(ssh_manager.sessions, 'live-1', {
        'host': 'h', 'port': 22, 'username': 'root', 'connected': True,
        'user_id': user_id, 'display_name': 'Old'})
    emitted = []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, data=None, **kw: emitted.append((event, data, kw)))

    def rename(name, sid='sock-renamer'):
        with app.test_request_context('/socket.io'):
            request.sid = sid
            return socket_events.handle_save_session_name(
                {'session_id': 'live-1', 'display_name': name})

    def reload():
        with app.app_context():
            row = SSHSession.query.filter_by(session_id='live-1').first()
            return socket_events._build_session_snapshot('live-1', row)['display_name']

    return rename, reload, emitted, user_id


@pytest.mark.parametrize('name, kept', [('New', 'New'), ('  New ', 'New'), (None, None)])
def test_a_reload_shows_the_name_given_last(renamed, name, kept):
    rename, reload, _emitted, _user_id = renamed
    assert reload() == 'Old'
    assert rename(name) == {'success': True}
    assert reload() == kept


def test_the_other_pages_of_the_account_are_told(renamed):
    rename, _reload, emitted, user_id = renamed
    rename('New')
    assert emitted == [('session_renamed',
                        {'session_id': 'live-1', 'display_name': 'New'},
                        {'room': f'user_{user_id}', 'include_self': False})]


def test_somebody_elses_session_is_refused_and_unchanged(renamed):
    rename, reload, emitted, _user_id = renamed
    assert rename('Mine now', sid='sock-stranger')['success'] is False
    assert reload() == 'Old'
    assert emitted == []
