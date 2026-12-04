"""
Built-in ```enc``` vault handler for Tokeo applications.

Encrypts and decrypts values with AES-256-GCM in the vault format
```v1.a256gcm``` (see ```tokeo.core.vaults```), using a 32 byte key taken from
an environment variable named by the profile. This is the base handler; other
handlers (for example ```scrypt```) reuse its AES-GCM core and only change how
the key is obtained.

A profile for this handler:

```yaml
vault:
  profiles:
    master:
      type: enc
      env: VAULT_MASTER_KEY
```

"""

import os
import re
import base64

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tokeo.core.vaults import TokeoVault, TokeoVaultError

#: The header of the vault format, also the associated data of the encryption
FORMAT_HEADER = 'v1.a256gcm'
#: The prefix of an encrypted value
FORMAT_PREFIX = FORMAT_HEADER + '.'
#: The length of the key in bytes, AES-256
KEY_BYTES = 32
#: The length of the nonce in bytes, new for each encryption
NONCE_BYTES = 12
#: The length of the authentication tag in bytes
TAG_BYTES = 16
# base64url without padding, the form of key and payload
_BASE64URL = re.compile(r'[A-Za-z0-9_-]*')


def _encode_base64url(data):
    # base64url without padding
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def _decode_base64url(text):
    # base64url without padding in its one form, None for anything else: no
    # other character, no padding, no length mod 4 of 1, no unused bit set
    if not isinstance(text, str) or not _BASE64URL.fullmatch(text) or len(text) % 4 == 1:
        return None
    data = base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    return data if _encode_base64url(data) == text else None


class EncVault(TokeoVault):
    """
    AES-256-GCM vault handler that reads a 32 byte key from the environment.

    The profile names an environment variable (```env```) holding the key as
    base64url without padding, as produced by ```vault create```.

    """

    def _get_key(self, profile):
        # the key lives in the environment, never in the config, so an
        # encrypted file alone is useless without the runtime secret
        name = profile.get('env')
        if not name:
            raise TokeoVaultError("vault profile is missing the field 'env'")
        # white space before or after the key is no part of it, and an empty
        # variable counts as not set
        value = os.environ.get(name, '').strip(' \t\r\n')
        if not value:
            raise TokeoVaultError(f'environment variable {name!r} is not set')
        key = _decode_base64url(value)
        if key is None or len(key) != KEY_BYTES:
            # vault rules exception: the error names no value, no key part leaks
            raise TokeoVaultError(f'environment variable {name!r} must hold a key of 32 bytes as base64url')
        return key

    def encrypt(self, profile, plaintext):
        """
        Encrypt a plaintext string into a ```v1.a256gcm``` value.

        ### Args

        - **profile** (dict): The vault profile selecting the key
        - **plaintext** (str): The value to encrypt

        ### Returns

        - **str**: The encrypted value to store as a ```!vault``` value

        """
        # a new random nonce for each value, never twice with one key
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(self._get_key(profile)).encrypt(nonce, plaintext.encode(), FORMAT_HEADER.encode())
        return FORMAT_PREFIX + _encode_base64url(nonce + sealed)

    def decrypt(self, profile, ciphertext):
        """
        Decrypt a ```v1.a256gcm``` value back into plaintext.

        ### Args

        - **profile** (dict): The vault profile selecting the key
        - **ciphertext** (str): The encrypted value to decrypt

        ### Returns

        - **str**: The decrypted plaintext

        ### Raises

        - **TokeoVaultError**: If the value breaks the vault format, does not
            decrypt with the key or is no UTF-8 text

        """
        # the steps of the vault format, each with its own error
        # vault rules exception: the errors of the vault format name no value,
        # no part of a secret leaks
        if not isinstance(ciphertext, str):
            raise TokeoVaultError('unknown vault format')
        # white space before or after the value is no part of it
        ciphertext = ciphertext.strip(' \t\r\n')
        if not ciphertext.startswith(FORMAT_PREFIX):
            raise TokeoVaultError('unknown vault format')
        data = _decode_base64url(ciphertext.removeprefix(FORMAT_PREFIX))
        if data is None:
            raise TokeoVaultError('vault payload is not base64url')
        if len(data) < NONCE_BYTES + TAG_BYTES:
            raise TokeoVaultError('vault payload is too short')
        # a wrong key and a changed payload fail alike
        try:
            plaintext = AESGCM(self._get_key(profile)).decrypt(data[:NONCE_BYTES], data[NONCE_BYTES:], FORMAT_HEADER.encode())
        except InvalidTag:
            raise TokeoVaultError(f'vault payload does not decrypt with the key of profile {profile.get("name")!r}')
        try:
            return plaintext.decode()
        except UnicodeDecodeError:
            raise TokeoVaultError('vault payload is no UTF-8 text')

    def build_scaffold(self, name):
        """
        Build an ```enc``` profile scaffold with a fresh key.

        The key is the secret for an ```enc``` profile and belongs in the
        environment, never in the config, so it is reported for the
        ```VAULT_<NAME>_KEY``` variable the profile points to.

        ### Args

        - **name** (str): The profile name to scaffold

        ### Returns

        - **dict**: The profile fields and the env variable holding the key

        """
        env = self._format_env_name(name, 'KEY')
        return {
            'profile': {'type': 'enc', 'env': env},
            'secrets': [{'name': env, 'value': create_key(), 'quoted': False}],
        }


def create_key():
    """
    Create a fresh random key of 32 bytes as base64url without padding.

    ### Returns

    - **str**: A new key, suitable as an ```enc``` profile secret

    """
    return _encode_base64url(os.urandom(KEY_BYTES))
