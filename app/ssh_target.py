"""Where an SSH connection may go, and for which account.

Every account's connections leave from this server, so they arrive with the
server's place in its private networks: its LAN, its own loopback, its tailnet.
That place belongs to the operator. An account has it when an administrator
gave it (`private_network`); every other account reaches public addresses only.

An account can also have a tailnet of its own (user_tailscale.py). A host in that
one is reached through it, whatever the account may do in the server's networks.
"""

import ipaddress
import re
import socket
from dataclasses import dataclass, field

import config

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


# How many times something was taken from each account: its access (locked or
# deleted) or a right. A connection can take many seconds to open, and closing
# what is registered does not reach one still on its way: its Account holds the
# count from before, and it is dropped if the count moved before it is ready.
_revocations = {}


def revocation_count(user_id):
    return _revocations.get(str(user_id), 0)


def note_revocation(user_id):
    """Drop this account's connections that are still being opened. The caller
    holds ssh_manager.sessions_lock."""
    _revocations[str(user_id)] = revocation_count(user_id) + 1


@dataclass(frozen=True)
class Account:
    """The account a connection is opened for: a copy of its row, because a
    wait on a host must not hold a database connection."""
    id: int
    username: str = ''
    is_admin: bool = False
    private_network: bool = False
    revocations: int = field(default=0, compare=False)

    @classmethod
    def of(cls, user):
        """The count first and the row again after it: whatever is taken away
        meanwhile shows in one of the two."""
        from .models import db
        revocations = revocation_count(user.id)
        db.session.refresh(user)
        user.get_data_dir()  # known_hosts goes there
        return cls(user.id, user.username, bool(user.is_admin),
                   bool(user.private_network), revocations)

    @property
    def revoked(self):
        """Whether something was taken from the account since."""
        return revocation_count(self.id) != self.revocations

    @property
    def trusted(self):
        """Whether an administrator gave it the server's private network."""
        return self.is_admin or self.private_network

    @property
    def public_only(self):
        """Whether only public addresses are open to it."""
        return config.BLOCK_INTERNAL_SSH or not self.trusted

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


def is_tailnet_address(host):
    """Whether `host` is written as an address of Tailscale's."""
    address = _address(host)
    return address is not None and any(address in network for network in _TAILNET)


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
            or address.is_reserved or address.is_multicast or address.is_unspecified
            or getattr(address, 'is_site_local', False))


def is_inside(address, own, allow_tailnet=False):
    """Whether a connection from this machine's `own` address to `address` uses
    the machine's place in its networks.

    A public address can do that too: the machine's own, which no firewall in
    front of it covers from here, and with IPv6 every machine on its link.
    """
    address, own = _carried_ipv4(address) or address, _carried_ipv4(own) or own
    if allow_tailnet and any(address in network for network in _TAILNET):
        return False
    return (ip_is_internal(address) or address == own
            or (address.version == own.version == 6
                and int(address) >> 64 == int(own) >> 64))


def _own_address_towards(family, target):
    """The address a connection to `target` leaves from. Connecting a datagram
    socket asks the routing table and sends nothing."""
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        probe.connect(target)
        return ipaddress.ip_address(probe.getsockname()[0])


def _address(host):
    """The IP address `host` is written as, or None for a name."""
    try:
        return ipaddress.ip_address(host.strip())
    except ValueError:
        return None


def _is_local_name(account, host, allow_tailnet):
    """Whether a name can only mean something inside: one without a dot. An
    account without the private network is told so before any lookup, or it could
    learn which machines there are."""
    return not account.trusted and not allow_tailnet and '.' not in host.strip().rstrip('.')


def address_refusal(account, host, allow_tailnet=False):
    """Why `account` may not connect to `host`, or None as far as that shows
    without a lookup: the caller holds a database connection, and a name server
    may take its time. open_checked_socket gives the full answer."""
    from . import user_tailscale
    if user_tailscale.may_have(account.id, host):
        return None
    return _server_refusal(account, host, allow_tailnet)


def _server_refusal(account, host, allow_tailnet):
    """address_refusal for a connection from the server's own networks."""
    if not account.public_only:
        return None
    address = _address(host)
    refused = (_is_local_name(account, host, allow_tailnet) if address is None
               else ip_is_internal(address, allow_tailnet))
    return account.refusal if refused else None


def open_checked_socket(account, host, port, timeout, allow_tailnet=False,
                        shared_login_refusal=None):
    """A connection to `host`: through the account's own tailnet when the host is
    in it, else a TCP connection for an account that may reach public addresses
    only, or None for one that may go anywhere (the SSH client then connects by
    itself).

    `shared_login_refusal` is why a Tailscale login may not use the server's own
    identity: then only the account's own tailnet is left.

    The name is resolved once, and refused if ANY of its addresses is internal.
    The next address is tried when one does not answer.
    """
    from . import user_tailscale
    refusal = shared_login_refusal or _server_refusal(account, host, allow_tailnet)
    if user_tailscale.may_have(account.id, host):
        try:
            return user_tailscale.connect(account.id, host, port, timeout)
        except user_tailscale.NotReached as failure:
            if failure.known or refusal:
                raise
    if refusal:
        raise TargetRefused(refusal)
    if not account.public_only:
        return None
    if _address(host) is None and not account.trusted and not allow_tailnet:
        # As a full name: the server's own search domain is the operator's.
        host = host.strip().rstrip('.') + '.'
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for family, _kind, _protocol, _name, target in infos:
        address = ipaddress.ip_address(target[0])
        if not ip_is_internal(address, allow_tailnet):
            try:
                own = _own_address_towards(family, target)
            except OSError:
                continue  # no way there: the connect below fails too
            if not is_inside(address, own, allow_tailnet):
                continue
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
