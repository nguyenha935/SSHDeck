import logging
import json
import sys
import time
from itertools import islice
from pathlib import Path
from datetime import datetime
import config
from .rate_limiter import InMemoryRateLimiter, network_of

LOGS_DIR = config.DATA_DIR / 'logs'
try:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
except PermissionError:
    import tempfile
    LOGS_DIR = Path(tempfile.gettempdir()) / 'sshdeck_logs'
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"⚠️  WARNING: Cannot write to {config.DATA_DIR / 'logs'}, using {LOGS_DIR}")

class StructuredFormatter(logging.Formatter):
    """JSON structured logging formatter for production."""

    def format(self, record):
        log_data = {
            'timestamp': datetime.utcnow().isoformat() + 'Z',
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }

        if hasattr(record, 'extra_data'):
            log_data.update(record.extra_data)

        if record.exc_info:
            log_data['exception'] = self.formatException(record.exc_info)

        return json.dumps(log_data)

class ConsoleFormatter(logging.Formatter):
    """Human-readable formatter for console output."""

    COLORS = {
        'DEBUG': '\033[36m',
        'INFO': '\033[32m',
        'WARNING': '\033[33m',
        'ERROR': '\033[31m',
        'CRITICAL': '\033[35m',
    }
    RESET = '\033[0m'
    ICONS = {
        'DEBUG': '🔍',
        'INFO': '✓',
        'WARNING': '⚠️',
        'ERROR': '❌',
        'CRITICAL': '🚨',
    }

    def format(self, record):
        color = self.COLORS.get(record.levelname, '')
        icon = self.ICONS.get(record.levelname, '')
        reset = self.RESET if color else ''

        timestamp = datetime.now().strftime('%H:%M:%S')

        msg = f"{color}{icon} [{timestamp}] {record.getMessage()}{reset}"

        if record.exc_info:
            msg += f"\n{self.formatException(record.exc_info)}"

        return msg

def setup_logger(name, log_file=None, level=logging.INFO):
    """Setup a logger with console and optional file output."""
    logger = logging.getLogger(name)
    logger.setLevel(level)

    if logger.handlers:
        return logger

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)

    if config.DEBUG:
        console_handler.setFormatter(ConsoleFormatter())
    else:
        console_handler.setFormatter(StructuredFormatter())

    logger.addHandler(console_handler)

    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(level)
        file_handler.setFormatter(StructuredFormatter())
        logger.addHandler(file_handler)

    return logger

app_logger = setup_logger(
    'sshdeck',
    log_file=LOGS_DIR / 'app.log',
    level=logging.DEBUG if config.DEBUG else logging.INFO
)

audit_logger = setup_logger(
    'security_audit',
    log_file=LOGS_DIR / 'security_audit.log',
    level=logging.INFO
)

def log_info(message, **kwargs):
    """Log info message with optional structured data."""
    safe_message = _sanitize_log_value(message)
    if kwargs:
        record = logging.LogRecord(
            'sshdeck', logging.INFO, '', 0, safe_message, (), None
        )
        record.extra_data = _sanitize_extra(kwargs)
        app_logger.handle(record)
    else:
        app_logger.info(safe_message)

def log_warning(message, **kwargs):
    """Log warning message with optional structured data."""
    safe_message = _sanitize_log_value(message)
    if kwargs:
        record = logging.LogRecord(
            'sshdeck', logging.WARNING, '', 0, safe_message, (), None
        )
        record.extra_data = _sanitize_extra(kwargs)
        app_logger.handle(record)
    else:
        app_logger.warning(safe_message)

def log_error(message, exc_info=False, **kwargs):
    """Log error message with optional exception and structured data."""
    safe_message = _sanitize_log_value(message)
    if kwargs:
        record = logging.LogRecord(
            'sshdeck', logging.ERROR, '', 0, safe_message, (), None
        )
        record.extra_data = _sanitize_extra(kwargs)
        if exc_info:
            import sys
            record.exc_info = sys.exc_info()
        app_logger.handle(record)
    else:
        app_logger.error(safe_message, exc_info=exc_info)

