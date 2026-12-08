"""Regression tests for PR-4:
- #5 PBKDF2 derived-key lru_cache and cache clear on user deletion
- #7 RATELIMIT_ENABLED parity in check_rate_limit and check_socket_rate_limit
- #9 Short-circuit 6x timeout cascade on dead/half-open SSH transport while
     preserving 4-command execution when tmux returns exit_status != 0.
"""
import socket
import paramiko
import pytest

import config
from app import auth, key_encryption, ssh_manager, user_lifecycle


class TestPBKDF2DerivedKeyCache:
    def test_derive_key_caches_hits_and_invalidates_on_secret_change(self, monkeypatch):
        key_encryption.clear_derived_key_cache()
        monkeypatch.setattr(config, 'SECRET_KEY', 'secret-alpha')

        f1 = key_encryption.get_user_fernet('42')
        info1 = key_encryption._derive_key.cache_info()
        assert info1.misses == 1
        assert info1.hits == 0

        f2 = key_encryption.get_user_fernet('42')
        info2 = key_encryption._derive_key.cache_info()
        assert info2.hits == 1
        assert info2.misses == 1

        token = f1.encrypt(b'hello-secret')
        assert f2.decrypt(token) == b'hello-secret'

        # Changing SECRET_KEY naturally misses cache and derives a distinct key.
        monkeypatch.setattr(config, 'SECRET_KEY', 'secret-beta')
        f3 = key_encryption.get_user_fernet('42')
        info3 = key_encryption._derive_key.cache_info()
        assert info3.misses == 2
        with pytest.raises(key_encryption.InvalidToken):
            f3.decrypt(token)

    def test_delete_user_account_clears_derived_key_cache(self, app, monkeypatch):
        from app.auth import register_user
        from app.models import db

        key_encryption.clear_derived_key_cache()
        with app.app_context():
            user, err = register_user('cacheclearuser', 'password123')
            assert err is None and user is not None
            key_encryption.get_user_fernet(str(user.id))
            assert key_encryption._derive_key.cache_info().currsize >= 1

            monkeypatch.setattr(
                user_lifecycle, 'revoke_user_access',
                lambda *_a, **_k: {'errors': []},
            )
            user_lifecycle.delete_user_account(user)
            assert key_encryption._derive_key.cache_info().currsize == 0


class TestRateLimitEnabledParity:
    def test_ratelimit_disabled_skips_both_http_and_socket_limiters(self, monkeypatch):
        monkeypatch.setattr(config, 'RATELIMIT_ENABLED', False)
        ip = '198.51.100.77'
        uid = 777401
        for _ in range(5):
            assert auth.check_rate_limit(ip, 'login_parity_test', '1 per minute') is False
            assert auth.check_socket_rate_limit(uid, 'ssh_parity_test', '1 per minute') is False

        # Re-enabling starts fresh (disabled calls did not consume quota).
        monkeypatch.setattr(config, 'RATELIMIT_ENABLED', True)
        assert auth.check_rate_limit(ip, 'login_parity_test', '1 per minute') is False
        assert auth.check_rate_limit(ip, 'login_parity_test', '1 per minute') is True
        assert auth.check_socket_rate_limit(uid, 'ssh_parity_test', '1 per minute') is False
        assert auth.check_socket_rate_limit(uid, 'ssh_parity_test', '1 per minute') is True


