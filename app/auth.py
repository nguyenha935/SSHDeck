import hashlib
import hmac
import ipaddress
import time
import bcrypt
import config
from flask import request
from flask_login import LoginManager
from datetime import datetime, timedelta, timezone
from .models import db, User, SocketSession
from .rate_limiter import create_rate_limiter

login_manager = LoginManager()
login_manager.id_attribute = 'login_token'

# Precomputed bcrypt hash of a random value. Used to run a real verification
# even when the supplied username does not exist, so login response timing does
# not reveal whether an account exists (user enumeration mitigation).
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b'account-enumeration-mitigation', bcrypt.gensalt())

# Rate limiter instance — initialized in init_auth.
# Falls back to in-memory automatically if Redis is unavailable.
_rate_limiter = None


def _get_rate_limiter():
    """Return the module-level rate limiter, lazily creating a default if init_auth() hasn't run yet."""
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = create_rate_limiter('memory://')
    return _rate_limiter


def password_exceeds_bcrypt_limit(password):
    """Return whether a password exceeds bcrypt's UTF-8 byte limit."""
    return len((password or '').encode('utf-8')) > config.MAX_PASSWORD_LENGTH

def parse_rate_limit(limit_str, default_limit=5, default_window=60):
    """Parse rate limit strings like '5 per minute'."""
    if not limit_str or not isinstance(limit_str, str):
        return default_limit, default_window

    try:
        parts = limit_str.strip().lower().split()
        limit = int(parts[0])
        unit = parts[-1].rstrip('s')
        if unit == 'second':
            window = 1
        elif unit == 'minute':
            window = 60
        elif unit == 'hour':
            window = 3600
        else:
            return default_limit, default_window
        return limit, window
    except (ValueError, IndexError):
        return default_limit, default_window

def _rate_limit_network(address):
    """The address as the limiter counts it: one home or phone holds a whole
    IPv6 /64 and can use a new address from it for every request."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 4 or parsed.ipv4_mapped:
        return address
    return ipaddress.IPv6Network((int(parsed), 64), strict=False)

def check_rate_limit(ip_address, endpoint, limit_str):
    """Return True if request should be blocked."""
    if not getattr(config, 'RATELIMIT_ENABLED', True):
        return False
    limit, window = parse_rate_limit(limit_str)
    key = f'{endpoint}:{_rate_limit_network(ip_address)}'
    return not _get_rate_limiter().allow(key, limit, window)

def check_socket_rate_limit(user_id, endpoint, limit_str):
    """Return True if a per-user socket action should be blocked.

    Keyed by user_id (not IP), so it throttles the authenticated user behind
    an event regardless of source address. Every call counts toward the limit,
    so both successful and failed attempts are rate-limited.
    """
    if not getattr(config, 'RATELIMIT_ENABLED', True):
        return False
    limit, window = parse_rate_limit(limit_str)
    key = f'{endpoint}:{user_id}'
    return not _get_rate_limiter().allow(key, limit, window)

def check_login_name_limit(username):
    """Return True if password logins for this name should be blocked.

    Counted per name whatever address they come from, and whether or not an
    account has it, so the answer does not tell which names exist.
    """
    name = hashlib.sha256((username or '').encode('utf-8', 'replace')).hexdigest()
    return check_socket_rate_limit(name, 'login_name', config.RATELIMIT_LOGIN_NAME_LIMIT)

@login_manager.user_loader
def load_user(token):
    """The account a login token (User.login_token) stands for, or None once
    its logins were ended, the account is locked or gone, or it is too old."""
    user_id, _, rest = str(token).partition('.')
    epoch, _, issued = rest.partition('.')
    if not (user_id.isdecimal() and epoch and issued.isdecimal()):
        return None
    if time.time() - int(issued) > config.REMEMBER_COOKIE_DURATION.total_seconds():
        return None
    user = db.session.get(User, int(user_id))
    if (user is None or user.is_locked
            or not hmac.compare_digest(user.login_epoch or '', epoch)):
        return None
    return user

def init_auth(app):
    """Initialize authentication system and rate limiter."""
    global _rate_limiter
    login_manager.init_app(app)
    login_manager.login_view = 'login'
    login_manager.login_message = 'Please log in to access this page.'

    # Create the rate limiter based on the configured storage URL.
    # Falls back to in-memory automatically if Redis is unavailable.
    _rate_limiter = create_rate_limiter(
        getattr(config, 'RATELIMIT_STORAGE_URL', 'memory://')
    )

def register_user(username, password):
    """
    Register a new user.
    Returns:
        tuple: (User object, error message) - one will be None
    """
    if not username or len(username) < 3 or len(username) > 32:
        return None, "Username must be between 3 and 32 characters"

    if not username.replace('_', '').isalnum():
        return None, "Username can only contain letters, numbers, and underscores"

    if User.query.filter_by(username=username).first():
        return None, "Username already exists"

    if not password or len(password) < 8:
        return None, "Password must be at least 8 characters"

    if password_exceeds_bcrypt_limit(password):
        return None, f"Password must not exceed {config.MAX_PASSWORD_LENGTH} bytes when encoded as UTF-8"

    user = User(username=username)
    user.set_password(password)
    # The very first user ever registered becomes admin (bootstrap on a fresh DB).
    if User.query.count() == 0:
        user.is_admin = True
    db.session.add(user)
    db.session.commit()
    user.get_data_dir()
    return user, None

def username_is_reserved(username):
    """Whether rights are attached to this name in the server's settings, so
    that only an administrator may create it. The first account of all is the
    operator's own."""
    return (username in config.ADMIN_USERS
            or username in config.TAILSCALE_SSH_ALLOWED_SSHDECK_USERS
            ) and User.query.count() > 0

