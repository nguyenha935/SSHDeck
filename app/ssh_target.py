"""Where an SSH connection may go: the host check and the internal-address rule."""

import ipaddress
import re
import socket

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


INTERNAL_ADDRESS_ERROR = 'Connections to internal addresses are not allowed'


class InternalAddressError(Exception):
    """BLOCK_INTERNAL_SSH refused the address a name resolved to."""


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


def ip_is_internal(address, allow_tailnet=False):
    """True if an IP address is non-public and therefore off-limits when
    BLOCK_INTERNAL_SSH is enabled.

    Covers loopback (127.0.0.0/8, ::1), link-local (169.254.0.0/16 incl. the
    cloud metadata address 169.254.169.254, fe80::/10), RFC1918 / ULA private
    ranges, Tailscale's ranges, and other reserved/multicast/unspecified space.
    `allow_tailnet` is for a Tailscale login, which has its own allowlist.
    """
    address = getattr(address, 'ipv4_mapped', None) or address
    if any(address in network for network in _TAILNET):
        return not allow_tailnet
    return (address.is_loopback or address.is_link_local or address.is_private
            or address.is_reserved or address.is_multicast or address.is_unspecified)


def is_internal_address(host, allow_tailnet=False):
    """Whether a host is, or a name resolves to, an internal address.

    EVERY address a name maps to is checked. This is the early answer for the
    form; the connection itself goes through open_public_socket, which connects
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


def open_public_socket(host, port, timeout, allow_tailnet=False):
    """A TCP connection to `host`, resolved once and refused if ANY of its
    addresses is internal. The next address is tried when one does not answer."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if any(ip_is_internal(ipaddress.ip_address(info[4][0]), allow_tailnet)
           for info in infos):
        raise InternalAddressError(host)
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
