"""Tests for SFTP path sanitization."""

import pytest


class TestSanitizePath:
    """Tests for the sanitize_path function."""

    def test_normal_path(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('/home/user/file.txt') == '/home/user/file.txt'

    def test_empty_path(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('') == '.'
        assert sanitize_path('   ') == '.'

    def test_null_byte_blocked(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('/home/user\x00/file') is None

    def test_path_traversal_blocked(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('../../etc/passwd') is None
        assert sanitize_path('../secret') is None

    def test_relative_path(self):
        from app.sftp_handler import sanitize_path
        result = sanitize_path('documents/report.txt')
        assert result == 'documents/report.txt'

    def test_dot_path(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('.') == '.'

    def test_none_path(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path(None) == '.'

    def test_absolute_path_allowed(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('/var/log/syslog') == '/var/log/syslog'

    def test_normalized_double_slashes(self):
        from app.sftp_handler import sanitize_path
        result = sanitize_path('/home//user///file.txt')
        assert '//' not in result

    def test_trailing_slash_normalized(self):
        from app.sftp_handler import sanitize_path
        result = sanitize_path('/home/user/')
        assert result == '/home/user'

    def test_relative_escape_blocked(self):
        # A relative path that escapes upward keeps a '..' after normalization
        # and must be blocked.
        from app.sftp_handler import sanitize_path
        assert sanitize_path('foo/../../etc') is None

    def test_embedded_dotdot_filename_is_a_name(self):
        # RESTATED 2026-10-02. This pinned the opposite -- "any surviving '..'
        # substring is rejected, even inside a filename" -- and that strictness
        # was a defect, not a safeguard: file..txt or v1..2 could not be
        # listed into, renamed, deleted or downloaded. Traversal is '..' as a
        # path component, which test_relative_escape_blocked still pins
        # (tests/test_files_browser_server.py has both sides).
        from app.sftp_handler import sanitize_path
        assert sanitize_path('file..txt') == 'file..txt'

    def test_current_dir_segment_collapsed(self):
        from app.sftp_handler import sanitize_path
        assert sanitize_path('a/./b') == 'a/b'

    def test_absolute_dotdot_is_collapsed_and_allowed(self):
        # Documented design (docstring): absolute paths are allowed. normpath
        # collapses '..' against the root, so no traversal token survives.
        from app.sftp_handler import sanitize_path
        assert sanitize_path('/home/../etc') == '/etc'
        assert sanitize_path('/a/b/../../../../etc') == '/etc'

    def test_backslash_treated_as_literal_posix(self):
        # Regression lock for the posixpath fix: a backslash is a normal
        # filename character on remote (POSIX) servers, NOT a separator.
        # os.path on Windows would have split/converted this incorrectly.
        from app.sftp_handler import sanitize_path
        assert sanitize_path('folder\\file.txt') == 'folder\\file.txt'


class TestListingErrors:
    """RESTATED: a name that is not UTF-8 used to raise here and send the whole
    listing through exec. The SFTP client now carries such names itself --
    tests/test_file_writes.py lists, renames and deletes them on a real server
    -- so what is left to pin is that a listing never leaves SFTP."""

    def test_an_error_is_reported_and_not_rerouted(self, monkeypatch):
        from app import sftp_handler, exec_fs

        def raise_oserror(*args, **kwargs):
            raise OSError('No such file')

        called = []
        monkeypatch.setattr(sftp_handler, 'sftp_session', raise_oserror)
        monkeypatch.setattr(exec_fs, 'list_directory',
                            lambda sid, path: called.append(path) or (None, 'x'))
        files, error = sftp_handler.list_directory('sid', '/srv')
        assert files is None
        assert error == 'No such file'
        assert called == []
