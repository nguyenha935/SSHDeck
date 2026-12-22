"""What one account may cost everybody else on the server: the time a key takes
to test, the answers it never reads, the lines it leaves in the audit view."""
import base64
import logging
import queue
import time
import types

import paramiko
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import config
from app import audit_logger, key_manager, page_queue, socket_events, socketio
from app.auth import register_user
from app.models import User
from app.ssh_key_loader import (UnsupportedPrivateKeyError, load_private_key,
                                verify_new_private_key)

# Primes anyone can write down, so a key of any size costs its sender nothing.
PRIME_2203, PRIME_4253, PRIME_11213 = 2 ** 2203 - 1, 2 ** 4253 - 1, 2 ** 11213 - 1

FORMATS = [serialization.PrivateFormat.TraditionalOpenSSL,
           serialization.PrivateFormat.OpenSSH]


def _pem(written_as, p, q, e=65537):
    d = pow(e, -1, (p - 1) * (q - 1))
    return rsa.RSAPrivateNumbers(
        p=p, q=q, d=d, dmp1=d % (p - 1), dmq1=d % (q - 1), iqmp=pow(q, -1, p),
        public_numbers=rsa.RSAPublicNumbers(e=e, n=p * q),
    ).private_key(unsafe_skip_rsa_key_validation=True).private_bytes(
        serialization.Encoding.PEM, written_as, serialization.NoEncryption()).decode()


