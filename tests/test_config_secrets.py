"""Which SECRET_KEY the server starts with."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load(key, tmp_path):
    return subprocess.run(
        [sys.executable, '-c', 'import config; print(len(config.SECRET_KEY))'],
        cwd=ROOT, capture_output=True, text=True,
        env={'PATH': os.environ['PATH'], 'PYTHONIOENCODING': 'utf-8',
             'DATA_DIR': str(tmp_path), 'DEBUG': 'False', 'SECRET_KEY': key})


@pytest.mark.parametrize('key', [
    '', '   ', '<your-secret-key>', '<YOUR-SECRET-KEY>', ' Changeme ', 'secret', 'YOUR-SECRET-KEY'])
def test_a_placeholder_is_no_key(tmp_path, key):
    result = load(key, tmp_path)
    assert result.returncode != 0
    assert 'SECRET_KEY environment variable is required' in result.stderr


def test_a_short_key_starts_with_a_warning(tmp_path):
    # Refusing it would lock a running installation out of its stored SSH keys.
    result = load('short-but-in-use', tmp_path)
    assert result.returncode == 0 and 'shorter than 32 characters' in result.stdout
    result = load('0123456789abcdef' * 4, tmp_path)
    assert result.returncode == 0 and 'shorter' not in result.stdout
