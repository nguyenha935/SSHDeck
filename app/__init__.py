from flask import (Flask, g, render_template, request, redirect, url_for, flash, jsonify,
                   make_response, session, send_from_directory)
from flask_socketio import SocketIO
from flask_login import login_user, logout_user, login_required, current_user
from flask_wtf.csrf import CSRFProtect, generate_csrf
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from engineio import payload as engineio_payload
import config
import os
import secrets
import socket
from datetime import timezone
from .models import db, release_db_connection, User
from .auth import (login_manager, init_auth, authenticate_user, register_user,
                   check_login_name_limit, check_rate_limit, check_socket_rate_limit,
                   password_exceeds_bcrypt_limit, username_is_reserved,
                   BROWSER_ID_COOKIE, BROWSER_ID_MAX_AGE, is_valid_browser_id)
from urllib.parse import parse_qs
from .audit_logger import (log_rate_limit_exceeded, log_info, log_warning, log_error,
                              log_login_attempt, log_logout, log_registration, log_password_change,
                              log_file_upload)
from .user_settings import VALID_THEMES, get_user_settings
from . import app_settings
from .app_settings import is_registration_enabled
from .page_queue import count_page_queues
from . import sftp_handler
from .tailscale_ssh import user_can_use_tailscale_ssh
from . import user_tailscale
from .version import COPYRIGHT_NOTICE, notice_payload

socketio = SocketIO()
csrf = CSRFProtect()


class _UnauthPollingPayloadTooLarge(Exception):
    """Raised when an unauthenticated /socket.io/ polling stream exceeds its cap."""


class _BoundedWsgiInput:
    """WSGI input wrapper enforcing a hard byte cap on unauthenticated streams."""

    def __init__(self, stream, max_bytes):
        self._stream = stream
        self._max_bytes = int(max_bytes)
        self._read = 0

    def _consume(self, data):
        self._read += len(data)
        if self._read > self._max_bytes:
            raise _UnauthPollingPayloadTooLarge()
        return data

    def read(self, size=-1):
        remaining = self._max_bytes - self._read + 1
        if size is None or size < 0 or size > remaining:
            to_read = remaining
        else:
            to_read = size
        return self._consume(self._stream.read(to_read))

    def readline(self, size=-1):
        remaining = self._max_bytes - self._read + 1
        if size is None or size < 0 or size > remaining:
            to_read = remaining
        else:
            to_read = size
        return self._consume(self._stream.readline(to_read))

    def readlines(self, hint=-1):
        lines = []
        while True:
            line = self.readline()
            if not line:
                break
            lines.append(line)
        return lines

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line


# What the kernel may hold for one page. Its own choice grows to megabytes, and
# a page on a slow link then looks as if it took nothing for half a minute
# (ssh_manager.OutputBrake).
WEBSOCKET_SEND_BUFFER = 256 * 1024


class SocketPollingSizeGuard:
    """WSGI guard placed outside _SocketIOMiddleware and inside outer ProxyFix.

    Rejects unauthenticated POST /socket.io/ polling requests above
    ``max_unauth_bytes`` (default 64 KiB) with HTTP 413 without reading the
    body when Content-Length exceeds the cap, and aborts chunked/dishonest
    streams at byte ``max_unauth_bytes + 1``.

    A WebSocket is asked who it is at the handshake, ``signed_in(environ)``,
    and refused with 401 otherwise: every frame on it is decoded under the
    signed-in limit (SOCKETIO_MAX_HTTP_BUFFER_SIZE) from the first one, before
    any connect packet has said who sent it. The page itself starts on polling,
    so one whose sign-in lapsed still gets its `unauthenticated` answer there.
    """

    def __init__(self, wsgi_app, max_unauth_bytes=65536, url_prefix='',
                 signed_in=lambda environ: False):
        self.wsgi_app = wsgi_app
        self.max_unauth_bytes = int(max_unauth_bytes)
        self.signed_in = signed_in
        prefix = (url_prefix or '').rstrip('/')
        # Engine.IO answers everything below its path, not that path alone.
        self._targets = ('/socket.io/', f'{prefix}/socket.io/')

    @staticmethod
    def _reject(start_response, status, body):
        start_response(status, [
            ('Content-Type', 'application/json'),
            ('Content-Length', str(len(body))),
        ])
        return [body]

    def _reject_413(self, start_response):
        return self._reject(start_response, '413 Payload Too Large',
                            b'{"error":"Payload too large"}')

    def __call__(self, environ, start_response):
        method = (environ.get('REQUEST_METHOD') or '').upper()
        path = environ.get('PATH_INFO') or ''
        if not f'{path}/'.startswith(self._targets):
            return self.wsgi_app(environ, start_response)
        if (environ.get('HTTP_UPGRADE') or '').lower() == 'websocket':
            if not self.signed_in(environ):
                return self._reject(start_response, '401 Unauthorized',
                                    b'{"error":"Sign in first"}')
            if 'gunicorn.socket' in environ:
                environ['gunicorn.socket'].setsockopt(
                    socket.SOL_SOCKET, socket.SO_SNDBUF, WEBSOCKET_SEND_BUFFER)
        if method == 'POST':
            from .socket_events import is_authenticated_eio_sid
            qs = parse_qs(environ.get('QUERY_STRING') or '', keep_blank_values=False)
            sids = qs.get('sid') or []
            eio_sid = sids[0] if len(sids) == 1 else None
            if not is_authenticated_eio_sid(eio_sid):
                raw_cl = (environ.get('CONTENT_LENGTH') or '').strip()
                if raw_cl:
                    try:
                        cl = int(raw_cl)
                    except ValueError:
                        return self._reject_413(start_response)
                    if cl < 0 or cl > self.max_unauth_bytes:
                        return self._reject_413(start_response)
                stream = environ.get('wsgi.input')
                if stream is not None:
                    environ = dict(environ)
                    environ['wsgi.input'] = _BoundedWsgiInput(
                        stream, self.max_unauth_bytes)
                try:
                    return self.wsgi_app(environ, start_response)
                except _UnauthPollingPayloadTooLarge:
                    return self._reject_413(start_response)
        return self.wsgi_app(environ, start_response)


