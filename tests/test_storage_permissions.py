"""Regression tests for PR-5 Finding #3: restrictive storage permissions."""
import os
import re
import stat
from pathlib import Path

import pytest

import config
from app import app_settings
from app.models import User
from app.storage_utils import atomic_write_json

ROOT = Path(__file__).resolve().parent.parent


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


@pytest.mark.skipif(os.name != 'posix', reason='POSIX mode bits only')
def test_starting_the_app_makes_an_existing_data_folder_private(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    os.chmod(tmp_path, 0o755)
    importlib.reload(config)
    from app import create_app
    from app.models import db
    app = create_app()
    with app.app_context():
        db.engine.dispose()
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_the_container_writes_only_private_files():
    """And still starts on a data folder it does not own."""
    script = (ROOT / 'entrypoint.sh').read_text(encoding='utf-8')
    assert script.index('umask 077') < script.index('mkdir')
    assert re.search(r'chmod 700 /app/data 2>/dev/null \\\n\s+\|\| echo', script)
