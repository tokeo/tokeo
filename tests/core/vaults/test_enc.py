"""
Tests for tokeo.core.vaults.enc: the AES-256-GCM handler in the vault format
v1.a256gcm with its key from an environment variable, the test vector of the
format, its round trips, a wrong key, changed payloads, each error of decrypt,
missing or invalid key material, create_key and the profile scaffold.
"""

import base64

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tokeo.core.vaults import TokeoVaultError
from tokeo.core.vaults.enc import EncVault, create_key

# the env variable the profiles of this file take their key from
ENV = 'VAULT_TESTS_ENC_KEY'
PROFILE = {'type': 'enc', 'env': ENV, 'name': 'master'}

# the test vector of the vault format, see tokeo/core/vaults/VAULT.md
VECTOR_KEY = bytes.fromhex('000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f')
VECTOR_KEY_ENV = 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8'
VECTOR_NONCE = bytes.fromhex('0f0e0d0c0b0a090807060504')
VECTOR_TEXT = 'lumenon'
VECTOR_PAYLOAD = 'v1.a256gcm.Dw4NDAsKCQgHBgUEyEXcOTW4wZIpyk37qQjo3YaP3XLutDU'


@pytest.fixture
def key(monkeypatch):
    """A fresh key, set in ENV for the test."""
    key = create_key()
    monkeypatch.setenv(ENV, key)
    return key


def _decode(text):
    # base64url without padding to bytes, independent of the code under test
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _encode(data):
    # bytes to base64url without padding, independent of the code under test
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def _seal(key, plaintext, nonce=b'\x01' * 12):
    # a payload made by AESGCM directly, as the vault format describes it
    return 'v1.a256gcm.' + _encode(nonce + AESGCM(_decode(key)).encrypt(nonce, plaintext, b'v1.a256gcm'))


def _flip(payload, index):
    # flip one bit of the data of payload at index and encode it again
    data = bytearray(_decode(payload.removeprefix('v1.a256gcm.')))
    data[index] ^= 0x01
    return 'v1.a256gcm.' + _encode(bytes(data))


# the test vector


def test_vector_decrypts(monkeypatch):
    """The payload of the test vector decrypts to lumenon with its key."""
    monkeypatch.setenv(ENV, VECTOR_KEY_ENV)
    assert EncVault().decrypt(PROFILE, VECTOR_PAYLOAD) == VECTOR_TEXT


def test_vector_encrypts_with_its_nonce(monkeypatch):
    """lumenon with the key and the nonce of the test vector gives its payload."""
    monkeypatch.setenv(ENV, VECTOR_KEY_ENV)
    # the nonce given instead of drawn, as the format asks for the tests
    monkeypatch.setattr('tokeo.core.vaults.enc.os.urandom', lambda size: VECTOR_NONCE)
    assert EncVault().encrypt(PROFILE, VECTOR_TEXT) == VECTOR_PAYLOAD


def test_vector_key_is_its_env_form():
    """The key of the test vector as base64url without padding is its env form."""
    assert _encode(VECTOR_KEY) == VECTOR_KEY_ENV


# encrypt and decrypt


@pytest.mark.parametrize('plaintext', ['s3cret', '', 'Umlaute äöüß €', 'x' * 10000], ids=['ascii', 'empty', 'unicode', 'long'])
def test_encrypt_decrypt_round_trip(key, plaintext):
    """A value encrypted with a key decrypts to the same value."""
    vault = EncVault()
    assert vault.decrypt(PROFILE, vault.encrypt(PROFILE, plaintext)) == plaintext


def test_encrypt_gives_the_vault_format(key):
    """The payload is v1.a256gcm. and nonce, ciphertext and tag AESGCM opens."""
    payload = EncVault().encrypt(PROFILE, 's3cret')
    assert payload.startswith('v1.a256gcm.')
    data = _decode(payload.removeprefix('v1.a256gcm.'))
    assert len(data) == 12 + len('s3cret') + 16
    assert AESGCM(_decode(key)).decrypt(data[:12], data[12:], b'v1.a256gcm') == b's3cret'


