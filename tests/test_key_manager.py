"""Tests for SSH private-key validation and encrypted storage."""

from pathlib import Path

import pytest


def create_user(app, username='key-user'):
    from app.models import User, db

    with app.app_context():
        user = User(username=username, password_hash='not-used-in-this-test')
        db.session.add(user)
        db.session.commit()
        return user.id


@pytest.mark.parametrize(
    ('fixture_name', 'expected'),
    [
        ('rsa_private_key_pem', 'RSA'),
        ('ed25519_private_key_pem', 'Ed25519'),
        ('ecdsa_private_key_pem', 'ECDSA'),
    ],
)
def test_detects_real_supported_key_types(
        request, fixture_name, expected):
    from app.key_manager import detect_key_type

    key_content = request.getfixturevalue(fixture_name)
    assert detect_key_type(key_content) == expected


def test_dsa_is_not_reported_as_supported(dsa_private_key_pem):
    from app.key_manager import detect_key_type

    assert detect_key_type(dsa_private_key_pem) is None


@pytest.mark.parametrize(
    'content',
    [
        'not a key at all',
        '',
        '   ',
        (
            '-----BEGIN RSA PRIVATE KEY-----\n'
            'invalid\n'
            '-----END RSA PRIVATE KEY-----'
        ),
        (
            '-----BEGIN OPENSSH PRIVATE KEY-----\n'
            'invalid\n'
            '-----END OPENSSH PRIVATE KEY-----'
        ),
    ],
)
def test_malformed_or_empty_content_is_not_detected(content):
    from app.key_manager import detect_key_type

    assert detect_key_type(content) is None


@pytest.mark.parametrize(
    ('fixture_name', 'expected_type'),
    [
        ('rsa_private_key_pem', 'RSA'),
        ('ed25519_private_key_pem', 'Ed25519'),
        ('ecdsa_private_key_pem', 'ECDSA'),
    ],
)
def test_save_key_validates_encrypts_and_records_supported_key(
        app, request, fixture_name, expected_type):
    from app import key_encryption, key_manager

    user_id = create_user(app, username=f'user-{expected_type.lower()}')
    key_content = request.getfixturevalue(fixture_name)

    with app.app_context():
        key_meta, error = key_manager.save_key(
            user_id,
            f'{expected_type} test key',
            key_content,
        )

        assert error is None
        assert key_meta['key_type'] == expected_type
        key_path = Path(key_manager.get_key_path(user_id, key_meta['id']))
        raw = key_path.read_bytes()
        assert key_encryption.is_encrypted(raw) is True
        assert key_content.encode('utf-8') not in raw
        loaded_content, load_error = key_manager.read_key_content(
            user_id,
            key_meta['id'],
        )
        assert load_error is None
        assert loaded_content == key_content


def test_load_key_summaries_marks_missing_key_file_unusable(
        app, rsa_private_key_pem):
    from app import key_manager

    user_id = create_user(app, username='key-summary-user')

    with app.app_context():
        key_meta, error = key_manager.save_key(
            user_id,
            'summary key',
            rsa_private_key_pem,
        )
        assert error is None
        assert key_manager.load_key_summaries(user_id)[0]['usable'] is True

        Path(key_manager.get_key_path(user_id, key_meta['id'])).unlink()

        summaries = key_manager.load_key_summaries(user_id)
        assert summaries[0]['id'] == key_meta['id']
        assert summaries[0]['usable'] is False
        assert 'usable' not in key_manager.load_keys(user_id)[0]


def test_listing_keys_parses_each_one_only_once(
        app, ed25519_private_key_pem, monkeypatch):
    """Parsing stops the whole server: 0.2 s for an RSA key of 4096 bits, 3 s at
    8192 (measured on the host), and the page lists its keys on every load."""
    from app import key_encryption, key_manager

    user_id = create_user(app, username='key-parse-user')
    original = key_manager.identify_private_key
    parsed = []
    monkeypatch.setattr(key_manager, 'identify_private_key',
                        lambda content: parsed.append(1) or original(content))
    with app.app_context():
        for name in ('a', 'b', 'c'):
            assert key_manager.save_key(user_id, name, ed25519_private_key_pem)[1] is None
        assert len(parsed) == 3

        def usable():
            return [key['usable'] for key in key_manager.load_key_summaries(user_id)]

        assert usable() == usable() == [True] * 3
        assert len(parsed) == 3

        # Keys stored before this was recorded: once more, then never again.
        old = key_manager.load_keys(user_id)
        for key in old:
            del key['verified']
        key_manager.save_keys(user_id, old)
        assert usable() == usable() == [True] * 3
        assert len(parsed) == 6

        # What cannot be read must not be offered, however often it was parsed.
        path = Path(key_manager.get_key_path(user_id, old[0]['id']))
        path.write_bytes(key_encryption.Fernet(
            key_encryption.Fernet.generate_key()).encrypt(b'under another SECRET_KEY'))
        assert usable() == [False, True, True]
        assert len(parsed) == 6


