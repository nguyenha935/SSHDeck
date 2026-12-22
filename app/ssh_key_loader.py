"""Private-key parsing shared by terminal and temporary SSH connections."""

import io

import paramiko
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

# Testing the primes of an RSA key stops the whole server: 0.2 s at 4096 bits,
# 3 s at 8192.
MAX_RSA_BITS = 4096

_INVALID = 'Unsupported or invalid private key format'


class UnsupportedPrivateKeyError(paramiko.SSHException):
    """Raised when key material is invalid or unsupported."""


class _UntestedRSAKey(paramiko.RSAKey):
    """Read as Paramiko reads one, without testing the primes."""

    def _decode_key(self, data):
        pkformat, data = data
        try:
            if pkformat == self._PRIVATE_KEY_FORMAT_ORIGINAL:
                key = serialization.load_der_private_key(
                    data, password=None, unsafe_skip_rsa_key_validation=True)
            elif pkformat == self._PRIVATE_KEY_FORMAT_OPENSSH:
                n, e, d, iqmp, p, q = self._uint32_cstruct_unpack(data, 'iiiiii')
                key = rsa.RSAPrivateNumbers(
                    p=p, q=q, d=d, dmp1=d % (p - 1), dmq1=d % (q - 1), iqmp=iqmp,
                    public_numbers=rsa.RSAPublicNumbers(e=e, n=n),
                ).private_key(unsafe_skip_rsa_key_validation=True)
            else:
                self._got_bad_key_format_id(pkformat)
        except (ValueError, TypeError, ArithmeticError, UnsupportedAlgorithm) as exc:
            raise paramiko.SSHException(str(exc))
        if not isinstance(key, rsa.RSAPrivateKey):
            raise paramiko.SSHException(_INVALID)
        self.key = key


_SUPPORTED_KEY_CLASSES = (
    ('RSA', _UntestedRSAKey),
    ('Ed25519', paramiko.Ed25519Key),
    ('ECDSA', paramiko.ECDSAKey),
)


def _parse_private_key(key_content):
    if not isinstance(key_content, str) or not key_content.strip():
        raise UnsupportedPrivateKeyError(_INVALID)

    if 'BEGIN DSA PRIVATE KEY' in key_content:
        raise UnsupportedPrivateKeyError(
            'DSA private keys are not supported; use Ed25519, ECDSA, or RSA'
        )

    password_required = False
    for key_type, key_class in _SUPPORTED_KEY_CLASSES:
        try:
            key = key_class.from_private_key(io.StringIO(key_content))
            return key, key_type
        except paramiko.PasswordRequiredException:
            password_required = True
        except paramiko.SSHException:
            continue

    if password_required:
        raise paramiko.PasswordRequiredException(
            'Passphrase-encrypted private keys are not supported'
        )

    raise UnsupportedPrivateKeyError(_INVALID)


def load_private_key(key_content):
    """Return a supported Paramiko private key, one that was tested when it was
    stored."""
    key, _key_type = _parse_private_key(key_content)
    return key


def identify_private_key(key_content):
    """Return the normalized supported key type."""
    _key, key_type = _parse_private_key(key_content)
    return key_type


def _test_rsa(key):
    numbers = key.private_numbers()
    n = numbers.public_numbers.n
    if n.bit_length() > MAX_RSA_BITS:
        raise UnsupportedPrivateKeyError(
            f'RSA keys over {MAX_RSA_BITS} bits are not supported')
    # The primes are tested before anything compares them with n, so their own
    # size decides how long that takes.
    if (max(numbers.p, numbers.q).bit_length() > MAX_RSA_BITS // 2
            or numbers.p * numbers.q != n):
        raise UnsupportedPrivateKeyError(_INVALID)
    try:
        numbers.private_key()
    except ValueError:
        raise UnsupportedPrivateKeyError(_INVALID) from None


def verify_new_private_key(key_content):
    """Return the type of a key about to be stored, once its numbers are proven."""
    key, key_type = _parse_private_key(key_content)
    if key_type == 'RSA':
        _test_rsa(key.key)
    return key_type