class SecureCookiesOverHttps:
    """SESSION_COOKIE_SECURE=auto: a cookie set over HTTPS is marked Secure, one
    set over plain HTTP is not, so one server can be used both ways."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        if environ.get('wsgi.url_scheme') != 'https':
            return self.wsgi_app(environ, start_response)

        def start_secure(status, headers, exc_info=None):
            return start_response(status, [
                (name, f'{value}; Secure')
                if name.lower() == 'set-cookie' and '; secure' not in value.lower()
                else (name, value) for name, value in headers], exc_info)

        return self.wsgi_app(environ, start_secure)


def _safe_upload_error(error):
    """Filter SFTP upload errors so internal paths/tracebacks never leak."""
    text = str(error or '').strip()
    lower = text.lower()
    # Both name the file alone, never its folder.
    if lower.endswith(' already exists'):
        return text, 409
    if lower.endswith(' is a folder'):
        return text, 400
    if 'invalid remote path' in lower:
        return 'Invalid remote path', 400
    if 'file too large' in lower:
        max_mb = config.MAX_UPLOAD_SIZE // (1024 * 1024)
        return f'File too large. Maximum: {max_mb}MB', 413
    if 'permission denied' in lower:
        return 'Permission denied', 403
    if 'not found' in lower or 'no such file' in lower:
        return 'Remote directory not found', 400
    return 'Upload failed', 500

def get_client_ip():
    """
    Get the real client IP address.

    SECURITY: When behind a reverse proxy (e.g., Traefik, nginx), the real
    client IP is in X-Forwarded-For header. ProxyFix middleware handles this
    when TRUSTED_PROXIES is configured.

    Returns the IP address that should be used for rate limiting.
    """
    return request.remote_addr or 'unknown'

def create_app():
    base_dir = os.path.dirname(os.path.dirname(__file__))
    template_dir = os.path.join(base_dir, 'templates')
    static_dir = os.path.join(base_dir, 'static')
    app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)
    app.config.from_object(config)

    url_prefix = getattr(config, 'APPLICATION_ROOT', '')
    if url_prefix:
        app.config['SESSION_COOKIE_PATH'] = url_prefix
        app.config['REMEMBER_COOKIE_PATH'] = url_prefix

    # The reader's language, for the <script> tag that carries their strings.
    #
    # i18n keeps the choice in localStorage (it is a per-browser preference and
    # the login page has no user yet), and ALSO in a `lang` cookie -- which is
    # the only copy the server can see while it renders. Without it the page
    # would have to load all six locales again, or paint English and swap after
    # the fetch. An unknown or absent cookie means English, which is the
    # fallback every other language sits on anyway.
    SUPPORTED_LANGS = ('en', 'vi', 'de', 'fr', 'es', 'zh')

    def reader_language():
        lang = request.cookies.get('lang')
        return lang if lang in SUPPORTED_LANGS else 'en'

    # The same trick for the theme. /login and /register have no user yet, so
    # they used to render `glass` whatever the reader had chosen -- the one
    # place the product looked like a different product. header-menus.js writes
    # this cookie whenever a theme is picked, and index.html re-writes it from
    # the saved setting, so a new browser learns it on the first app load.
    def reader_theme():
        theme = request.cookies.get('theme')
        return theme if theme in VALID_THEMES else 'glass'

    @app.context_processor
    def inject_url_prefix():
        return {
            'url_prefix': url_prefix,
            'registration_enabled': is_registration_enabled(),
            'tmux_enabled': config.TMUX_ENABLED,
            'tmux_default': config.TMUX_DEFAULT,
            'own_tailscale_offered': user_tailscale.available(),
            'own_tailscale_signed_in': (
                current_user.is_authenticated
                and user_tailscale.is_signed_in(current_user.id)),
            'tailscale_ssh_allowed': user_can_use_tailscale_ssh(current_user),
            # Every rendered page can show the licence notice without each
            # route having to remember to pass it.
            'notice': notice_payload(),
        }

    trusted_proxies = int(os.environ.get('TRUSTED_PROXIES', '0'))

    if not config.DEBUG:
        if not os.environ.get('SECRET_KEY'):
            log_error("CRITICAL: SECRET_KEY not set in environment variables! "
                      "Using auto-generated SECRET_KEY will break sessions after restart. "
                      "Set SECRET_KEY environment variable for production deployment!")

        if config.CORS_ORIGINS == '*' and not os.environ.get('ALLOW_CORS_WILDCARD', '').lower() == 'true':
            log_warning("CORS_ORIGINS set to wildcard (*) in production mode! "
                        "This allows any domain to access your API - significant security risk. "
                        "Set CORS_ORIGINS to specific allowed origins.")

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        config.DATA_DIR.chmod(0o700)
    except OSError as exc:
        log_warning("Could not make the data folder private", error=str(exc))
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{config.DATA_DIR / "app.db"}'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    init_auth(app)

    # MAX_CONTENT_LENGTH is the only bound on a request body: Werkzeug 3.1.9
    # stopped capping urlencoded forms at max_form_memory_size
    # (pallets/werkzeug#3251). MEASURED 2026-10-09 without it: a 64 MB
    # POST /login, before any login, was read whole (+129 MB RSS) where
    # 3.1.8 answered 413 unread. The signed-in file upload alone gets its
    # own cap. The hook is registered BEFORE CSRFProtect's, which reads the
    # form -- the whole body -- ahead of every view.
    app.config['MAX_CONTENT_LENGTH'] = config.MAX_REQUEST_SIZE

    def _ensure_browser_id():
        existing = request.cookies.get(BROWSER_ID_COOKIE)
        if is_valid_browser_id(existing):
            g.sshdeck_browser_id = existing
            return existing
        minted = secrets.token_hex(16)
        g.sshdeck_browser_id = minted
        g.sshdeck_set_browser_id = True
        return minted

    @app.before_request
    def raise_the_upload_limit():
        if request.endpoint == 'api_upload' and current_user.is_authenticated:
            # The body is the file plus its form fields and their boundaries.
            # The view checks the file itself against MAX_UPLOAD_SIZE.
            request.max_content_length = config.MAX_UPLOAD_SIZE + 64 * 1024

    @app.before_request
    def ensure_browser_identity_cookie():
        if (request.endpoint not in ('logout', 'static')
                and current_user.is_authenticated):
            _ensure_browser_id()
        # The body is read next, at the pace of whoever sends it. Fifteen
        # uploads that stopped half way held the whole pool.
        release_db_connection()

    @app.errorhandler(413)
    def request_too_large(error):
        # The upload page reads JSON; every other route keeps Werkzeug's page.
        if request.endpoint == 'api_upload':
            max_mb = config.MAX_UPLOAD_SIZE // (1024 * 1024)
            return jsonify({'error': f'File too large. Maximum: {max_mb}MB'}), 413
        return error

    csrf.init_app(app)

    with app.app_context():
        db.create_all()
        from .models import (ensure_user_columns, ensure_ssh_session_columns,
                             ensure_socket_session_columns,
                             ensure_worker_claim_columns)
        ensure_user_columns()
        ensure_ssh_session_columns()
        ensure_socket_session_columns()
        ensure_worker_claim_columns()
        # S2 rev6/rev7: the single-worker guard is acquired BEFORE any
        # socket-session cleanup, and raises WorkerGuardError if it cannot be
        # held or even evaluated -- startup then fails loudly instead of serving
        # with a process-local registry it cannot vouch for. Reconciliation runs
        # only behind the held guard and removes only stale/NULL boot-id rows; it
        # is never a blanket clear. The shutdown hook is installed LAST, only
        # after a successful acquire + reconcile, and is a PROCESS-EXIT (atexit)
        # hook -- never a request-lifecycle callback.
        from .worker_guard import (acquire_guard, reconcile_socket_sessions,
                                   reconcile_ssh_sessions, install_shutdown_hook)
        acquire_guard()
        reconcile_socket_sessions()
        reconcile_ssh_sessions()
        install_shutdown_hook(app)
        from .user_lifecycle import split_known_hosts
        split_known_hosts()
        from .auth import sync_admin_users
        sync_admin_users()
        app_settings.apply_saved()
    cors_origins = config.CORS_ORIGINS
    if isinstance(cors_origins, str):
        cors_origins = [origin.strip() for origin in cors_origins.split(',') if origin.strip()]
    if cors_origins == ['*']:
        cors_origins = '*'

    # A polling payload above this count is discarded WHOLE, with a 200 back
    # to the client, so the ceiling has to clear a page's startup burst. See
    # config.SOCKETIO_MAX_DECODE_PACKETS for the measurement.
    engineio_payload.Payload.max_decode_packets = config.SOCKETIO_MAX_DECODE_PACKETS

    socketio.init_app(
        app,
        cors_allowed_origins=cors_origins,
        async_mode=config.SOCKETIO_ASYNC_MODE,
        ping_timeout=config.SOCKETIO_PING_TIMEOUT,
        ping_interval=config.SOCKETIO_PING_INTERVAL,
        max_http_buffer_size=config.SOCKETIO_MAX_HTTP_BUFFER_SIZE,
        logger=False,
        engineio_logger=False
    )
    count_page_queues(socketio)

    def signed_in(environ):
        """Whether the session or remember cookie of this request names a user,
        by the same rules as every page."""
        with app.request_context(environ):
            return current_user.is_authenticated

    # WSGI chain (inner -> outer):
    # Flask app -> _SocketIOMiddleware -> SocketPollingSizeGuard
    # (-> SecureCookiesOverHttps) -> outer ProxyFix.
    app.wsgi_app = SocketPollingSizeGuard(
        app.wsgi_app,
        max_unauth_bytes=config.SOCKETIO_UNAUTH_MAX_BODY,
        url_prefix=url_prefix,
        signed_in=signed_in,
    )
    if config.SESSION_COOKIE_AUTO_SECURE:
        app.wsgi_app = SecureCookiesOverHttps(app.wsgi_app)
    if trusted_proxies > 0:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=trusted_proxies,
            x_proto=trusted_proxies,
            x_host=trusted_proxies,
            x_prefix=trusted_proxies,
        )
        log_info("ProxyFix enabled")

    @app.after_request
    def add_security_headers(response):
        """Add comprehensive security headers to all responses."""
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            # blob: is a picture previewed from a remote host.
            "img-src 'self' data: blob:; "
            "font-src 'self' data:; "
            "media-src 'self' data:; "
            # 'self' does not cover the page's own socket in older Safari.
            f"connect-src 'self' ws://{request.host} wss://{request.host}; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "form-action 'self'; "
            "frame-ancestors 'none';"
        )

        response.headers['X-Frame-Options'] = 'DENY'

        response.headers['X-Content-Type-Options'] = 'nosniff'

        response.headers['X-XSS-Protection'] = '1; mode=block'

        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'

        response.headers['Permissions-Policy'] = 'geolocation=(), microphone=(), camera=()'

        # The copyright notice and the address of the source, on every
        # response. It costs one header and makes both visible to anyone who
        # can reach the deployment at all, without an account or a page load.
        response.headers['X-SSHDeck-Notice'] = COPYRIGHT_NOTICE

        if not config.DEBUG:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'

        cookie_path = url_prefix or '/'
        if getattr(g, 'sshdeck_clear_browser_id', False):
            response.delete_cookie(
                BROWSER_ID_COOKIE,
                path=cookie_path,
                httponly=True,
                samesite='Lax',
                secure=config.SESSION_COOKIE_SECURE,
            )
        elif getattr(g, 'sshdeck_set_browser_id', False) and getattr(g, 'sshdeck_browser_id', None):
            response.set_cookie(
                BROWSER_ID_COOKIE,
                g.sshdeck_browser_id,
                max_age=BROWSER_ID_MAX_AGE,
                httponly=True,
                samesite='Lax',
                secure=config.SESSION_COOKIE_SECURE,
                path=cookie_path,
            )

        return response

    @app.after_request
    def add_no_cache_for_html(response):
        """D2b (Phase 0 live diagnostic, owner-approved):
        HTML pages must never be served from a browser cache.

        Measured live before this fix: '/', '/login' and every template route
        returned NO Cache-Control / Expires / Last-Modified (only 'vary:
        Cookie'). JS/CSS are cache-busted by their '?v=' pins, but a cached
        index.html keeps referencing the OLD pinned assets indefinitely after
        a deploy — which is exactly how a user keeps seeing the previous
        build's behaviour while the server is already running the fix. No pin
        raise can cure a cached HTML document; only a no-cache policy on the
        HTML itself can.

        Scoped to text/html responses ONLY: the '?v='-pinned static assets keep
        their existing cacheable policy, so the bust stays the one mechanism
        that governs them. This hook adds headers; it never removes or rewrites
        anything the security hook above set.
        """
        content_type = response.headers.get('Content-Type', '')
        if content_type.startswith('text/html'):
            response.headers['Cache-Control'] = (
                'no-cache, no-store, must-revalidate')
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
        return response

    from . import socket_events, command_manager, downloads

    def setup_background_tasks():
        """Setup background tasks like session cleanup."""
        import threading
        from .auth import cleanup_inactive_socket_sessions
        from .ssh_manager import cleanup_idle_sessions
        from .worker_guard import heartbeat, release_guard, HEARTBEAT_INTERVAL_SECONDS

        def db_cleanup_task():
            while True:
                import time
                time.sleep(1800)
                try:
                    with app.app_context():
                        deleted = cleanup_inactive_socket_sessions(timeout_minutes=30)
                        if deleted > 0:
                            log_info(f"Cleaned up {deleted} inactive sessions")
                except Exception as e:
                    log_error(f"Session cleanup error", error=str(e))

        def ssh_cleanup_task():
            while True:
                import time
                time.sleep(60)
                try:
                    cleanup_idle_sessions()
                except Exception as e:
                    log_error(f"SSH cleanup error", error=str(e))
                try:
                    user_tailscale.stop_unused()
                except Exception as e:
                    log_error("Tailscale cleanup error", error=str(e))

        def guard_heartbeat_task():
            """Keep the single-worker claim live while this worker serves.

            Before this was wired, heartbeat_at froze at boot and the claim went
            stale after five minutes of healthy operation -- which is also why a
            fast crash-restart could not tell a live holder from a dead one.
            heartbeat() is fork-aware and refuses to refresh from a fork of the
            holder, so preloading cannot quietly keep a stolen claim warm.
            """
            import time
            while True:
                time.sleep(HEARTBEAT_INTERVAL_SECONDS)
                try:
                    with app.app_context():
                        heartbeat()
                except Exception as e:
                    log_warning("Guard heartbeat failed", error=str(e))

        cleanup_thread = threading.Thread(target=db_cleanup_task, daemon=True)
        cleanup_thread.start()
        ssh_cleanup_thread = threading.Thread(target=ssh_cleanup_task, daemon=True)
        ssh_cleanup_thread.start()
        heartbeat_thread = threading.Thread(target=guard_heartbeat_task, daemon=True)
        heartbeat_thread.start()
        log_info("Background session cleanup tasks started")

    setup_background_tasks()

    @app.route('/favicon.ico')
    def favicon():
        """H6. Browsers request /favicon.ico from the site ROOT on their own,
        regardless of any <link rel="icon"> the page declares, so serving it only
        from /static left a real 404 in the log on every first visit. Public by
        design: a tab icon is not user data, and requiring auth here would make
        the login page itself 404."""
        return send_from_directory(
            os.path.join(app.static_folder, 'icons'),
            'favicon.ico', mimetype='image/vnd.microsoft.icon')

    @app.route('/')
    @login_required
    def index():
        settings = get_user_settings(current_user.id)
        theme = settings.get('theme', 'glass')
        response = make_response(render_template(
            'index.html', lang=reader_language(), username=current_user.username,
            theme=theme, max_editor_file_size=config.MAX_EDITOR_FILE_SIZE))
        # Hand the saved theme to the pages that render before there is a user.
        response.set_cookie('theme', theme, max_age=31536000,
                            samesite='Lax', path='/')
        return response

    def safe_next():
        """Where to send the reader back to, when the page asked.

        The socket's self-healing redirect carries `next` so a reader whose
        session lapsed comes back to the page they were on.
        Only a path inside this app is honoured: one leading slash and never
        two, because `//host` is another origin to a browser; no backslash,
        because browsers have historically read it as a slash; and no control
        character or space, because browsers drop those and what is left can
        be `//host`. Anything else is dropped rather than corrected.
        """
        target = request.args.get('next') or request.form.get('next') or ''
        if not target.startswith('/') or target.startswith('//'):
            return None
        if '\\' in target or any(ord(c) <= 32 or ord(c) == 127 for c in target):
            return None
        return target

    def loggable_name(username):
        """The name a refused sign-in may leave in the log. One that is no
        account's is often a password typed into the wrong field."""
        known = User.query.filter_by(username=username).first()
        return known.username if known else '(unknown)'

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if current_user.is_authenticated:
            return redirect(safe_next() or url_for('index'))
        if request.method == 'POST':
            client_ip = get_client_ip()
            if config.RATELIMIT_ENABLED and check_rate_limit(
                client_ip,
                'login',
                config.RATELIMIT_LOGIN_LIMIT
            ):
                log_rate_limit_exceeded('login', client_ip)
                flash('Too many login attempts. Please try again later.', 'error')
                return render_template('login.html', lang=reader_language(), theme=reader_theme())

            username = request.form.get('username')
            password = request.form.get('password')
            if check_login_name_limit(username):
                log_rate_limit_exceeded('login_name', client_ip,
                                        user=loggable_name(username))
                flash('Too many login attempts. Please try again later.', 'error')
                return render_template('login.html', lang=reader_language(), theme=reader_theme())
            user, error = authenticate_user(username, password)
            if user:
                session.clear()
                remember_me = request.form.get('remember') == 'on'
                login_user(user, remember=remember_me)
                _ensure_browser_id()
                log_login_attempt(username, True, client_ip, request.user_agent.string)
                return redirect(safe_next() or url_for('index'))
            else:
                log_login_attempt(loggable_name(username), False, client_ip,
                                  request.user_agent.string)
                flash(error, 'error')
        return render_template('login.html', lang=reader_language(), theme=reader_theme())

    @app.route('/register', methods=['GET', 'POST'])
    def register():
        if not is_registration_enabled():
            flash('Registration is currently disabled.', 'error')
            return redirect(url_for('login'))
        if current_user.is_authenticated:
            return redirect(url_for('index'))

        if request.method == 'POST':
            client_ip = get_client_ip()
            if config.RATELIMIT_ENABLED and check_rate_limit(
                client_ip,
                'register',
                config.RATELIMIT_DEFAULT
            ):
                log_rate_limit_exceeded('register', client_ip)
                flash('Too many registration attempts. Please try again later.', 'error')
                return render_template('register.html', lang=reader_language(), theme=reader_theme())

            username = request.form.get('username')
            password = request.form.get('password')
            confirm_password = request.form.get('confirm_password')
            if password != confirm_password:
                flash('Passwords do not match', 'error')
            else:
                if username_is_reserved(username):
                    user, error = None, 'Username already exists'
                else:
                    user, error = register_user(username, password)
                if user:
                    session.clear()
                    login_user(user)
                    _ensure_browser_id()
                    log_registration(username, True, client_ip)
                    flash('Account created successfully!', 'success')
                    return redirect(url_for('index'))
                else:
                    log_registration(loggable_name(username), False, client_ip)
                    flash(error, 'error')
        return render_template('register.html', lang=reader_language(), theme=reader_theme())

    @app.route('/api/auth/csrf', methods=['GET'])
    @login_required
    def api_auth_csrf():
        """Mint/refresh a CSRF token bound to the current Flask session.

        When the 30-min `session` cookie expires while `remember_token` and
        `sshdeck_browser_id` remain valid, a same-origin GET here lets
        Flask-Login re-hydrate `session` from `remember_token` and return a
        fresh `csrf_token` so the next POST succeeds cleanly without weakening
        CSRF protection. The session cookie is written again as well: without
        that the token would stop working as soon as the old cookie's 30
        minutes were over, which can be a second from now.
        """
        g.pop('csrf_token', None)
        session.modified = True
        resp = jsonify({'csrf_token': generate_csrf()})
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        resp.headers['Pragma'] = 'no-cache'
        return resp

    @app.route('/logout', methods=['POST'])
    @login_required
    def logout():
        from . import user_lifecycle

        user_id = current_user.id
        raw_bid = request.cookies.get(BROWSER_ID_COOKIE)
        browser_id = raw_bid if is_valid_browser_id(raw_bid) else None
        raw_sid = (request.form.get('socket_sid') or '').strip()[:128] or None
        log_logout(current_user.username, get_client_ip())
        user_lifecycle.logout_browser_session(
            user_id,
            browser_id=browser_id,
            socket_sid=raw_sid,
            socketio_instance=socketio,
        )
        session.clear()
        logout_user()
        g.sshdeck_clear_browser_id = True
        return redirect(url_for('login'))

    @app.route('/change-password')
    @login_required
    def change_password():
        # The form is Settings → Account now (owner ruling 2026-10-05: one
        # Settings in the app). Old bookmarks land there.
        return redirect(url_for('index') + '#settings/account')

    @app.route('/api/account/password', methods=['POST'])
    @login_required
    def account_change_password():
        """Change the signed-in user's password (Settings → Account).

        The checks, their order, the rate limit and the audit record are the
        ones the /change-password form had. A refusal names the field and a
        reason code; the page words it in the reader's language.
        """
        client_ip = get_client_ip()
        if (check_rate_limit(client_ip, 'change_password', config.RATELIMIT_LOGIN_LIMIT)
                or check_socket_rate_limit(current_user.id, 'change_password_user',
                                           config.RATELIMIT_LOGIN_LIMIT)):
            log_rate_limit_exceeded('change_password', client_ip, user=current_user.username)
            return jsonify({'error': 'rate_limited'}), 429

        data = request.get_json(silent=True) or {}
        current_password = data.get('current_password')
        new_password = data.get('new_password')
        confirm_password = data.get('confirm_password')
        if not all(isinstance(v, str) for v in (current_password, new_password, confirm_password)):
            return jsonify({'error': 'invalid'}), 400

        def refuse(field, reason, **extra):
            return jsonify({'field': field, 'error': reason, **extra}), 400

        if not current_user.check_password(current_password):
            return refuse('current_password', 'incorrect')
        if new_password != confirm_password:
            return refuse('confirm_password', 'mismatch')
        if len(new_password) < config.MIN_PASSWORD_LENGTH:
            return refuse('new_password', 'too_short', min=config.MIN_PASSWORD_LENGTH)
        if password_exceeds_bcrypt_limit(new_password):
            return refuse('new_password', 'too_long', max=config.MAX_PASSWORD_LENGTH)
        if current_user.check_password(new_password):
            return refuse('new_password', 'unchanged')

        current_user.set_password(new_password)
        db.session.commit()
        log_password_change(current_user.username, True, client_ip)
        return jsonify({'ok': True})

    @app.route('/api/account/sign-out-others', methods=['POST'])
    @login_required
    def account_sign_out_others():
        """End every login of the account but this browser's (Settings → Account)."""
        from . import user_lifecycle

        user = current_user._get_current_object()
        user.end_logins()
        db.session.commit()
        login_user(user, remember=app.config['REMEMBER_COOKIE_NAME'] in request.cookies)
        closed = user_lifecycle.disconnect_other_browsers(
            user.id, _ensure_browser_id(), socketio)
        log_info("Signed out other devices", user=user.username, sockets=closed)
        return jsonify({'ok': True})

    from .decorators import admin_required
    from .audit_logger import read_audit_logs

    def _utc_iso(moment):
        # Written as datetime.now(timezone.utc), read back from SQLite without
        # the zone: name it, or a browser takes UTC for its own local time.
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.isoformat()

    def _user_to_dict(u):
        return {
            'id': u.id,
            'username': u.username,
            'is_admin': bool(u.is_admin),
            'is_locked': bool(u.is_locked),
            'private_network': bool(u.private_network),
            'created_at': _utc_iso(u.created_at),
            'last_login': _utc_iso(u.last_login),
            # Listed in ADMIN_USERS: the next start makes it an administrator.
            'admin_by_config': u.username in config.ADMIN_USERS,
        }

    @app.route('/admin')
    @login_required
    @admin_required
    def admin_page():
        # Administration is part of Settings now (owner ruling 2026-10-05:
        # one Settings in the app). Old bookmarks land on its first section.
        return redirect(url_for('index') + '#settings/users')

    @app.route('/admin/api/users', methods=['GET'])
    @login_required
    @admin_required
    def admin_list_users():
        users = User.query.order_by(User.id.asc()).all()
        return jsonify({'users': [_user_to_dict(u) for u in users]})

    @app.route('/admin/api/users', methods=['POST'])
    @login_required
    @admin_required
    def admin_create_user():
        data = request.get_json(silent=True) or {}
        username = (data.get('username') or '').strip()
        password = data.get('password') or ''
        make_admin = bool(data.get('is_admin'))
        user, error = register_user(username, password)
        if error:
            return jsonify({'error': error}), 400
        if make_admin:
            user.is_admin = True
            db.session.commit()
        log_info("Admin created user", admin=current_user.username,
                 user=user.username, is_admin=make_admin)
        return jsonify({'user': _user_to_dict(user)}), 201

    @app.route('/admin/api/users/<int:user_id>/<action>', methods=['POST'])
    @login_required
    @admin_required
    def admin_user_action(user_id, action):
        from . import user_lifecycle

        target = db.session.get(User, user_id)
        if not target:
            return jsonify({'error': 'User not found'}), 404
        is_self = (target.id == current_user.id)

        def _is_last_admin():
            return target.is_admin and User.query.filter_by(is_admin=True).count() <= 1

        revoke_after_commit = False
        if action == 'lock':
            if is_self:
                return jsonify({'error': 'You cannot lock your own account'}), 400
            target.is_locked = True
            target.end_logins()
            revoke_after_commit = True
        elif action == 'unlock':
            target.is_locked = False
        elif action == 'promote':
            target.is_admin = True
        elif action == 'demote':
            if is_self:
                return jsonify({'error': 'You cannot remove your own admin rights'}), 400
            if _is_last_admin():
                return jsonify({'error': 'Cannot demote the last administrator'}), 400
            target.is_admin = False
        elif action == 'allow_private_network' and config.BLOCK_INTERNAL_SSH:
            return jsonify({'error': 'BLOCK_INTERNAL_SSH is on: the private network '
                                     'is closed to every account'}), 400
        elif action in ('allow_private_network', 'deny_private_network'):
            target.private_network = action == 'allow_private_network'
        elif action == 'delete':
            if is_self:
                return jsonify({'error': 'You cannot delete your own account'}), 400
            if _is_last_admin():
                return jsonify({'error': 'Cannot delete the last administrator'}), 400
            username = target.username
            target.is_locked = True
            db.session.commit()
            try:
                user_lifecycle.delete_user_account(target, socketio)
            except Exception as exc:
                log_error(
                    "Admin user deletion failed",
                    admin=current_user.username,
                    user=username,
                    error=str(exc),
                )
                return jsonify({
                    'error': 'User deletion failed; the account remains locked'
                }), 500
            log_warning("Admin deleted user", admin=current_user.username, user=username)
            return jsonify({'ok': True})
        else:
            return jsonify({'error': 'Unknown action'}), 400

        db.session.commit()
        if revoke_after_commit:
            user_lifecycle.revoke_user_access(target.id, socketio)
        if action in ('demote', 'deny_private_network'):
            user_lifecycle.close_unreachable_connections(target, socketio)
        log_info("Admin user action", admin=current_user.username,
                 user=target.username, action=action)
        return jsonify({'user': _user_to_dict(target)})

    @app.route('/admin/api/audit', methods=['GET'])
    @login_required
    @admin_required
    def admin_audit():
        try:
            offset = int(request.args.get('offset', 0))
            limit = int(request.args.get('limit', 100))
        except (ValueError, TypeError):
            offset, limit = 0, 100
        level = request.args.get('level') or None
        q = request.args.get('q') or None
        result = read_audit_logs(offset=offset, limit=limit, level=level, q=q)
        return jsonify(result)

    def _settings_payload():
        # `registration_enabled` stays at the top level for the callers that
        # predate the table; `settings` is the table itself.
        return {'registration_enabled': is_registration_enabled(),
                'settings': app_settings.describe()}

    @app.route('/admin/api/settings', methods=['GET'])
    @login_required
    @admin_required
    def admin_get_settings():
        return jsonify(_settings_payload())

    @app.route('/admin/api/settings', methods=['POST'])
    @login_required
    @admin_required
    def admin_set_settings():
        """Change settings (owner ruling: limits are the admin's).

        Body: ``{<key>: <value>, ...}`` to set, or ``{"reset": [<key>, ...]}``
        / ``{"reset": "all"}`` to return keys to the deployment's defaults.
        Every value is validated before any is applied; a refused body
        changes nothing and answers 400 with one reason per key.
        """
        data = request.get_json(silent=True)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return jsonify({'errors': {'body': 'expected an object'},
                            **_settings_payload()}), 400
        if 'reset' in data:
            keys = None if data['reset'] == 'all' else data['reset']
            if keys is not None and not (isinstance(keys, list)
                                         and all(isinstance(k, str) for k in keys)):
                return jsonify({'errors': {'reset': 'expected a list of keys or "all"'},
                                **_settings_payload()}), 400
            app_settings.reset(keys, actor=current_user.username)
            return jsonify(_settings_payload())
        changes = {k: v for k, v in data.items() if k in app_settings.SETTINGS}
        unknown = [k for k in data if k not in app_settings.SETTINGS]
        ok, errors = app_settings.update(changes, actor=current_user.username)
        for key in unknown:
            errors[key] = 'unknown setting'
        if errors:
            return jsonify({'errors': errors, **_settings_payload()}), 400
        return jsonify(_settings_payload())

    @app.route('/admin/api/capacity', methods=['GET'])
    @login_required
    @admin_required
    def admin_capacity():
        """S2 step 6 (R6-C): who holds the slots — registry is the authority.

        Returns summary counts plus the live session list. Sourced from the
        in-process registry under lock (truth for capacity under -w 1), joined
        with User rows for usernames. Not the DB alone: a connected DB row
        without a registry entry does not occupy a slot.
        """
        from . import ssh_manager
        import config as app_config

        with ssh_manager.sessions_lock:
            pending = ssh_manager._pending_connections
            # Snapshot under the lock so the response is consistent.
            live = [
                {
                    'session_id': sid,
                    'user_id': sess.get('user_id'),
                    'host': sess.get('host'),
                    'port': sess.get('port'),
                    'username': sess.get('username'),
                    'use_tmux': bool(sess.get('use_tmux')),
                    'tmux_session_name': sess.get('tmux_session_name'),
                    'display_name': sess.get('display_name'),
                    'last_activity': sess.get('last_activity'),
                    'last_interaction': sess.get('last_interaction'),
                }
                for sid, sess in ssh_manager.sessions.items()
            ]

        # Join usernames outside the lock (DB I/O must not hold it).
        user_ids = {row['user_id'] for row in live if row['user_id'] is not None}
        users_by_id = {}
        if user_ids:
            for u in User.query.filter(User.id.in_(list(user_ids))).all():
                users_by_id[u.id] = u.username

        by_user_counts = {}
        for row in live:
            uid = row['user_id']
            row['user_username'] = users_by_id.get(uid)
            key = uid if uid is not None else None
            by_user_counts[key] = by_user_counts.get(key, 0) + 1

        by_user = [
            {
                'user_id': uid,
                'username': users_by_id.get(uid) if uid is not None else None,
                'live': count,
            }
            for uid, count in sorted(
                by_user_counts.items(),
                key=lambda kv: (-kv[1], kv[0] if kv[0] is not None else -1))
        ]

        return jsonify({
            'max_sessions': app_config.MAX_SESSIONS,
            'max_sessions_per_user': app_config.MAX_SESSIONS_PER_USER,
            'pending': pending,
            'total_live': len(live),
            'by_user': by_user,
            'sessions': live,
        })

    @app.route('/admin/api/sessions/<session_id>/close', methods=['POST'])
    @login_required
    @admin_required
    def admin_force_close_session(session_id):
        """S2 step 6 (R6-B): admin force-close of one live SSH session.

        Default kill_tmux=False (safe detach — leaves tmux as a reconnect
        candidate, same as idle/reaper). Pass JSON {"kill_tmux": true} for a
        hard kill, which ends the session for good; when the host does not
        kill its tmux, nothing is closed and the answer says so. Every page of
        the owner is told. 404 if the session is not in THIS worker's registry.
        """
        from . import ssh_manager

        data = request.get_json(silent=True) or {}
        kill_tmux = bool(data.get('kill_tmux', False))

        # Capture identity under the lock so a concurrent re-registration
        # cannot be closed (R3-A). If absent, 404 — nothing to close here.
        with ssh_manager.sessions_lock:
            sess = ssh_manager.sessions.get(session_id)
            if sess is None:
                return jsonify({'error': 'Session not found in live registry'}), 404
            expected = sess
            host = sess.get('host')
            user_id = sess.get('user_id')

        ends_tmux = kill_tmux and bool(sess.get('use_tmux'))
        if ends_tmux:
            killed, error = ssh_manager.kill_tmux_session(session_id)
            if not killed:
                return jsonify({'error': 'The tmux session could not be '
                                         f'closed: {error}'}), 502
        ok = ssh_manager.retire_session(
            session_id, expected, socketio,
            reason='Closed by an administrator', code='admin',
            delete_row=ends_tmux)
        if not ok:
            # Lost a race with another closer / reused id.
            return jsonify({'error': 'Session could not be closed '
                                     '(already gone or replaced)'}), 409

        log_warning(
            "Admin force-closed SSH session",
            admin=current_user.username,
            session_id=session_id,
            host=host,
            user_id=user_id,
            kill_tmux=kill_tmux,
        )
        return jsonify({
            'ok': True,
            'session_id': session_id,
            'kill_tmux': kill_tmux,
        })

    @app.route('/api/version', methods=['GET'])
    def api_version():
        """What this build is and what licence it carries.

        Deliberately unauthenticated: a notice nobody can read without an
        account is not a notice. It answers nothing about the deployment --
        no host, no user, no configuration -- only about the software.
        """
        return jsonify(notice_payload())

    @app.route('/api/files/download/<token>')
    def api_file_download(token):
        """Stream the download a socket event prepared (app/downloads.py).

        Not @login_required: the browser fetches this for a link, so a redirect
        to the login page would be saved under the file's name.
        """
        if not current_user.is_authenticated:
            downloads.fail(token, 'Your sign-in has expired. Sign in again')
            return jsonify({'error': 'Sign in again'}), 401
        response = downloads.respond(token, current_user.id)
        if response is None:
            return jsonify({'error': 'This download link has expired'}), 404
        return response

    @app.route('/api/upload', methods=['POST'])
    @login_required
    def api_upload():
        """HTTP streaming file upload endpoint for SFTP."""
        try:
            file = request.files.get('file')
            session_id = request.form.get('session_id')
            remote_path = request.form.get('remote_path')

            if file is None or not file.filename or not session_id or not remote_path:
                return jsonify({'error': 'Missing required fields'}), 400

            max_mb = config.MAX_UPLOAD_SIZE // (1024 * 1024)
            raw_size = (request.form.get('file_size') or '').strip()
            total_size = 0
            if raw_size:
                try:
                    total_size = int(raw_size)
                except ValueError:
                    return jsonify({'error': 'Invalid file_size'}), 400
                if total_size < 0:
                    return jsonify({'error': 'Invalid file_size'}), 400
                if total_size > config.MAX_UPLOAD_SIZE:
                    return jsonify({'error': f'File too large. Maximum: {max_mb}MB'}), 413

            try:
                if file.stream.seekable():
                    pos = file.stream.tell()
                    file.stream.seek(0, os.SEEK_END)
                    actual_size = file.stream.tell()
                    file.stream.seek(pos)
                    total_size = actual_size
            except Exception:
                pass

            if total_size > config.MAX_UPLOAD_SIZE:
                return jsonify({'error': f'File too large. Maximum: {max_mb}MB'}), 413

            from .socket_events import verify_session_ownership
            from .models import SocketSession
            from . import connection_pool
            if not verify_session_ownership(session_id, current_user.id):
                conn_info = connection_pool.temp_connection_pool.get_connection_info(session_id)
                if not conn_info or conn_info['user_id'] != str(current_user.id):
                    return jsonify({'error': 'Unauthorized'}), 403

            requested_sid = (request.form.get('socket_sid') or '').strip()[:128]
            to_sid = None
            if requested_sid:
                owned_sock = SocketSession.query.filter_by(
                    socket_sid=requested_sid, user_id=current_user.id
                ).first()
                if owned_sock is not None:
                    to_sid = requested_sid

            success, error = sftp_handler.upload_file_stream(
                session_id=session_id,
                filename=file.filename,
                stream=file.stream,
                remote_path=remote_path,
                total_size=total_size,
                max_bytes=config.MAX_UPLOAD_SIZE,
                socketio_instance=socketio if to_sid else None,
                to_sid=to_sid,
                overwrite=request.form.get('overwrite') == '1',
            )

            if error:
                log_error("Upload failed in SFTP handler", error=str(error),
                          user=current_user.username, path=remote_path)
                safe_msg, status = _safe_upload_error(error)
                return jsonify({'error': safe_msg}), status

            log_file_upload(current_user.username, target_host='via-sftp',
                            filename=file.filename, size=total_size,
                            success=True, ip_address=get_client_ip())
            log_info(f"File uploaded via HTTP: {file.filename}",
                     user=current_user.username, path=remote_path)
            return jsonify({'success': True, 'filename': file.filename}), 200

        except HTTPException:
            raise
        except Exception as e:
            log_error("Upload failed", error=str(e))
            return jsonify({'error': 'Upload failed'}), 500

    return app
