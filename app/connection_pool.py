"""
Temporary Connection Pool Module

Manages short-lived SSH connections for file transfers without requiring
an active terminal session. Connections are automatically cleaned up after a timeout.
SFTP is opened lazily only for the single-session Files feature; dual-pane S2S
listing and transfers use exec channels and never request the subsystem.

Features:
- Create temporary SSH connections (lazy SFTP when requested)
- Automatic cleanup of expired connections
- Connection limit per user
- Thread-safe operations
"""

import time
import uuid
import threading
import paramiko
from datetime import datetime, timedelta
import config
from .ssh_manager import (HostKeyChanged, host_key_client, login_transport,
                          revocation_count, server_position_used, tune_transport)
from .ssh_key_loader import load_private_key as _load_private_key
from .ssh_target import TargetRefused, open_checked_socket
from .audit_logger import log_info, log_warning, log_error, log_debug


def _in_use(connection_id, client):
    """Whether something is running on this connection right now.

    An SFTP operation holds the connection's per-session Lock. Everything else
    -- a server-to-server copy, a listing over exec -- has a channel of its own
    open; an idle connection has at most the cached SFTP handle's.
    """
    from .sftp_handler import cached_pool_sftp, sftp_operation_running
    if sftp_operation_running(connection_id):
        return True
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        return False
    cached = cached_pool_sftp(connection_id)
    idle = cached.get_channel() if cached is not None else None
    return any(channel is not idle for channel in transport.open_channels())


