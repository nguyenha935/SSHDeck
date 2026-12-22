"""Where an SSH connection may go, and for which account.

Every account's connections leave from this server, so they arrive with the
server's place in its private networks: its LAN, its own loopback, its tailnet.
That place belongs to the operator. An account has it when an administrator
gave it (`private_network`); every other account reaches public addresses only.
"""

import ipaddress
import os
import re
import shutil
import socket
from dataclasses import dataclass

import config

from .audit_logger import log_info

_HOSTNAME_RE = re.compile(
    r'[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?'
    r'(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)*'
)
# An IPv6 zone is an interface name. ipaddress accepts any text after the %,
# spaces and line breaks included, and the host goes on into known_hosts.
_ZONE_RE = re.compile(r'[A-Za-z0-9_.-]{1,32}')

# Tailscale's own ranges. 100.64.0.0/10 is shared address space, which Python
# does not count as private.
_TAILNET = (ipaddress.ip_network('100.64.0.0/10'),
            ipaddress.ip_network('fd7a:115c:a1e0::/48'))
_NAT64 = ipaddress.ip_network('64:ff9b::/96')


class ErrorText(str):
    """An error text with `details`, for a page that words it in the reader's
    language."""

    def __new__(cls, text, **details):
        error = super().__new__(cls, text)
        error.details = details
        return error


INTERNAL_ADDRESS_ERROR = 'Connections to internal addresses are not allowed'
PRIVATE_NETWORK_ERROR = ErrorText(
    "Your account may not connect to this server's private network. "
    'An administrator can allow it in Settings, under Users.',
    code='private_network')


class TargetRefused(Exception):
    """This account may not connect there; `error` is the text for the reader."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


@dataclass(frozen=True)
class Account:
    """The account a connection is opened for: a copy of its row, because a
    wait on a host must not hold a database connection."""
    id: int
    username: str = ''
    is_admin: bool = False
    private_network: bool = False

    @classmethod
    def of(cls, user):
        return cls(user.id, user.username, bool(user.is_admin),
                   bool(user.private_network))

    @property
    def public_only(self):
        """Whether only public addresses are open to it."""
        return config.BLOCK_INTERNAL_SSH or not (self.is_admin or self.private_network)

    @property
    def refusal(self):
        """What a public_only account is told about any other address."""
        return INTERNAL_ADDRESS_ERROR if config.BLOCK_INTERNAL_SSH else PRIVATE_NETWORK_ERROR

    @property
    def known_hosts(self):
        """The host keys this account accepted; no other account's count."""
        return config.DATA_DIR / 'users' / f'user_{self.id}' / 'known_hosts'


def is_valid_host(host):
    """Whether `host` is a host name or an IP address."""
    if not isinstance(host, str):
        return False
    host = host.strip()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return bool(_HOSTNAME_RE.fullmatch(host))
    zone = getattr(address, 'scope_id', None)
    return zone is None or bool(_ZONE_RE.fullmatch(zone))


def _carried_ipv4(address):
    """The IPv4 address an IPv6 one stands for, or None."""
    if address.version == 4:
        return None
    if address in _NAT64:
        return ipaddress.ip_address(int(address) & 0xffffffff)
    return address.ipv4_mapped or address.sixtofour or (address.teredo or (0, None))[1]


def ip_is_internal(address, allow_tailnet=False):
    """True if an IP address is not a public one.

    Covers loopback (127.0.0.0/8, ::1), link-local (169.254.0.0/16 incl. the
    cloud metadata address 169.254.169.254, fe80::/10), RFC1918 / ULA private
    ranges, Tailscale's ranges, other reserved/multicast/unspecified space, and
    an IPv6 address that stands for any of them.
    `allow_tailnet` is for a Tailscale login, which has its own allowlist.
    """
    address = _carried_ipv4(address) or address
    if any(address in network for network in _TAILNET):
        return not allow_tailnet
    return (address.is_loopback or address.is_link_local or address.is_private
            or address.is_reserved or address.is_multicast or address.is_unspecified)


def is_internal_address(host, allow_tailnet=False):
    """Whether a host is, or a name resolves to, an internal address.

    EVERY address a name maps to is checked. This is the early answer for the
    form; the connection itself goes through open_checked_socket, which connects
    to the address it checked, so a name that changes in between gains nothing.
    """
    host = (host or '').strip()
    if not host:
        return False

    try:
        return ip_is_internal(ipaddress.ip_address(host), allow_tailnet)
    except ValueError:
        pass

    if host.lower() in ('localhost', 'localhost.localdomain', 'ip6-localhost'):
        return True

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        # Unresolvable name cannot reach an internal service; let the connect fail.
        return False
    return any(ip_is_internal(ipaddress.ip_address(info[4][0]), allow_tailnet)
               for info in infos)


def address_refusal(account, host, allow_tailnet=False):
    """Why `account` may not connect to `host`, or None. An account that may go
    anywhere costs no lookup."""
    if not account.public_only or not is_internal_address(host, allow_tailnet):
        return None
    return account.refusal


def open_checked_socket(account, host, port, timeout, allow_tailnet=False):
    """A TCP connection to `host` for an account that may reach public addresses
    only, or None for one that may go anywhere (the SSH client then connects by
    itself).

    The name is resolved once, and refused if ANY of its addresses is internal.
    The next address is tried when one does not answer.
    """
    if not account.public_only:
        return None
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if any(ip_is_internal(ipaddress.ip_address(info[4][0]), allow_tailnet)
           for info in infos):
        raise TargetRefused(account.refusal)
    failure = None
    for family, kind, protocol, _name, address in infos:
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(timeout)
            sock.connect(address)
            return sock
        except OSError as error:
            sock.close()
            failure = error
    raise failure or OSError(f'no address for {host}')


def split_known_hosts(user_ids):
    """Give each account its own copy of the host keys all accounts shared.

    Runs once: the shared file is set aside afterwards. A copy, not a fresh
    start, because an empty list accepts whatever key a host shows next.
    """
    shared = config.DATA_DIR / 'known_hosts'
    if not shared.exists():
        return
    for user_id in user_ids:
        own = Account(user_id).known_hosts
        if own.exists():
            continue
        own.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        copy = own.with_name('known_hosts.tmp')
        os.close(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        shutil.copyfile(shared, copy)
        os.replace(copy, own)
    os.replace(shared, shared.with_name('known_hosts.shared'))
    log_info("Host keys are now kept per account", accounts=len(user_ids))