def authenticate_user(username, password):
    """
    Authenticate user credentials.

    Returns:
        tuple: (User object, error message) - one will be None
    """
    password = password or ''
    user = User.query.filter_by(username=username).first()
    if user is None:
        # Verify against a dummy hash so a missing account takes the same time
        # as a wrong password, preventing username enumeration by timing.
        bcrypt.checkpw(password.encode('utf-8'), _DUMMY_PASSWORD_HASH)
        return None, "Invalid username or password"
    if user.check_password(password):
        if getattr(user, 'is_locked', False):
            return None, "This account is locked. Please contact an administrator."
        user.last_login = datetime.now(timezone.utc)
        db.session.commit()
        return user, None
    return None, "Invalid username or password"


def sync_admin_users():
    """Grant admin to every username listed in config.ADMIN_USERS (idempotent).

    Runs on startup so an operator can promote existing accounts on a production
    database without manual SQL. Must run inside an app context.
    """
    import config
    from .audit_logger import log_info
    changed = False
    for name in getattr(config, 'ADMIN_USERS', []):
        u = User.query.filter_by(username=name).first()
        if u and not u.is_admin:
            u.is_admin = True
            changed = True
            log_info("Admin granted via ADMIN_USERS", user=name)
    if changed:
        db.session.commit()

import re as _re_browser

BROWSER_ID_COOKIE = 'sshdeck_browser_id'
BROWSER_ID_MAX_AGE = 365 * 24 * 60 * 60
_BROWSER_ID_RE = _re_browser.compile(r'^[0-9a-f]{32}$')


def is_valid_browser_id(value):
    """Validate the 32-hex per-browser cookie token."""
    return isinstance(value, str) and bool(_BROWSER_ID_RE.match(value))


def register_socket_session(user_id, socket_sid, user_agent=None, browser_id=None):
    """
    Register a SocketIO session for a user.

    Args:
        user_id: User ID
        socket_sid: SocketIO session ID
        user_agent: Browser user agent string

    Returns:
        SocketSession object
    """
    SocketSession.query.filter_by(socket_sid=socket_sid).delete()

    # S2 rev6: stamp the owning worker/boot so startup reconciliation can tell a
    # live row from one left behind by a previous boot, without ever resorting to
    # a blanket clear.
    from .worker_guard import boot_id

    valid_bid = browser_id if is_valid_browser_id(browser_id) else None
    socket_session = SocketSession(
        user_id=user_id,
        socket_sid=socket_sid,
        user_agent=user_agent,
        worker_boot_id=boot_id(),
        browser_id=valid_bid,
    )
    db.session.add(socket_session)
    db.session.commit()
    return socket_session

def get_user_from_socket(socket_sid):
    """
    Get user associated with a SocketIO session.

    Args:
        socket_sid: SocketIO session ID

    Returns:
        User object or None
    """
    socket_session = SocketSession.query.filter_by(socket_sid=socket_sid).first()
    if socket_session:
        user = socket_session.user
        if user is None or user.is_locked:
            return None
        import time as _time
        now = datetime.now(timezone.utc)
        last = socket_session.last_activity
        needs_update = not last
        if not needs_update and last:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            needs_update = (now - last).total_seconds() > 30
        if needs_update:
            socket_session.last_activity = now
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
        return user
    return None

def cleanup_inactive_socket_sessions(timeout_minutes=30):
    """
    Remove inactive socket sessions based on timeout.

    The socket is closed too: without its row it can do nothing, but it would
    stay in the account's room and go on receiving the account's events.

    Args:
        timeout_minutes: Number of minutes of inactivity before cleanup
    """
    from .user_lifecycle import disconnect_sockets

    timeout = datetime.now(timezone.utc) - timedelta(minutes=timeout_minutes)
    stale = [row.socket_sid for row in
             SocketSession.query.filter(SocketSession.last_activity < timeout).all()]
    disconnect_sockets(stale)
    SocketSession.query.filter(
        SocketSession.socket_sid.in_(stale)).delete(synchronize_session=False)
    db.session.commit()
    return len(stale)