def test_encrypt_twice_gives_different_nonces(key):
    """The same value encrypted twice gives two payloads with different nonces."""
    vault = EncVault()
    first, second = (_decode(vault.encrypt(PROFILE, 's3cret').removeprefix('v1.a256gcm.')) for _ in range(2))
    assert first[:12] != second[:12]


def test_decrypt_a_payload_made_by_aesgcm(key):
    """A payload made by AESGCM with the key of the profile decrypts."""
    assert EncVault().decrypt(PROFILE, _seal(key, 's3cret'.encode())) == 's3cret'


def test_decrypt_with_a_wrong_key_fails(key, monkeypatch):
    """A payload decrypted with another key names the profile master."""
    vault = EncVault()
    payload = vault.encrypt(PROFILE, 's3cret')
    monkeypatch.setenv(ENV, create_key())
    with pytest.raises(TokeoVaultError) as err_info:
        vault.decrypt(PROFILE, payload)
    assert str(err_info.value) == "vault payload does not decrypt with the key of profile 'master'"


@pytest.mark.parametrize('index', [0, 12, -1], ids=['nonce', 'ciphertext', 'tag'])
def test_decrypt_a_changed_payload_fails(key, index):
    """A payload with one flipped bit fails like a wrong key."""
    payload = EncVault().encrypt(PROFILE, 's3cret')
    with pytest.raises(TokeoVaultError) as err_info:
        EncVault().decrypt(PROFILE, _flip(payload, index))
    assert str(err_info.value) == "vault payload does not decrypt with the key of profile 'master'"


def test_decrypt_with_another_aad_fails(key):
    """A payload sealed with the aad v2.a256gcm does not decrypt."""
    nonce = b'\x01' * 12
    payload = 'v1.a256gcm.' + _encode(nonce + AESGCM(_decode(key)).encrypt(nonce, b's3cret', b'v2.a256gcm'))
    with pytest.raises(TokeoVaultError, match="does not decrypt with the key of profile 'master'"):
        EncVault().decrypt(PROFILE, payload)


@pytest.mark.parametrize(
    'payload, error',
    [
        ('', 'unknown vault format'),
        ('gAAAAABnot-a-vault-value', 'unknown vault format'),
        ('v2.a256gcm.' + VECTOR_PAYLOAD.removeprefix('v1.a256gcm.'), 'unknown vault format'),
        (VECTOR_PAYLOAD + '=', 'vault payload is not base64url'),
        ('v1.a256gcm.AAAA+AAA', 'vault payload is not base64url'),
        ('v1.a256gcm.' + 'A' * 37, 'vault payload is not base64url'),
        (VECTOR_PAYLOAD[:-1] + 'V', 'vault payload is not base64url'),
        ('v1.a256gcm.', 'vault payload is too short'),
        ('v1.a256gcm.' + 'A' * 36, 'vault payload is too short'),
    ],
    ids=['empty', 'other_text', 'other_header', 'padding', 'other_char', 'length_mod_4_1', 'unused_bits', 'no_data', 'bytes_27'],
)
def test_decrypt_refuses_a_payload_that_breaks_the_format(monkeypatch, payload, error):
    """Each break of the format gives its own error of the format."""
    monkeypatch.setenv(ENV, VECTOR_KEY_ENV)
    with pytest.raises(TokeoVaultError) as err_info:
        EncVault().decrypt(PROFILE, payload)
    assert str(err_info.value) == error


def test_decrypt_refuses_bytes_that_are_no_utf8(key):
    """A payload whose text is no UTF-8 raises after the tag matched."""
    with pytest.raises(TokeoVaultError) as err_info:
        EncVault().decrypt(PROFILE, _seal(key, b'\xff\xfe'))
    assert str(err_info.value) == 'vault payload is no UTF-8 text'


# key material