def test_a_secret_key_change_marks_every_stored_key_unusable(
        app, ed25519_private_key_pem, monkeypatch):
    from app import key_encryption, key_manager

    user_id = create_user(app, username='key-secret-user')
    with app.app_context():
        assert key_manager.save_key(user_id, 'k', ed25519_private_key_pem)[1] is None
        monkeypatch.setattr(key_encryption.config, 'SECRET_KEY', 'another-secret-key')
        assert [key['usable'] for key in key_manager.load_key_summaries(user_id)] == [False]


def test_a_key_too_large_to_check_is_refused_unparsed(app, monkeypatch):
    from app import key_manager

    user_id = create_user(app, username='key-size-user')

    def parsed(content):
        raise AssertionError('an oversized key was parsed')

    monkeypatch.setattr(key_manager, 'identify_private_key', parsed)
    with app.app_context():
        key, error = key_manager.save_key(user_id, 'big', 'x' * (8 * 1024 + 1))
        assert key is None and error == 'Key content must be 8192 characters or fewer'
        assert key_manager.load_keys(user_id) == []


def test_load_key_summaries_derives_user_key_once(
        app, rsa_private_key_pem, monkeypatch):
    from app import key_encryption, key_manager

    user_id = create_user(app, username='key-summary-derivation-user')

    with app.app_context():
        for name in ('first key', 'second key'):
            _, error = key_manager.save_key(user_id, name, rsa_private_key_pem)
            assert error is None

        original = key_encryption.get_user_fernet
        calls = []

        def counting_get_user_fernet(value):
            calls.append(value)
            return original(value)

        monkeypatch.setattr(
            key_encryption,
            'get_user_fernet',
            counting_get_user_fernet,
        )

        summaries = key_manager.load_key_summaries(user_id)

        assert [summary['usable'] for summary in summaries] == [True, True]
        assert calls == [str(user_id)]


@pytest.mark.parametrize(
    ('fixture_name', 'expected_error'),
    [
        (
            'dsa_private_key_pem',
            'DSA private keys are not supported; use Ed25519, ECDSA, or RSA',
        ),
        (
            'encrypted_rsa_private_key_pem',
            'Passphrase-encrypted private keys are not supported',
        ),
    ],
)
def test_save_key_rejects_unsupported_key_without_writing(
        app, request, fixture_name, expected_error):
    from app import key_manager

    user_id = create_user(app, username=f'rejected-{fixture_name}')
    key_content = request.getfixturevalue(fixture_name)

    with app.app_context():
        keys_dir = key_manager.get_user_keys_dir(user_id)
        before = set(keys_dir.iterdir())

        key_meta, error = key_manager.save_key(
            user_id,
            'rejected key',
            key_content,
        )

        assert key_meta is None
        assert error == expected_error
        assert set(keys_dir.iterdir()) == before
        assert key_manager.load_keys(user_id) == []


def test_save_key_rejects_malformed_pem_without_writing(app):
    from app import key_manager

    user_id = create_user(app, username='malformed-key-user')
    key_content = (
        '-----BEGIN RSA PRIVATE KEY-----\n'
        'private-material-marker\n'
        '-----END RSA PRIVATE KEY-----'
    )

    with app.app_context():
        keys_dir = key_manager.get_user_keys_dir(user_id)
        before = set(keys_dir.iterdir())

        key_meta, error = key_manager.save_key(
            user_id,
            'malformed key',
            key_content,
        )

        assert key_meta is None
        assert error == 'Unsupported or invalid private key format'
        assert 'private-material-marker' not in error
        assert set(keys_dir.iterdir()) == before
        assert key_manager.load_keys(user_id) == []
