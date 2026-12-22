"""What one account may store in its JSON files is bounded.

Each file is read and rewritten whole on every change, in the one worker that
serves everybody. The bounds hold on writes: an item stored before them still
loads and can be deleted.
"""
import pytest

from app import (command_manager, command_set_manager, jump_host_manager,
                 key_manager, profile_manager, user_settings)

COMMAND = {'name': 'n', 'command': 'c', 'parameters': '', 'description': 'd',
           'os_list': ['all'], 'category': 'custom'}
PROFILE = {'name': 'box', 'host': 'box.example', 'port': 22, 'username': 'u',
           'auth_type': 'password'}
JUMP = {'name': 'j', 'host': 'j.example', 'port': 22, 'username': 'u',
        'auth_type': 'password'}
SET = {'name': 's', 'steps': [{'type': 'inline', 'command': 'ls'}]}


@pytest.fixture
def user_id(app):
    from app.auth import register_user
    user, error = register_user('keeper', 'keeper-password-1')
    assert error is None
    return user.id


def command(user_id, **changes):
    return command_manager.add_user_command(user_id, **{**COMMAND, **changes})


def profile(user_id, **changes):
    return profile_manager.upsert_profile(user_id, {**PROFILE, **changes})


def jump(user_id, **changes):
    return jump_host_manager.add_jump_host(user_id, **{**JUMP, **changes})


def command_set(user_id, **changes):
    return command_set_manager.upsert_command_set(user_id, {**SET, **changes})


@pytest.mark.parametrize('changes', [
    {'name': 'n' * 129}, {'name': ['n']},
    {'command': 'c' * 4097}, {'command': {'c': 1}},
    {'parameters': 'p' * 4097}, {'parameters': [1]},
    {'description': 'd' * 1001}, {'category': 'x' * 65},
    {'os_list': 'all'}, {'os_list': ['all'] * 17}, {'os_list': ['x' * 33]},
    {'os_list': [1]},
])
def test_a_command_outside_its_bounds_is_refused_and_nothing_is_stored(user_id, changes):
    with pytest.raises(ValueError):
        command(user_id, **changes)
    assert command_manager.load_user_commands(user_id) == []

    kept = command(user_id)
    with pytest.raises(ValueError):
        command_manager.update_user_command(
            user_id, kept['id'], **{**COMMAND, **changes})
    assert command_manager.load_user_commands(user_id) == [kept]


def test_the_command_after_the_last_place_is_refused(user_id, monkeypatch):
    monkeypatch.setattr(command_manager, 'MAX_COMMANDS', 2)
    first, _second = command(user_id), command(user_id)
    with pytest.raises(ValueError, match='At most 2 commands'):
        command(user_id)
    assert command_manager.delete_user_command(user_id, first['id'])[0] is True
    assert command(user_id)


def test_the_page_is_told_which_bound_a_command_broke(app, user_id, monkeypatch):
    import app.socket_events as socket_events
    from app.auth import register_socket_session
    from flask import request
    register_socket_session(user_id, 'command-sock')
    emitted = []
    monkeypatch.setattr(socket_events, 'emit',
                        lambda event, payload=None, **kw: emitted.append((event, payload)))
    payload = {**COMMAND, 'os': ['all'], 'command': 'c' * 4097, 'command_id': 'x'}
    expected = 'Command must be 4096 characters or fewer'
    with app.test_request_context('/socket.io'):
        request.sid = 'command-sock'
        for handler in (socket_events.handle_add_command,
                        socket_events.handle_update_command):
            assert handler(payload) == {'success': False, 'error': expected}
    assert emitted == [], 'the answer is the only word about it'


@pytest.mark.parametrize('save, module, limit, load', [
    (profile, profile_manager, 'MAX_PROFILES', profile_manager.load_profiles),
    (jump, jump_host_manager, 'MAX_JUMP_HOSTS', jump_host_manager.load_jump_hosts),
])
def test_profiles_and_jump_hosts_are_bounded(user_id, monkeypatch, save, module, limit, load):
    for key_id in ('k' * 65, ['k'], {'k': 1}):
        stored, error = save(user_id, auth_type='key', key_id=key_id)
        assert stored is None and error.startswith('SSH key id must be')
    assert load(user_id) == []

    monkeypatch.setattr(module, limit, 2)
    for _ in range(2):
        assert save(user_id)[1] is None
    before = load(user_id)
    stored, error = save(user_id)
    assert stored is None and error.startswith('At most 2 ')
    assert load(user_id) == before


def test_a_profile_past_the_maximum_can_still_be_edited(user_id, monkeypatch):
    saved, _error = profile(user_id)
    monkeypatch.setattr(profile_manager, 'MAX_PROFILES', 0)
    assert profile(user_id, id=saved['id'], name='renamed')[0]['name'] == 'renamed'


def test_command_sets_are_bounded(user_id, monkeypatch):
    stored, error = command_set(user_id, description='d' * 1001)
    assert stored is None and '1000 characters' in error
    saved, error = command_set(user_id)
    assert error is None
    monkeypatch.setattr(command_set_manager, 'MAX_COMMAND_SETS', 1)
    assert command_set(user_id, name='t')[0] is None
    assert command_set_manager.duplicate_command_set(user_id, saved['id'])[0] is None
    assert command_set(user_id, id=saved['id'], name='renamed')[1] is None
    sets, _error = command_set_manager.load_command_sets(user_id)
    assert [item['name'] for item in sets] == ['renamed']


def test_keys_are_bounded(user_id, monkeypatch, ed25519_private_key_pem):
    monkeypatch.setattr(key_manager, 'MAX_KEYS', 1)
    assert key_manager.save_key(user_id, 'n' * 129, ed25519_private_key_pem)[0] is None
    assert key_manager.save_key(user_id, 'a', ed25519_private_key_pem)[1] is None
    assert key_manager.save_key(user_id, 'b', ed25519_private_key_pem) == (
        None, 'At most 1 keys can be saved')
    assert [key['name'] for key in key_manager.load_keys(user_id)] == ['a']


def test_notes_are_bounded(app, user_id, monkeypatch):
    import app.socket_events as socket_events
    from app.auth import register_socket_session
    from flask import request
    register_socket_session(user_id, 'note-sock')
    monkeypatch.setattr(user_settings, 'MAX_SERVER_NOTES', 1)
    monkeypatch.setattr(socket_events, 'emit', lambda *a, **k: None)

    def save(**payload):
        with app.test_request_context('/socket.io'):
            request.sid = 'note-sock'
            return socket_events.handle_save_notepad(payload)

    def per_server(target, text='t'):
        return save(text=text, mode='per_server', target_id=target)

    assert save(text='kept')['applied'] is True
    assert save(text=['not', 'text']) == {'error': 'Notepad content must be text'}
    assert 'error' in save(text='x' * 100001)
    assert user_settings.get_notepad(user_id)[0] == 'kept'

    assert 'error' in per_server('h' * 256)
    assert 'error' in per_server(['h'])
    assert per_server('one')['applied'] is True
    assert per_server('two') == {'error': 'At most 1 per-server notes can be saved'}
    # A server that already has its note keeps writing to it.
    assert per_server('one', 'u')['applied'] is True
    assert list(user_settings.get_user_settings(user_id)['server_notepads']) == ['one']