def _pem_as_given(*numbers):
    """The same file whatever its numbers are, which no library writes."""
    def tagged(tag, body):
        size = len(body).to_bytes((len(body).bit_length() + 7) // 8, 'big')
        return tag + (size if len(body) < 128 else bytes([0x80 | len(size)]) + size) + body

    der = tagged(b'\x30', b''.join(
        tagged(b'\x02', number.to_bytes(number.bit_length() // 8 + 1, 'big'))
        for number in numbers))
    return ('-----BEGIN RSA PRIVATE KEY-----\n' + base64.encodebytes(der).decode()
            + '-----END RSA PRIVATE KEY-----\n')


@pytest.fixture(scope='module')
def numbers():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048).private_numbers()


@pytest.mark.parametrize('written_as', FORMATS)
def test_a_large_rsa_key_is_refused_before_its_primes_are_tested(written_as):
    pem = _pem(written_as, PRIME_4253, PRIME_2203)
    started = time.monotonic()
    with pytest.raises(UnsupportedPrivateKeyError, match='over 4096 bits'):
        verify_new_private_key(pem)
    assert time.monotonic() - started < 0.5


def test_a_prime_larger_than_its_key_is_refused_before_it_is_tested(numbers):
    """In a key of 2048 bits, this one stopped the whole server for 30 s."""
    public = numbers.public_numbers
    rest = numbers.dmp1, numbers.dmq1, numbers.iqmp
    given = _pem_as_given(0, public.n, public.e, numbers.d, numbers.p, numbers.q, *rest)
    assert verify_new_private_key(given) == 'RSA', 'the file is well formed'
    for p, q in ((PRIME_11213, numbers.q), (numbers.p, PRIME_11213)):
        pem = _pem_as_given(0, public.n, public.e, numbers.d, p, q, *rest)
        assert len(pem) < key_manager.MAX_KEY_LENGTH
        started = time.monotonic()
        with pytest.raises(UnsupportedPrivateKeyError, match='invalid'):
            verify_new_private_key(pem)
        assert time.monotonic() - started < 0.5


@pytest.mark.parametrize('written_as', FORMATS)
def test_a_new_rsa_key_is_tested_and_a_stored_one_is_not(written_as, numbers):
    good = _pem(written_as, numbers.p, numbers.q)
    assert verify_new_private_key(good) == 'RSA'
    key = load_private_key(good)
    assert key.verify_ssh_sig(b'data', paramiko.Message(
        key.sign_ssh_data(b'data', 'rsa-sha2-256').asbytes()))

    composite = _pem(written_as, 2 ** 1023 + 1, numbers.q)
    with pytest.raises(UnsupportedPrivateKeyError):
        verify_new_private_key(composite)
    assert isinstance(load_private_key(composite), paramiko.RSAKey)


@pytest.fixture
def signed_in(app):
    """A page of an ordinary account, on the test client."""
    user, error = register_user('ordinary', 'ordinary-pass-1')
    assert error is None
    http = app.test_client()
    http.post('/login', data={'username': 'ordinary', 'password': 'ordinary-pass-1'})
    page = socketio.test_client(app, flask_test_client=http)
    page.get_received()
    page.user_id = User.query.filter_by(username='ordinary').one().id
    return page


@pytest.mark.parametrize('other_limit', ['check_rate_limit', 'check_socket_rate_limit'])
def test_an_account_and_an_address_store_only_so_many_keys_a_minute(
        signed_in, monkeypatch, other_limit):
    tested, refused = [], []
    monkeypatch.setattr(socket_events, other_limit, lambda *_a: False)
    monkeypatch.setattr(key_manager, 'verify_new_private_key',
                        lambda content: tested.append(content) or 'RSA')
    monkeypatch.setattr(socket_events, 'log_rate_limit_exceeded',
                        lambda *args, **kwargs: refused.append((args, kwargs)))
    for _ in range(12):
        signed_in.emit('upload_key', {'name': 'k', 'key_content': 'x'})
    answers = [event['name'] for event in signed_in.get_received()]
    assert len(tested) == answers.count('key_uploaded') == 10
    assert answers.count('error') == len(refused) == 2
    assert refused[0][0][0] == 'upload_key' and refused[0][1] == {'user': 'ordinary'}


@pytest.mark.parametrize('event, payload', [
    ('get_notepad', ()), ('upload_key', ('not a dict',)), ('upload_key', ({}, {})),
])
def test_every_answer_is_counted(signed_in, monkeypatch, event, payload):
    counted = []
    monkeypatch.setattr('app.decorators.keep_within_limit',
                        lambda server, user_id: counted.append((server, user_id)))
    signed_in.emit(event, *payload)
    assert signed_in.get_received()
    assert counted == [(socketio, signed_in.user_id)]


def _packet(size=0):
    return types.SimpleNamespace(data='x' * size)


@pytest.fixture
def pages(app):
    """Pages of one account with the queues this server gives its pages."""
    room, sockets, closed = {}, {}, []
    server = types.SimpleNamespace(
        eio=types.SimpleNamespace(sockets=sockets),
        leave_room=lambda sid, _room: room.pop(sid),
        manager=types.SimpleNamespace(
            get_participants=lambda _ns, _room: list(room.items())))

    def add(name, waiting):
        page = types.SimpleNamespace(
            queue=socketio.server.eio.create_queue(), closing=False, closed=False,
            close=lambda **_kwargs: closed.append(name))
        for size in waiting:
            page.queue.put(_packet(size))
        room[f'sid-{name}'], sockets[name] = name, page
        return page

    return types.SimpleNamespace(
        add=add, closed=closed, room=room, check=lambda: page_queue.keep_within_limit(
            types.SimpleNamespace(server=server, start_background_task=(
                lambda task, **kwargs: task(**kwargs))), 1))


MB = 1024 * 1024
LIMIT_MB = page_queue.ACCOUNT_LIMIT // MB


def test_the_page_that_takes_nothing_is_closed_and_the_others_stay(pages):
    asleep = pages.add('asleep', [MB] * (LIMIT_MB - 3))
    pages.add('awake', [MB])
    pages.check()
    assert pages.closed == []
    asleep.queue.put(_packet(3 * MB))
    pages.check()
    assert pages.closed == ['asleep']
    assert asleep.queue.held() and asleep.queue.empty(), 'freed at once'
    assert pages.room == {'sid-awake': 'awake'}


def test_many_pages_share_one_limit(pages):
    for name in range(20):
        pages.add(name, [2 * MB])
    pages.check()
    assert 20 - len(pages.closed) == (LIMIT_MB - 1) // 2


def test_an_open_file_of_the_largest_size_fits(pages):
    pages.add('editor', [6 * config.MAX_EDITOR_FILE_SIZE - 2 * page_queue.PACKET_OVERHEAD])
    pages.check()
    assert pages.closed == []


def test_what_is_being_sent_is_counted_and_little_of_it_leaves_at_once(app):
    """A page can leave its requests unread too: what was taken for them is no
    longer in the queue."""
    waiting = socketio.server.eio.create_queue()
    for _ in range(40):
        waiting.put(_packet(100_000))
    full = waiting.held()

    def batch():
        taken = [waiting.get(timeout=1)]
        while True:
            try:
                taken.append(waiting.get(block=False))
            except queue.Empty:
                return len(taken)

    assert batch() == 11
    assert waiting.held() == full, 'the first batch may still be on its way'
    assert batch() == 11
    assert waiting.held() == full * 29 // 40, 'and has left once more is asked for'


def test_what_a_source_repeats_leaves_one_line_a_minute(monkeypatch):
    lines = []
    monkeypatch.setattr(audit_logger, '_repeats', audit_logger.InMemoryRateLimiter())
    for level in ('info', 'warning'):
        monkeypatch.setattr(audit_logger.audit_logger, level, lines.append)
    for host in range(50):
        audit_logger.log_rate_limit_exceeded('login', '198.51.100.7')
        audit_logger.log_rate_limit_exceeded('login', f'2001:db8:1:2::{host:x}')
    assert len(lines) == 2
    audit_logger.log_rate_limit_exceeded('login', '198.51.100.8')
    audit_logger.log_rate_limit_exceeded('register', '198.51.100.7')
    audit_logger.log_rate_limit_exceeded('login', '198.51.100.7', user='somebody')
    assert len(lines) == 5
    for user in ('somebody', 'somebody', 'another'):
        audit_logger.log_logout(user, '198.51.100.7')
    assert len(lines) == 7


def test_every_entry_can_be_found_whatever_came_after_it(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_logger, 'LOGS_DIR', tmp_path)
    formatter = audit_logger.StructuredFormatter()

    def line(level, message):
        return formatter.format(logging.LogRecord(
            'security_audit', level, '', 0, message, (), None)) + '\n'

    with open(tmp_path / 'security_audit.log', 'w', encoding='utf-8') as log:
        log.write(line(logging.WARNING, 'LOGIN_SUCCESS | user=Nguy\u1ec5n "A"'))
        log.write('{"level": "WARNING", broken\n')
        log.writelines(line(logging.INFO, f'KEY_UPLOAD_FAILED | {n} "level": "WARNING"')
                       for n in range(25_000))

    def found(**query):
        page = audit_logger.read_audit_logs(**query)
        return page['total'], [entry['message'] for entry in page['items']]

    first = 'LOGIN_SUCCESS | user=Nguy\u1ec5n "A"'
    for q in ('login_success', 'nguy\u1ec5n "a"', 'NGUY\u1ec4N', '"message": "LOGIN_SUCCESS'):
        assert found(q=q) == (1, [first])
    assert found(level='warning') == (2, [first])
    assert found(q='nguy\u1ec5n', level='INFO') == (0, [])
    total, newest = found(limit=2)
    assert total == 25_002 and [text.split()[2] for text in newest] == ['24999', '24998']
    assert found(offset=24_999, limit=50)[1][-1] == first
    assert found(offset=30_000) == (25_002, [])
