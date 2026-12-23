"""A Tailscale of one's own, for each account.

An account signs SSHDeck in to its own tailnet (Settings, Tailscale) and reaches
the machines there through a `tailscaled` that only its connections use. The
tailnet of the server itself is another matter: see tailscale_ssh.py.

Each tailscaled is a child of this process in userspace networking mode. It
needs no privileges and adds no network interface; its files, the key of the
machine it is in that tailnet among them, are in the account's folder. It runs
while something uses it and is started again when needed.

Whoever owns a tailnet decides a good deal about the machines in it, and this
server must not become reachable that way: see SETTINGS and _Node.dial.
"""

import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import weakref
from contextlib import contextmanager
from pathlib import Path

import config

from .audit_logger import log_error, log_info, log_warning
from .ssh_target import ErrorText, TargetRefused, is_tailnet_address
from .storage_utils import atomic_write_json, storage_lock

# Without ShieldsUp a machine in the tailnet could open connections to this
# one, and userspace mode passes those on to the server's loopback. With
# RemoteConfig the tailnet's administrator could change the rest from there.
SETTINGS = {'WantRunning': True, 'ShieldsUp': True, 'RemoteConfig': False,
            'RunSSH': False, 'RunWebClient': False, 'RouteAll': False, 'CorpDNS': False}

START_SECONDS = 15
ANSWER_SECONDS = 10
SIGN_IN_SECONDS = 15 * 60
POLL_SECONDS = 2
IDLE_SECONDS = 5 * 60
MAX_ANSWER = 8 * 1024 * 1024
API_HOST = 'local-tailscaled.sock'

OFF = ErrorText('This server does not offer a Tailscale of your own.', code='tailscale_off')
BUSY = ErrorText('This server is running as many Tailscales as it may. Try again later.',
                 code='tailscale_busy')
NO_ANSWER = ErrorText('Tailscale did not answer. Try again.', code='tailscale_no_answer')
SIGNED_OUT = ErrorText('Your Tailscale login has ended. Sign in again in Settings, '
                       'under Tailscale.', code='tailscale_signed_out')


class NotReached(TargetRefused):
    """There is no connection through the account's own tailnet. `known` when
    the host is a machine there all the same."""
    known = False


class TailnetSocket(socket.socket):
    """A connection made by an account's tailscaled: this end is a Unix socket,
    the other one a machine in that account's tailnet."""