def log_debug(message, **kwargs):
    """Log debug message with optional structured data."""
    safe_message = _sanitize_log_value(message)
    if kwargs:
        record = logging.LogRecord(
            'sshdeck', logging.DEBUG, '', 0, safe_message, (), None
        )
        record.extra_data = _sanitize_extra(kwargs)
        app_logger.handle(record)
    else:
        app_logger.debug(safe_message)

def _sanitize_log_value(value):
    """Sanitize a value for safe inclusion in log entries.

    Prevents log injection by removing newlines, carriage returns,
    and null bytes that could forge fake log entries.
    """
    if value is None:
        return 'None'
    s = str(value)
    s = s.replace('\n', '\\n').replace('\r', '\\r').replace('\x00', '\\x00')
    return s[:512]

def _sanitize_extra(values):
    """Structured values under the message's own rule; numbers and nested data
    are the caller's, which bounds them."""
    return {key: _sanitize_log_value(value) if isinstance(value, str) else value
            for key, value in values.items()}

_repeats = InMemoryRateLimiter()

def _first_this_minute(event, ip_address, user):
    """For what a source can repeat as fast as it sends requests: with a line for
    each, it would decide what the administrator gets to see."""
    return _repeats.allow(f'{event}:{network_of(ip_address)}:{user}', 1, 60)

def log_login_attempt(username, success, ip_address, user_agent=None):
    status = "SUCCESS" if success else "FAILED"
    audit_logger.info(
        f"LOGIN_{status} | user={_sanitize_log_value(username)} | "
        f"ip={_sanitize_log_value(ip_address)} | user_agent={_sanitize_log_value(user_agent)}"
    )

def log_logout(username, ip_address):
    if not _first_this_minute('logout', ip_address, username):
        return
    audit_logger.info(
        f"LOGOUT | user={_sanitize_log_value(username)} | ip={_sanitize_log_value(ip_address)}"
    )

def log_registration(username, success, ip_address):
    status = "SUCCESS" if success else "FAILED"
    audit_logger.info(
        f"REGISTRATION_{status} | user={_sanitize_log_value(username)} | "
        f"ip={_sanitize_log_value(ip_address)}"
    )

def log_password_change(username, success, ip_address):
    status = "SUCCESS" if success else "FAILED"
    audit_logger.info(
        f"PASSWORD_CHANGE_{status} | user={_sanitize_log_value(username)} | "
        f"ip={_sanitize_log_value(ip_address)}"
    )

def log_ssh_connection(username, target_host, target_port, success, ip_address, error=None):
    status = "SUCCESS" if success else "FAILED"
    error_msg = f" | error={_sanitize_log_value(error)}" if error else ""
    audit_logger.info(
        f"SSH_CONNECT_{status} | user={_sanitize_log_value(username)} | "
        f"target={_sanitize_log_value(target_host)}:{target_port} | "
        f"ip={_sanitize_log_value(ip_address)}{error_msg}"
    )


def log_tailscale_ssh_usage(username, target_host, target_port, remote_username,
                            ip_address, allowed, error=None):
    """Audit use of the SSHDeck node's shared Tailscale identity."""
    status = "AUTHORIZED" if allowed else "DENIED"
    error_msg = f" | error={_sanitize_log_value(error)}" if error else ""
    audit_logger.info(
        f"TAILSCALE_SSH_{status} | user={_sanitize_log_value(username)} | "
        f"target={_sanitize_log_value(target_host)}:{target_port} | "
        f"remote_user={_sanitize_log_value(remote_username)} | "
        f"ip={_sanitize_log_value(ip_address)} | identity=shared-node{error_msg}"
    )