class TemporaryConnectionPool:
    """Manages short-lived SSH connections for file transfers."""

    def __init__(self, cleanup_interval=300, max_connections_per_user=3):
        """
        Initialize the connection pool.

        Args:
            cleanup_interval (int): Seconds before inactive connection is closed
            max_connections_per_user (int): Maximum concurrent connections per user
        """
        self.connections = {}
        self.cleanup_interval = cleanup_interval
        self.max_connections_per_user = max_connections_per_user
        self.lock = threading.Lock()

        self.cleanup_thread = threading.Thread(target=self._cleanup_loop, daemon=True)
        self.cleanup_thread.start()

    def create_connection(self, host, port, username, *, account,
                          password=None, key_path=None, key_content=None):
        """
        Create a temporary SSH+SFTP connection.

        Args:
            host (str): SSH server hostname
            port (int): SSH server port
            username (str): SSH username
            password (str, optional): SSH password
            key_path (str, optional): Path to SSH private key file - DEPRECATED
            key_content (str, optional): Decrypted SSH private key content (preferred)
            account (ssh_target.Account): The account the connection belongs to

        Returns:
            tuple: (connection_id: str or None, error: str or None)
        """
        user_id = str(account.id)
        conn_id = uuid.uuid4().hex
        now = time.time()
        with self.lock:
            user_connections = [
                c for c in self.connections.values()
                if c['user_id'] == user_id
            ]

            if len(user_connections) >= self.max_connections_per_user:
                return None, f"Maximum {self.max_connections_per_user} connections per user exceeded"

            # The place is taken before the connect, which lasts as long as the
            # host does; the record has no client until that connect succeeded.
            record = self.connections[conn_id] = {
                'client': None,
                'sftp': None,
                'created_at': now,
                'last_used': now,
                'user_id': user_id,
                'host': host,
                'port': port,
                'username': username
            }

        revocations = revocation_count(user_id)
        client = None
        connected = False
        try:
            client, host_key_name = host_key_client(account, host, port)

            connect_kwargs = {
                'hostname': host_key_name,
                'port': port,
                'username': username,
                # paramiko's three clocks: the TCP connect, the banner, the
                # login (see the measurement in ssh_manager._build_transport).
                'timeout': config.SSH_CONNECT_TIMEOUT,
                'banner_timeout': config.SSH_CONNECT_TIMEOUT,
                'auth_timeout': config.SSH_CONNECT_TIMEOUT,
                'transport_factory': login_transport(account, host, port, username),
                'look_for_keys': False,
                'allow_agent': False
            }

            if key_content:
                connect_kwargs['pkey'] = _load_private_key(key_content)
            elif key_path:
                connect_kwargs['key_filename'] = key_path
                if password:
                    connect_kwargs['passphrase'] = password
            elif password:
                connect_kwargs['password'] = password
            else:
                return None, "Either password or SSH key is required"

            connect_kwargs['sock'] = open_checked_socket(
                account, host, port, config.SSH_CONNECT_TIMEOUT)
            client.connect(**connect_kwargs)
            tune_transport(client)

            # Do NOT request SFTP during connection setup. The dual-pane S2S
            # File Transfer route uses this authenticated SSH connection's exec
            # channels and must work when sshd has no Subsystem sftp. The
            # single-session Files route opens SFTP lazily in get_sftp_client.
            with self.lock:
                if conn_id not in self.connections:
                    # The user's last page closed while this was connecting.
                    return None, "Connection has been closed"
                if revocation_count(user_id) != revocations:
                    # The account was locked or deleted meanwhile
                    # (ssh_manager.note_revocation).
                    return None, "Connection failed"
                record.update(server_position_used(client))
                record['client'] = client
                record['last_used'] = time.time()
                connected = True

            log_info(f"Temporary connection created: {conn_id}", user=username, host=f"{host}:{port}")
            return conn_id, None

        except paramiko.AuthenticationException as e:
            log_warning("Pool SSH authentication failed", host=f"{host}:{port}",
                        username=username, error=str(e))
            return None, "Authentication failed: Invalid username or password"
        except paramiko.BadHostKeyException as e:
            return None, HostKeyChanged(e, account, host, port)
        except TargetRefused as e:
            log_warning("SECURITY: SSH target refused for this account",
                        user=account.username, host=f"{host}:{port}", error=e.error)
            return None, e.error
        except paramiko.SSHException as e:
            # Keep the raw error in the server log only; a generic client message
            # avoids leaking remote details that could aid host/port scanning.
            log_warning("Pool SSH connection failed", host=f"{host}:{port}", error=str(e))
            return None, "SSH connection failed"
        except TimeoutError as e:
            log_warning("Pool SSH connection timed out", host=f"{host}:{port}", error=str(e))
            return None, "Connection timeout: Could not reach server"
        except Exception as e:
            log_error("Pool connection error", host=f"{host}:{port}", error=str(e))
            return None, "Connection failed"
        finally:
            if not connected:
                with self.lock:
                    self.connections.pop(conn_id, None)
                if client is not None:
                    client.close()

    def get_sftp_client(self, connection_id):
        """
        Get SFTP client for an existing temporary connection.
        Opens a NEW SFTP channel each time to avoid threading issues.

        The caller holds the connection's per-session SFTP Lock (see
        sftp_handler.get_any_sftp_client).

        Args:
            connection_id (str): Connection ID from create_connection

        Returns:
            tuple: (sftp_client or None, error: str or None)
        """
        with self.lock:
            if connection_id not in self.connections:
                return None, "Connection not found or expired"

            conn = self.connections[connection_id]

            client = conn['client']
            transport = client.get_transport()
            alive = transport is not None and transport.is_active()
            if alive:
                conn['last_used'] = time.time()
            else:
                del self.connections[connection_id]

        if not alive:
            client.close()
            from .sftp_handler import _close_sftp_cache_locked
            _close_sftp_cache_locked(connection_id, None)
            log_debug(f"Temporary connection closed: {connection_id}")
            return None, "Connection has been closed"

        # Opened OUTSIDE the pool lock: an SFTP open waits on the remote host,
        # and every user's quick connections share that lock.
        from .sftp_handler import open_bounded_sftp
        try:
            return open_bounded_sftp(client), None
        except Exception as e:
            return None, f"Failed to open SFTP channel: {str(e)}"

    def close_connection(self, connection_id):
        """
        Close a specific temporary connection.

        Args:
            connection_id (str): Connection ID to close

        Returns:
            bool: True if connection was closed, False if not found
        """
        with self.lock:
            conn = self.connections.pop(connection_id, None)
        if conn is None:
            return False
        self._close_detached({connection_id: conn})
        return True

    def _close_detached(self, detached):
        """
        Close connections already taken out of self.connections.

        Never called with self.lock held: an SFTP operation holds its
        per-session Lock and THEN asks for self.lock, so waiting for that Lock
        from under self.lock would leave both waiting for ever. The client goes
        first, because closing it is what ends such an operation.

        Args:
            detached (dict): connection ID -> its removed record
        """
        from .sftp_handler import close_sftp_cache
        for connection_id, conn in detached.items():
            try:
                if conn['client']:
                    conn['client'].close()
                close_sftp_cache(connection_id)
            except Exception as e:
                log_warning(f"Error closing connection", connection_id=connection_id, error=str(e))
            log_debug(f"Temporary connection closed: {connection_id}")

    def cleanup_expired(self):
        """
        Close all connections that have exceeded the cleanup interval.

        A connection something is running on is being used, however long ago
        that something began: a copy or an upload may take longer than the
        interval.

        Returns:
            int: Number of connections cleaned up
        """
        current_time = time.time()
        expired = {}

        with self.lock:
            for conn_id, conn in list(self.connections.items()):
                if conn['client'] is None or _in_use(conn_id, conn['client']):
                    conn['last_used'] = current_time
                elif current_time - conn['last_used'] > self.cleanup_interval:
                    expired[conn_id] = self.connections.pop(conn_id)

        self._close_detached(expired)
        if expired:
            log_info(f"Cleaned up {len(expired)} expired temporary connection(s)")

        return len(expired)

    def _cleanup_loop(self):
        """Background thread that periodically cleans up expired connections."""
        while True:
            time.sleep(60)
            try:
                self.cleanup_expired()
            except Exception as e:
                log_error(f"Error in cleanup loop", error=str(e))

    def get_connection_info(self, connection_id):
        """
        Get information about a connection.

        Args:
            connection_id (str): Connection ID

        Returns:
            dict or None: Connection info or None if not found
        """
        with self.lock:
            if connection_id not in self.connections:
                return None

            conn = self.connections[connection_id]
            return {
                'connection_id': connection_id,
                'host': conn['host'],
                'port': conn['port'],
                'username': conn['username'],
                'created_at': datetime.fromtimestamp(conn['created_at']).isoformat(),
                'last_used': datetime.fromtimestamp(conn['last_used']).isoformat(),
                'age_seconds': time.time() - conn['created_at'],
                'idle_seconds': time.time() - conn['last_used'],
                'user_id': conn['user_id']
            }

    def close_all_user_connections(self, user_id, which=lambda conn: True):
        """
        Close all connections for a specific user.

        Args:
            user_id (str): User ID
            which: Close only the records this says True for

        Returns:
            int: Number of connections closed
        """
        with self.lock:
            user_connections = {
                conn_id: self.connections.pop(conn_id)
                for conn_id, conn in list(self.connections.items())
                if conn['user_id'] == user_id and which(conn)
            }

        self._close_detached(user_connections)
        return len(user_connections)

    def __del__(self):
        """Cleanup when pool is destroyed."""
        with self.lock:
            connections, self.connections = self.connections, {}
        self._close_detached(connections)

temp_connection_pool = TemporaryConnectionPool()