class _LocalAPI(http.client.HTTPConnection):
    """tailscaled's own API, which its command line uses too."""

    def __init__(self, path, timeout):
        super().__init__(API_HOST, timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class _Node:
    """The tailscaled of one account, while it runs."""

    def __init__(self, user_id):
        self.user_id = user_id
        self.folder = _folder(user_id)
        self.api = str(self.folder / 'tailscaled.sock')
        self.process = None
        self.leash = None
        self.holds = 0
        self.sockets = weakref.WeakSet()
        self.used = time.monotonic()
        # What the pages show while the account is signing in (_progress).
        self.waiting = None

    @property
    def alive(self):
        return self.process is not None and self.process.poll() is None

    @property
    def busy(self):
        return bool(self.holds or self.waiting
                    or any(sock.fileno() >= 0 for sock in self.sockets))

    def start(self):
        # Not `parents`: the folder of an account that was just deleted is gone.
        self.folder.mkdir(mode=0o700, exist_ok=True)
        Path(self.api).unlink(missing_ok=True)
        # Not this process's own environment, which holds SECRET_KEY. The pipe
        # is what ends tailscaled when this process dies without ending it.
        environment = {name: value for name, value in os.environ.items()
                       if name.lower() in ('path', 'http_proxy', 'https_proxy', 'no_proxy')}
        held, self.leash = os.pipe()
        try:
            self.process = subprocess.Popen(
                [shutil.which('tailscaled'), '--tun=userspace-networking', '--port=0',
                 f'--statedir={self.folder}', f'--socket={self.api}', '--no-logs-no-support'],
                # Without its cache of the tailnet: started from that, it says
                # it is running before Tailscale has told it which machines
                # there are.
                env={**environment, 'HOME': str(self.folder),
                     'TS_PARENT_DEATH_FD': str(held), 'TS_DISABLE_PORTMAPPER': 'true',
                     'TS_USE_CACHED_NETMAP': 'false'},
                cwd=self.folder, pass_fds=(held,), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            os.close(held)
        deadline = time.monotonic() + START_SECONDS
        while not os.path.exists(self.api):
            if not self.alive or time.monotonic() > deadline:
                raise OSError('tailscaled did not start')
            time.sleep(0.02)
        self.set(SETTINGS)

    def stop(self):
        if self.leash is not None:
            os.close(self.leash)
            self.leash = None
        if self.process is None:
            return
        self.process.terminate()
        deadline = time.monotonic() + 3
        while self.process.poll() is None:
            if time.monotonic() > deadline:
                self.process.kill()
            time.sleep(0.02)

    def ask(self, method, path, body=None):
        """One request of the LocalAPI: its answer, or None for an empty one."""
        connection = _LocalAPI(self.api, ANSWER_SECONDS)
        try:
            connection.request(method, f'/localapi/v0/{path}',
                               None if body is None else json.dumps(body))
            answer = connection.getresponse()
            text = answer.read(MAX_ANSWER + 1)
            if answer.status >= 300 or len(text) > MAX_ANSWER:
                raise OSError(f'status {answer.status}, {len(text)} bytes')
            return json.loads(text) if text else None
        except (OSError, ValueError, http.client.HTTPException) as error:
            log_warning("tailscaled did not answer", user_id=self.user_id,
                        request=path, error=str(error))
            raise NotReached(NO_ANSWER) from error
        finally:
            connection.close()

    def set(self, settings):
        self.ask('PATCH', 'prefs', {**settings, **{f'{name}Set': True for name in settings}})

    def status(self):
        """Its status, once it knows the tailnet or that it is in none."""
        deadline = time.monotonic() + START_SECONDS
        while True:
            status = self.ask('GET', 'status')
            if _joined(status) or status['BackendState'] in ('NeedsLogin', 'NeedsMachineAuth'):
                return status
            if time.monotonic() > deadline:
                raise NotReached(NO_ANSWER)
            time.sleep(0.1)

    def dial(self, machine, port, timeout):
        """A connection to a machine of the tailnet.

        Not with `tailscale nc`: for an address that is not in the tailnet it
        connects from the server's own network. tailscaled itself says that it
        would not, but does it too when the machine leaves the tailnet at the
        right moment, and the tailnet's owner chooses the moment and the address.
        So the connection counts only if it is not one of the server's.
        """
        address = machine['address']
        sock = TailnetSocket(socket.AF_UNIX)
        try:
            sock.settimeout(timeout)
            sock.connect(self.api)
            sock.sendall((f'POST /localapi/v0/dial HTTP/1.1\r\nHost: {API_HOST}\r\n'
                          'Connection: upgrade\r\nUpgrade: ts-dial\r\nContent-Length: 0\r\n'
                          f'Dial-Host: {address}\r\nDial-Port: {port}\r\n\r\n').encode())
            head = b''
            while not head.endswith(b'\r\n\r\n'):
                # Byte by byte: what comes after the head is the machine's.
                byte = sock.recv(1)
                if not byte or len(head) > 16384:
                    raise ConnectionError('tailscaled hung up')
                head += byte
            if b' 101 ' not in head.split(b'\r\n', 1)[0]:
                raise ConnectionError(f'no way to {address}:{port} in the tailnet')
            if self._left_by_the_server(address, port):
                log_warning("SECURITY: a connection for an account's tailnet left by the "
                            "server's own network and was closed",
                            user_id=self.user_id, address=f'{address}:{port}')
                raise ConnectionError(f'{address}:{port} is not in the tailnet')
        except BaseException:
            sock.close()
            raise
        self.sockets.add(sock)
        return sock

    def _left_by_the_server(self, address, port):
        """Whether tailscaled has a connection to `address` in the kernel, where
        the server's network is; those inside the tailnet are in tailscaled."""
        process = Path('/proc') / str(self.process.pid)
        wanted = (ipaddress.ip_address(address), int(port))
        found = {f'socket:[{fields[9]}]' for table in ('tcp', 'tcp6')
                 for fields in map(str.split, _table(process / 'net' / table))
                 if _kernel_address(fields[2]) == wanted}
        for descriptor in found and os.listdir(process / 'fd'):
            try:
                if os.readlink(process / 'fd' / descriptor) in found:
                    return True
            except FileNotFoundError:
                continue  # closed since the listing
        return False


def _table(path):
    """The rows of one of the kernel's tables; without IPv6 there is no tcp6."""
    return path.read_text().splitlines()[1:] if path.exists() else []


def _kernel_address(field):
    """`(address, port)` as /proc/net/tcp writes it: 32-bit words in this
    machine's byte order, in hexadecimal."""
    words, port = field.split(':')
    words = [int(words[at:at + 8], 16) for at in range(0, len(words), 8)]
    address = ipaddress.ip_address(struct.pack(f'={len(words)}I', *words))
    return getattr(address, 'ipv4_mapped', None) or address, int(port, 16)


# The running ones by account id. _registry guards the table, storage_lock an
# account's own start and stop, which take longer.
_nodes = {}
_registry = threading.Lock()


def _lock(user_id):
    return storage_lock(f'tailscale:{user_id}')


def _folder(user_id):
    return config.DATA_DIR / 'users' / f'user_{user_id}' / 'tailscale'


def available():
    """Whether accounts of this server can have a Tailscale of their own."""
    return (config.USER_TAILSCALE_MAX > 0 and sys.platform == 'linux'
            and shutil.which('tailscaled') is not None)


def _make_room():
    """Leave room for one more tailscaled, at the cost of the one that has been
    unused for longest. The caller holds _registry."""
    while len(_nodes) >= config.USER_TAILSCALE_MAX:
        unused = [node for node in _nodes.values() if node.process and not node.busy]
        if not unused:
            raise NotReached(BUSY)
        node = min(unused, key=lambda node: node.used)
        del _nodes[node.user_id]
        node.stop()


@contextmanager
def _in_use(user_id):
    """The account's tailscaled, started if it is not running, and kept running
    for the length of the block."""
    if not available():
        raise NotReached(OFF)
    with _lock(user_id):
        with _registry:
            node = _nodes.get(user_id)
            if node is not None and not node.alive:
                del _nodes[user_id]
                node.stop()
                node = None
            if node is None:
                _make_room()
                node = _nodes[user_id] = _Node(user_id)
            node.holds += 1
        try:
            if node.process is None:
                node.start()
        except (OSError, NotReached) as error:
            with _registry:
                _nodes.pop(user_id, None)
            node.stop()
            log_error("tailscaled could not be started", user_id=user_id, error=str(error))
            raise NotReached(NO_ANSWER) from error
    try:
        yield node
    finally:
        node.holds -= 1
        node.used = time.monotonic()


def stop(user_id):
    """End the account's tailscaled, and with it every connection through it."""
    with _lock(user_id):
        with _registry:
            node = _nodes.pop(user_id, None)
        if node is not None:
            node.stop()


def stop_unused():
    """End each tailscaled nothing has used for a while; called every minute."""
    with _registry:
        for user_id, node in list(_nodes.items()):
            if node.process is None:
                continue  # starting
            if node.alive and node.busy:
                node.used = time.monotonic()
            elif not node.alive or time.monotonic() - node.used > IDLE_SECONDS:
                if not node.alive:
                    log_warning("tailscaled ended by itself", user_id=user_id,
                                status=node.process.returncode)
                del _nodes[user_id]
                node.stop()


def _saved(user_id):
    """What was last seen of the account's tailnet, or None without one."""
    try:
        return json.loads((_folder(user_id) / 'tailnet.json').read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return None


def _joined(status):
    """Whether tailscaled is in a tailnet and knows its machines. It is
    'Starting' until something connects through it, which works by then."""
    return (status['BackendState'] in ('Starting', 'Running')
            and (status.get('Self') or {}).get('InNetworkMap', False))


def _save(node, status):
    """Keep what the pages show of the tailnet, for while tailscaled rests."""
    before = _saved(node.user_id)
    if _joined(status):
        own = status['Self']
        user = (status.get('User') or {}).get(str(own.get('UserID'))) or {}
        suffix = (status.get('MagicDNSSuffix') or '').lower()
        now = {
            'account': user.get('LoginName', ''),
            'hostname': _name(own, suffix),
            'suffix': suffix,
            'signed_out': False,
            'machines': sorted(_machines(status, suffix),
                               key=lambda machine: (not machine['online'], machine['name'])),
        }
    elif before is not None:
        now = {**before, 'signed_out': True}
    else:
        return
    if now != before:
        atomic_write_json(node.folder / 'tailnet.json', now)


def _name(peer, suffix):
    """A machine's name in its tailnet; in full for one shared from another."""
    full = (peer.get('DNSName') or peer.get('HostName') or '').rstrip('.').lower()[:253]
    return full.removesuffix(f'.{suffix}') if suffix else full


def _machines(status, suffix):
    for peer in (status.get('Peer') or {}).values():
        addresses = [address for address in peer.get('TailscaleIPs') or []
                     if is_tailnet_address(address)]
        if addresses:
            yield {'name': _name(peer, suffix), 'address': addresses[0],
                   'addresses': addresses,
                   'online': bool(peer.get('Online') and not peer.get('Expired')),
                   # Its Tailscale lets in who the tailnet's rules let in.
                   'ssh': bool(peer.get('sshHostKeys'))}


def _find(saved, host):
    """The machine `host` names: by name, by full name or by address."""
    if saved is None:
        return None
    host = host.strip().rstrip('.').lower()
    for machine in saved['machines']:
        if host in (machine['name'], f"{machine['name']}.{saved['suffix']}",
                    *machine['addresses']):
            return machine
    return None


def may_have(user_id, host):
    """Whether `host` can be a machine in a tailnet the account is signed in to,
    without asking tailscaled: a tailnet address, a name of Tailscale's, or one
    without a dot."""
    host = host.strip().rstrip('.').lower()
    return ((is_tailnet_address(host) or '.' not in host and ':' not in host
             or host.endswith('.ts.net'))
            and is_signed_in(user_id))


def is_signed_in(user_id):
    return available() and (_folder(user_id) / 'tailnet.json').exists()


def connect(user_id, host, port, timeout):
    """A connection to `host` in the account's own tailnet. NotReached when it
    has no such machine or cannot be asked, OSError when the machine does not
    answer."""
    known = _find(_saved(user_id), host) is not None
    try:
        with _in_use(user_id) as node:
            status = node.status()
            _save(node, status)
            if not _joined(status):
                raise NotReached(SIGNED_OUT)
            machine = _find(_saved(user_id), host)
            known = machine is not None
            if not known:
                raise NotReached(ErrorText(f'{host} is not a machine in your Tailscale.',
                                           code='tailscale_absent', host=host))
            return node.dial(machine, port, timeout)
    except NotReached as failure:
        failure.known = known
        raise


# ── what the account's pages show and do ────────────────────────────────────

def describe(user_id):
    """The account's Tailscale, for its own pages."""
    if not available():
        return {'state': 'unavailable'}
    node = _nodes.get(user_id)
    saved = _saved(user_id)
    if node is not None and node.waiting:
        now = node.waiting
    elif saved is None:
        now = {'state': 'off'}
    else:
        now = {'state': 'signed_out' if saved['signed_out'] else 'on'}
    return {**now,
            'account': saved['account'] if saved else '',
            'hostname': saved['hostname'] if saved else '',
            'suffix': saved['suffix'] if saved else '',
            'machines': saved['machines'] if saved else []}


def _tell(user_id):
    from . import socketio
    socketio.emit('tailscale_changed', describe(user_id), room=f'user_{user_id}')


def refresh(user_id):
    """Ask tailscaled again what is in the tailnet."""
    with _in_use(user_id) as node:
        _save(node, node.status())
    return describe(user_id)


def sign_in(user_id, username):
    """Begin to sign SSHDeck in to the account's tailnet. What it returns has the
    address of the login page; the pages are told when the login is done."""
    hostname = re.sub(r'[^a-z0-9]+', '-', f'sshdeck-{username}'.lower()).strip('-')[:63]
    with _in_use(user_id) as node, storage_lock(f'tailscale-login:{user_id}'):
        node.set({'Hostname': hostname})
        status = node.status()
        if node.waiting is None:
            if status['BackendState'] == 'NeedsLogin':
                node.ask('POST', 'login-interactive')
            deadline = time.monotonic() + START_SECONDS
            while not _joined(status) and _progress(status) is None:
                if time.monotonic() > deadline:
                    raise NotReached(NO_ANSWER)
                time.sleep(0.2)
                status = node.ask('GET', 'status')
            if _joined(status):
                _save(node, status)
            else:
                node.waiting = _progress(status)
                threading.Thread(target=_await_sign_in, args=(node, username),
                                 daemon=True).start()
    return describe(user_id)


def _progress(status):
    """What a sign-in waits for: the login on Tailscale's page, or the tailnet's
    administrator to let the machine in. None while that page has no address."""
    if status['BackendState'] == 'NeedsMachineAuth':
        return {'state': 'approval'}
    address = status.get('AuthURL') or ''
    return {'state': 'signing_in', 'login': address} if address.startswith('https://') else None


def _await_sign_in(node, username):
    deadline = time.monotonic() + SIGN_IN_SECONDS
    while True:
        time.sleep(POLL_SECONDS)
        if not (node.waiting and node.alive and _nodes.get(node.user_id) is node):
            return  # done, called off or ended
        try:
            status = node.ask('GET', 'status')
            if _joined(status):
                _save(node, status)
                node.waiting = None
                log_info("An account connected its own Tailscale", user=username)
            elif time.monotonic() > deadline:
                cancel_sign_in(node.user_id)
            elif _progress(status) in (None, node.waiting):
                continue
            else:
                node.waiting = _progress(status)
        except (NotReached, OSError):
            continue  # signed out meanwhile, or no answer this time
        _tell(node.user_id)


def cancel_sign_in(user_id):
    """Stop waiting for the login. An account that was signed in before is back
    where it was; otherwise nothing is kept."""
    if _saved(user_id) is None:
        sign_out(user_id)
    else:
        stop(user_id)


def sign_out(user_id):
    """Sign SSHDeck out of the account's tailnet and erase what it kept of it.
    Tailscale goes on listing the machine, as expired. False when it could not be
    told, and the machine has not expired there."""
    told = _saved(user_id) is None
    if not told or user_id in _nodes:
        try:
            with _in_use(user_id) as node:
                node.waiting = None
                if node.status()['BackendState'] != 'NeedsLogin':
                    node.ask('POST', 'logout')
                    told = True
        except NotReached:
            pass
    stop(user_id)
    try:
        shutil.rmtree(_folder(user_id))
    except FileNotFoundError:
        pass
    return told
