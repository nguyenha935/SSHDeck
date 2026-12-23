"""Stands in for `tailscaled` in tests/test_user_tailscale.py.

It speaks the part of the LocalAPI the app uses, as tailscaled 1.104 does. The
tailnets are in world.json next to it, by account id, and may change while it
runs:

    {"2": {"visited": true, "machines": {"nas": {"ip": "100.101.4.7", "port": 40022}}}}

A connection to 100.101.4.7 goes to this machine's own port 40022, whatever port
was asked for. What it was started with and told goes to log.jsonl.

Started again it needs a moment to learn the tailnet from Tailscale. Until then
it has no state or, with its cache, is running in a tailnet without machines.
"""
import argparse
import http.server
import json
import os
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).parent
SUFFIX = 'tail0123.ts.net'

options = argparse.ArgumentParser()
for name in ('--tun', '--port', '--statedir', '--socket'):
    options.add_argument(name, required=True)
options.add_argument('--no-logs-no-support', action='store_true', required=True)
options = options.parse_args()
state_file = Path(options.statedir) / 'tailscaled.state'
account = Path(options.statedir).parent.name.removeprefix('user_')
asked_to_sign_in = []
knows_the_tailnet = time.monotonic() + (0.3 if state_file.exists() else 0)
has_cache = os.environ.get('TS_USE_CACHED_NETMAP') != 'false'
connected = threading.Event()


def note(**entry):
    with open(HERE / 'log.jsonl', 'a', encoding='utf-8') as log:
        log.write(json.dumps({'account': account, **entry}) + '\n')


def world():
    return json.loads((HERE / 'world.json').read_text()).get(account, {})


def backend_state():
    tailnet = world()
    if asked_to_sign_in and tailnet.get('visited'):
        state_file.write_text('signed in')
        asked_to_sign_in.clear()
    if tailnet.get('ended') or not state_file.exists():
        return 'NeedsLogin'
    if time.monotonic() < knows_the_tailnet:
        return 'Running' if has_cache else 'NoState'
    if tailnet.get('unapproved'):
        return 'NeedsMachineAuth'
    return 'Running' if connected.is_set() else 'Starting'


def status():
    state = backend_state()
    answer = {'BackendState': state, 'MagicDNSSuffix': '', 'Self': {}, 'Peer': None, 'User': None,
              'AuthURL': 'https://login.tailscale.com/a/0123' if asked_to_sign_in else ''}
    if state in ('Starting', 'Running'):
        answer.update(
            MagicDNSSuffix=SUFFIX, User={'7': {'LoginName': 'an@example.com'}},
            Self={'UserID': 7, 'DNSName': f'sshdeck-an.{SUFFIX}.', 'InNetworkMap': True,
                  'TailscaleIPs': ['100.101.4.1']},
            Peer=None if time.monotonic() < knows_the_tailnet else {f'nodekey:{name}': {
                'DNSName': f"{name if '.' in name else f'{name}.{SUFFIX}'}.",
                'TailscaleIPs': [machine['ip']], 'Online': machine.get('online', True),
                **({'sshHostKeys': ['ssh-ed25519 AAAA']} if machine.get('ssh') else {}),
            } for name, machine in world().get('machines', {}).items()})
    return answer


class Answer(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def reply(self, code, body=b'', **headers):
        self.send_response(code)
        for name, value in headers.items():
            self.send_header(name.replace('_', '-'), value)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200, json.dumps(status()).encode())

    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        note(prefs=body)
        self.reply(200, b'{}')

    def do_POST(self):
        what = self.path.rsplit('/', 1)[1]
        note(post=what)
        if what == 'login-interactive':
            asked_to_sign_in.append(True)
        elif what == 'logout':
            state_file.unlink(missing_ok=True)
        elif what == 'dial':
            return self.dial(self.headers['Dial-Host'], int(self.headers['Dial-Port']))
        self.reply(204)

    def dial(self, address, port):
        self.close_connection = True
        connected.set()
        tailnet = world()
        machine = next((machine for machine in tailnet.get('machines', {}).values()
                        if machine['ip'] == address and not machine.get('gone')), None)
        if tailnet.get('leaks'):
            # The real one does this when a machine leaves at the right moment.
            target = (address, port)
        elif machine is None:
            return self.reply(200, Dial_Self='true', Dial_Addr=f'{address}:{port}')
        else:
            target = ('127.0.0.1', machine['port'])
        try:
            far = socket.create_connection(target, 5)
        except OSError as error:
            return self.reply(502, f'dial failure: {error}'.encode())
        far.settimeout(None)
        # The head and what the machine says first in one piece, as it can come.
        self.connection.sendall(
            b'HTTP/1.1 101 Switching Protocols\r\nConnection: upgrade\r\n'
            b'Upgrade: ts-dial\r\n\r\n' + far.recv(4096))
        back = threading.Thread(target=relay, args=(far, self.connection))
        back.start()
        relay(self.connection, far)
        back.join()

    def log_message(self, *_args):
        pass


def relay(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    for end in (source, target):
        try:
            end.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def end_with_the_parent():
    os.read(int(os.environ['TS_PARENT_DEATH_FD']), 1)
    os._exit(1)


threading.Thread(target=end_with_the_parent, daemon=True).start()
note(started=sys.argv[1:], environment=sorted(os.environ))
if (HERE / 'broken').exists():
    sys.exit(3)
Server(options.socket, Answer).serve_forever()
