# The vault format

Version 1, the format every implementation of the vault follows: the cli
(TypeScript), lumenon (Go) and tokeo (Python). A value that one of them writes,
every other one reads.

<br/>

## 1. The value

A secret in a config file of tokeo, or as the value of an environment variable
that overrides one:

```yaml
password: !vault:<profile> <payload>
```

```
TOKEO_DB_PASSWORD="!vault:<profile> <payload>"
```

The profile names the key material (section 3), the payload is the encrypted
text:

```
v1.a256gcm.<data>
```

| Part | Content |
| --- | --- |
| ```v1``` | the version of the format |
| ```a256gcm``` | the algorithm: AES-256-GCM (NIST SP 800-38D) |
| ```<data>``` | base64url of ```nonce ‖ ciphertext ‖ tag``` |

- ```nonce```: 12 bytes, new and random for every encryption (CSPRNG of the
  platform).
- ```ciphertext```: the text as UTF-8, encrypted; as long as the text, also 0
  bytes.
- ```tag```: 16 bytes, the authentication tag of GCM.
- Associated data (AAD): the 10 bytes of the ASCII text ```v1.a256gcm```. A
  payload with another header does not decrypt with this one.

base64url as in RFC 4648 section 5: the alphabet ```A-Z a-z 0-9 - _```, without
padding ```=```. A reader refuses another character, padding, a length that
leaves 1 character over (length mod 4 = 1) and unused bits that are not 0, so
every payload has exactly one form.

<br/>

## 2. Encrypt and decrypt

Encrypt:

1. key: the 32 bytes of the profile (section 3)
2. nonce: 12 random bytes
3. ```ciphertext ‖ tag``` = AES-256-GCM(key, nonce, plaintext UTF-8, aad
   ```v1.a256gcm```)
4. payload: ```v1.a256gcm.``` + base64url(nonce ‖ ciphertext ‖ tag)

Decrypt, after spaces, tabs, CR and LF before and after the payload are
stripped; they are no characters of base64url, so no part of the data is lost:

1. the payload starts with ```v1.a256gcm.```, else ```unknown vault format```
2. data: base64url of the rest, else ```vault payload is not base64url```
3. at least 28 bytes (12 nonce, 16 tag), else ```vault payload is too short```
4. nonce: the first 12 bytes, tag: the last 16, ciphertext: the bytes between
5. AES-256-GCM open with the key and aad ```v1.a256gcm```; a wrong key and a
   changed payload give the same error
   ```vault payload does not decrypt with the key of profile '<profile>'```
6. the bytes are valid UTF-8, else ```vault payload is no UTF-8 text```

Every error gives exit code 2. No implementation shows the key, the passphrase
or a part of the text in an error. In tokeo each error is a
```TokeoVaultError```.

<br/>

## 3. The key of a profile

| Type | Variable of the environment | Key |
| --- | --- | --- |
| ```enc``` | a key, 32 bytes as base64url without padding (43 characters), like ```VAULT_EASY_KEY``` | the 32 bytes |
| ```scrypt``` | a passphrase, like ```VAULT_PROD_PASSPHRASE``` | scrypt(passphrase UTF-8, salt, N, r, p, 32 bytes) |
| ```plain``` | none | no encryption, the value as it is, counts as secret |

scrypt as in RFC 7914 with the fields of the profile:

| Field | Content | Default |
| --- | --- | --- |
| ```salt``` | at least 16 bytes, base64 (RFC 4648 section 4, with padding) | none, required |
| ```cost``` | N, a power of two | 16384 |
| ```block_size``` | r | 8 |
| ```parallelization``` | p | 1 |

A profile without the field ```env``` gives
```vault profile is missing the field 'env'```. A ```scrypt``` profile without
a salt gives ```scrypt vault profile is missing the field 'salt'```, one whose
salt is no base64 of at least 16 bytes or whose cost N is no power of two gives
```scrypt vault profile has an invalid salt or cost```.

The key of an ```enc``` profile is stripped of spaces, tabs, CR and LF before
and after, like the payload. The passphrase of a ```scrypt``` profile is taken
exactly as it stands in the variable, as UTF-8: no stripping, no normalization.
A space at its end can be wanted, and an ```é``` written as one character or as
```e``` plus an accent gives two different keys. A passphrase read from a file
must therefore not end with a line break, else every value fails with
```vault payload does not decrypt with the key of profile '<profile>'```.

A variable that is empty, for a key also after the stripping, counts as not
set: ```environment variable '<name>' is not set```.
A key that is no 32 bytes as base64url without padding gives
```environment variable '<name>' must hold a key of 32 bytes as base64url```.

The key comes only from a variable of the process, never from a file. A
profile in the config names the variable, it never holds the key.

```yaml
vault:
  profiles:
    easy:
      type: enc
      env: VAULT_EASY_KEY
    prod:
      type: scrypt
      env: VAULT_PROD_PASSPHRASE
      salt: MmEZBlUsC/NETOEsIHEg+w==
```

<br/>

## 4. Test vectors

Every implementation checks these vectors in its tests, the nonce given instead
of drawn.

```
key        000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f (hex)
key (env)  AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8
nonce      0f0e0d0c0b0a090807060504 (hex)
text       lumenon
payload    v1.a256gcm.Dw4NDAsKCQgHBgUEyEXcOTW4wZIpyk37qQjo3YaP3XLutDU
```

<br/>

## 5. Rules for an implementation

- AES-256-GCM, scrypt and the random bytes only from the library of the
  platform: Go ```crypto/aes```, ```crypto/cipher```, ```crypto/rand``` and
  ```golang.org/x/crypto/scrypt```; TypeScript ```node:crypto```; Python
  ```cryptography``` (```AESGCM```, ```Scrypt```).
- A nonce is never chosen by hand, only in the tests.
- One key encrypts at most 2^32 values (the limit of random 96-bit nonces), far
  more than an environment holds.
- Another algorithm or a change of the layout is a new header (```v1.<other>```
  or ```v2.…```), never a change of ```v1.a256gcm```.