def log_ssh_disconnect(username, target_host, target_port, ip_address, reason=None):
    reason_msg = f" | reason={_sanitize_log_value(reason)}" if reason else ""
    audit_logger.info(
        f"SSH_DISCONNECT | user={_sanitize_log_value(username)} | "
        f"target={_sanitize_log_value(target_host)}:{target_port} | "
        f"ip={_sanitize_log_value(ip_address)}{reason_msg}"
    )

def log_file_upload(username, target_host, filename, size, success, ip_address, error=None):
    status = "SUCCESS" if success else "FAILED"
    error_msg = f" | error={_sanitize_log_value(error)}" if error else ""
    audit_logger.info(
        f"FILE_UPLOAD_{status} | user={_sanitize_log_value(username)} | "
        f"target={_sanitize_log_value(target_host)} | "
        f"file={_sanitize_log_value(filename)} | size={size} | "
        f"ip={_sanitize_log_value(ip_address)}{error_msg}"
    )

def log_file_download(username, target_host, filename, size, success, ip_address, error=None):
    status = "SUCCESS" if success else "FAILED"
    error_msg = f" | error={_sanitize_log_value(error)}" if error else ""
    audit_logger.info(
        f"FILE_DOWNLOAD_{status} | user={_sanitize_log_value(username)} | "
        f"target={_sanitize_log_value(target_host)} | "
        f"file={_sanitize_log_value(filename)} | size={size} | "
        f"ip={_sanitize_log_value(ip_address)}{error_msg}"
    )

def log_key_upload(username, key_name, success, ip_address):
    status = "SUCCESS" if success else "FAILED"
    audit_logger.info(
        f"KEY_UPLOAD_{status} | user={_sanitize_log_value(username)} | "
        f"key={_sanitize_log_value(key_name)} | ip={_sanitize_log_value(ip_address)}"
    )

def log_key_delete(username, key_name, ip_address):
    audit_logger.info(
        f"KEY_DELETE | user={_sanitize_log_value(username)} | "
        f"key={_sanitize_log_value(key_name)} | ip={_sanitize_log_value(ip_address)}"
    )

def log_rate_limit_exceeded(endpoint, ip_address, user=None):
    if not _first_this_minute(endpoint, ip_address, user):
        return
    user_info = f" | user={_sanitize_log_value(user)}" if user else ""
    audit_logger.warning(
        f"RATE_LIMIT_EXCEEDED | endpoint={_sanitize_log_value(endpoint)} | "
        f"ip={_sanitize_log_value(ip_address)}{user_info}"
    )

def read_audit_logs(offset=0, limit=100, level=None, q=None):
    """Read parsed audit log entries, newest first, for the admin viewer.

    Goes through the whole of security_audit.log, so an entry can be found
    however many others came after it. Each line is one JSON object written by
    the StructuredFormatter. Malformed lines are skipped.

    Returns: {'items': [...], 'total': int, 'offset': int, 'limit': int}
    """
    try:
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
    except (ValueError, TypeError):
        offset, limit = 0, 100
    level_text = f'"level": "{level.upper()}"' if level else ''
    q_text = q.lower() if q else ''

    def holds_q(line):
        if q_text.isascii():
            return q_text in line.lower()
        # The formatter writes an accented letter as an escape.
        try:
            return '\\u' in line and q_text in json.loads(line)['message'].lower()
        except ValueError:
            return False

    def matching(log):
        for number, line in enumerate(log):
            if number % 5000 == 0:
                time.sleep(0)  # the other pages' turn, in a file of any size
            if level_text in line and holds_q(line):
                yield line

    try:
        with open(LOGS_DIR / 'security_audit.log', 'r', encoding='utf-8',
                  errors='replace') as log:
            total = sum(1 for _line in matching(log))
            end = max(0, total - offset)
            log.seek(0)
            page = list(islice(matching(log), max(0, end - limit), end))
    except Exception:
        return {'items': [], 'total': 0, 'offset': 0, 'limit': limit}

    items = []
    for line in reversed(page):  # newest first
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    return {'items': items, 'total': total, 'offset': offset, 'limit': limit}
