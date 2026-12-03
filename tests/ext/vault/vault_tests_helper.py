"""
Shared parts of the tests of tokeo.ext.vault: the test app on a yaml config
file, the vault section with its profiles, the key material set by
monkeypatch and the tokens made independently of the code under test.
"""

import os
import base64
import hashlib

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from tokeo.main import TokeoTest

# the env variables the profiles of VAULT_SECTION take their secrets from
MASTER_ENV = 'VAULT_TESTS_MASTER_KEY'
PASSPHRASE_ENV = 'VAULT_TESTS_PASSPHRASE'
PASSPHRASE = 'correct horse battery staple'
SALT = base64.b64encode(b'0123456789abcdef').decode()
# a low scrypt cost keeps the derivations of the tests fast
SCRYPT_COST = 16

# a master profile of type enc and a human profile of type scrypt
VAULT_SECTION = f"""
vault:
  profiles:
    master:
      type: enc
      env: {MASTER_ENV}
    human:
      type: scrypt
      env: {PASSPHRASE_ENV}
      salt: {SALT}
      cost: {SCRYPT_COST}
"""


class VaultTest(TokeoTest):
    """A test app with the vault extension, reading the given yaml config file."""

    class Meta:
        extensions = [
            'tokeo.ext.print',
            'tokeo.ext.vault',
        ]

    def __init__(self, config_file=None, **kw):
        super().__init__(config_files=[config_file] if config_file else [], **kw)


def create_test_key():
    # a fresh key of 32 bytes as base64url without padding, made without the
    # code under test
    return base64.urlsafe_b64encode(os.urandom(32)).rstrip(b'=').decode()


def set_secrets(monkeypatch):
    # set a fresh key in MASTER_ENV and PASSPHRASE in PASSPHRASE_ENV, return
    # the key
    key = create_test_key()
    monkeypatch.setenv(MASTER_ENV, key)
    monkeypatch.setenv(PASSPHRASE_ENV, PASSPHRASE)
    return key


def write_config(directory, text=''):
    # write VAULT_SECTION plus text as app.yaml into directory, return its path
    path = os.path.join(str(directory), 'app.yaml')
    with open(path, 'w') as f:
        f.write(VAULT_SECTION + text)
    return path


def _decode_key(key):
    # the 32 bytes of a key as base64url without padding
    return base64.urlsafe_b64decode(key + '=' * (-len(key) % 4))


def make_token(key, plaintext):
    # encrypt plaintext by AESGCM in the vault format, as the master profile would
    nonce = os.urandom(12)
    data = nonce + AESGCM(_decode_key(key)).encrypt(nonce, plaintext.encode(), b'v1.a256gcm')
    return 'v1.a256gcm.' + base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def open_token(key, token):
    # decrypt a token of the vault format by AESGCM, as the master profile would
    data = base64.urlsafe_b64decode(token.removeprefix('v1.a256gcm.') + '=' * (-len(token.removeprefix('v1.a256gcm.')) % 4))
    return AESGCM(_decode_key(key)).decrypt(data[:12], data[12:], b'v1.a256gcm').decode()


def make_scrypt_token(plaintext):
    # encrypt plaintext with a key derived by the scrypt of hashlib from
    # PASSPHRASE and SALT, as the human profile would
    raw = hashlib.scrypt(PASSPHRASE.encode(), salt=base64.b64decode(SALT), n=SCRYPT_COST, r=8, p=1, dklen=32)
    return make_token(base64.urlsafe_b64encode(raw).rstrip(b'=').decode(), plaintext)
