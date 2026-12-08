"""Regression tests for PR-5 Finding #3: restrictive storage permissions."""
import os
import stat
import pytest

import config
from app import app_settings
from app.models import User
from app.storage_utils import atomic_write_json


@pytest.mark.skipif(os.name != 'posix', reason='POSIX mode bits only')
def test_user_data_dir_creates_0700_and_tightens_existing_0755(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    user = User(id=501, username='permuser', password_hash='x')

    old_umask = os.umask(0o022)
    try:
        created = user.get_data_dir()
        assert stat.S_IMODE(created.stat().st_mode) == 0o700

        # Pre-existing directory with overly broad 0o755 must be tightened to 0o700.
        os.chmod(created, 0o755)
        assert stat.S_IMODE(created.stat().st_mode) == 0o755
        tightened = user.get_data_dir()
        assert tightened == created
        assert stat.S_IMODE(tightened.stat().st_mode) == 0o700
    finally:
        os.umask(old_umask)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX mode bits only')
def test_atomic_write_json_enforces_0600_even_with_stale_0644_tmp(tmp_path):
    target = tmp_path / 'profiles.json'
    stale_tmp = tmp_path / 'profiles.json.tmp'
    stale_tmp.write_text('stale', encoding='utf-8')
    os.chmod(stale_tmp, 0o644)

    old_umask = os.umask(0o022)
    try:
        atomic_write_json(target, {'profiles': []})
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert not stale_tmp.exists()
    finally:
        os.umask(old_umask)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX mode bits only')
def test_app_settings_save_enforces_0600_even_with_stale_0644_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    stale_tmp = tmp_path / 'app_settings.json.tmp'
    stale_tmp.write_text('stale', encoding='utf-8')
    os.chmod(stale_tmp, 0o644)

    old_umask = os.umask(0o022)
    try:
        app_settings._save({'max_sessions': 12})
        target = tmp_path / 'app_settings.json'
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert not stale_tmp.exists()
    finally:
        os.umask(old_umask)