class TestTmuxTransportTimeoutCascade:
    @pytest.fixture(autouse=True)
    def _clean_sessions(self):
        with ssh_manager.sessions_lock:
            ssh_manager.sessions.clear()
        yield
        with ssh_manager.sessions_lock:
            ssh_manager.sessions.clear()

    def test_half_open_transport_timeout_aborts_open_session_view_after_1x(
            self, monkeypatch):
        open_calls = []

        class HalfOpenTransport:
            def is_active(self):
                return True

            def open_session(self, timeout=None):
                open_calls.append(timeout)
                raise socket.timeout('timed out')

        class FakeClient:
            def __init__(self, tr):
                self._tr = tr

            def get_transport(self):
                return self._tr

        tr = HalfOpenTransport()
        with ssh_manager.sessions_lock:
            ssh_manager.sessions['sess-half-open'] = {
                'host': 'h',
                'port': 22,
                'username': 'root',
                'connected': True,
                'use_tmux': True,
                'tmux_session_name': 'sshdeck_halfopen',
                'tmux_version': (3, 4),
                'tmux_bin': 'tmux',
                'client': FakeClient(tr),
                'transport_generation': 1,
                'views': {},
                'user_id': 1,
            }

        list_calls = []
        monkeypatch.setattr(
            ssh_manager, '_list_client_ttys',
            lambda sid: list_calls.append(sid) or set(),
        )
        monkeypatch.setattr(ssh_manager, 'log_warning', lambda *a, **k: None)

        ok, err = ssh_manager.open_session_view(
            'sess-half-open', 'sock-1', 80, 24, socketio_instance=None, app=None
        )
        assert ok is False
        assert 'timed out' in (err or '').lower()
        assert len(open_calls) == 1
        assert list_calls == []

    def test_dead_transport_in_options_reports_death_and_exits_early(
            self, monkeypatch):
        open_calls = []
        death_reports = []

        class DyingTransport:
            def __init__(self):
                self.active = True

            def is_active(self):
                return self.active

            def open_session(self, timeout=None):
                open_calls.append(timeout)
                self.active = False
                raise paramiko.SSHException('SSH session not active')

        class FakeClient:
            def __init__(self, tr):
                self._tr = tr

            def get_transport(self):
                return self._tr

        tr = DyingTransport()
        with ssh_manager.sessions_lock:
            ssh_manager.sessions['sess-dying'] = {
                'host': 'h',
                'port': 22,
                'username': 'root',
                'connected': True,
                'use_tmux': True,
                'tmux_session_name': 'sshdeck_dying',
                'tmux_version': (3, 4),
                'tmux_bin': 'tmux',
                'client': FakeClient(tr),
                'transport_generation': 7,
                'views': {},
                'user_id': 1,
            }

        monkeypatch.setattr(
            ssh_manager, 'report_transport_death',
            lambda sid, gen, transport, sio, app: death_reports.append((sid, gen, transport)),
        )
        monkeypatch.setattr(ssh_manager, 'log_warning', lambda *a, **k: None)

        ok, err = ssh_manager.open_session_view(
            'sess-dying', 'sock-2', 80, 24, socketio_instance=None, app=None
        )
        assert ok is False
        assert len(open_calls) == 1
        assert len(death_reports) == 1
        assert death_reports[0][0] == 'sess-dying'
        assert death_reports[0][1] == 7

    def test_tmux_nonzero_exit_on_live_transport_still_runs_all_4_options(
            self, monkeypatch):
        commands = []

        class FakeChannel:
            def settimeout(self, _t):
                pass

            def exec_command(self, cmd):
                commands.append(cmd)

            def exit_status_ready(self):
                return True

            def recv_exit_status(self):
                return 1

            def close(self):
                pass

        class LiveTransport:
            def is_active(self):
                return True

            def open_session(self, timeout=None):
                return FakeChannel()

        class FakeClient:
            def __init__(self, tr):
                self._tr = tr

            def get_transport(self):
                return self._tr

        with ssh_manager.sessions_lock:
            ssh_manager.sessions['sess-tmux-nonzero'] = {
                'host': 'h',
                'port': 22,
                'username': 'root',
                'connected': True,
                'use_tmux': True,
                'tmux_session_name': 'sshdeck_live',
                'tmux_version': (3, 4),
                'tmux_bin': 'tmux',
                'client': FakeClient(LiveTransport()),
                'transport_generation': 1,
                'views': {},
                'user_id': 1,
            }

        monkeypatch.setattr(ssh_manager, 'log_warning', lambda *a, **k: None)
        ok, err = ssh_manager.ensure_tmux_window_options('sess-tmux-nonzero')
        assert ok is False
        assert 'exited with status 1' in (err or '')
        assert len(commands) == 4