@pytest.mark.parametrize('method', ['encrypt', 'decrypt'])
@pytest.mark.parametrize('profile', [{'type': 'enc'}, {'type': 'enc', 'env': ''}], ids=['no_env', 'empty_env'])
def test_profile_without_env_fails(method, profile):
    """A profile without an env name raises TokeoVaultError."""
    with pytest.raises(TokeoVaultError, match="^vault profile is missing the field 'env'$"):
        getattr(EncVault(), method)(profile, VECTOR_PAYLOAD)


@pytest.mark.parametrize('method', ['encrypt', 'decrypt'])
@pytest.mark.parametrize('value', [None, '', ' \t\r\n'], ids=['unset', 'empty', 'white_space'])
def test_unset_env_variable_fails(method, value, monkeypatch):
    """An unset, empty or white space only variable counts as not set."""
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)
    with pytest.raises(TokeoVaultError, match=f"^environment variable '{ENV}' is not set$"):
        getattr(EncVault(), method)(PROFILE, VECTOR_PAYLOAD)


@pytest.mark.parametrize('method', ['encrypt', 'decrypt'])
@pytest.mark.parametrize(
    'value',
    ['short', VECTOR_KEY_ENV + '=', VECTOR_KEY_ENV[:-1], VECTOR_KEY.hex(), 'x' * 43],
    ids=['short', 'padding', 'bytes_31', 'hex', 'unused_bits'],
)
def test_invalid_key_fails(method, value, monkeypatch):
    """A key that is no 32 bytes as base64url without padding raises."""
    monkeypatch.setenv(ENV, value)
    with pytest.raises(TokeoVaultError, match=f"^environment variable '{ENV}' must hold a key of 32 bytes as base64url$"):
        getattr(EncVault(), method)(PROFILE, VECTOR_PAYLOAD)


@pytest.mark.parametrize('space', [' ', '\t', '\r\n', ' \t\r\n '], ids=['space', 'tab', 'crlf', 'mixed'])
def test_white_space_around_key_and_payload_is_stripped(monkeypatch, space):
    """Spaces, tabs, CR and LF around key and payload are no part of them."""
    monkeypatch.setenv(ENV, space + VECTOR_KEY_ENV + space)
    assert EncVault().decrypt(PROFILE, space + VECTOR_PAYLOAD + space) == VECTOR_TEXT


def test_white_space_inside_the_payload_is_refused(monkeypatch):
    """A space inside the payload makes it no base64url."""
    monkeypatch.setenv(ENV, VECTOR_KEY_ENV)
    with pytest.raises(TokeoVaultError, match='^vault payload is not base64url$'):
        EncVault().decrypt(PROFILE, VECTOR_PAYLOAD[:20] + ' ' + VECTOR_PAYLOAD[20:])


# create_key


def test_create_key_gives_fresh_keys_of_32_bytes():
    """Two keys differ, each is 43 characters base64url for 32 bytes."""
    first, second = create_key(), create_key()
    assert first != second
    for key in (first, second):
        assert len(key) == 43 and len(_decode(key)) == 32 and _encode(_decode(key)) == key


# create


def test_build_scaffold_gives_an_enc_profile_with_a_fresh_key(monkeypatch):
    """create gives an enc profile on VAULT_<NAME>_KEY and a key that encrypts."""
    scaffold = EncVault().build_scaffold('my-app')
    assert scaffold['profile'] == {'type': 'enc', 'env': 'VAULT_MY_APP_KEY'}
    [secret] = scaffold['secrets']
    assert (secret['name'], secret['quoted']) == ('VAULT_MY_APP_KEY', False)
    monkeypatch.setenv('VAULT_MY_APP_KEY', secret['value'])
    vault = EncVault()
    assert vault.decrypt(scaffold['profile'], vault.encrypt(scaffold['profile'], 's3cret')) == 's3cret'


def test_build_scaffold_draws_a_new_key_each_time():
    """Two scaffolds of the same name get different keys."""
    vault = EncVault()
    assert vault.build_scaffold('a')['secrets'][0]['value'] != vault.build_scaffold('a')['secrets'][0]['value']
