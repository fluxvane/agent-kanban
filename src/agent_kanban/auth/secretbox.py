"""AES-GCM seal/open for secrets stored at rest (Jira OAuth tokens).

Key ring: `KANBAN_ENCRYPTION_KEYS` (or `[crypto] keys` in config.toml) is a
comma-separated list of `kid:urlsafe_b64(32-byte-key)` entries. `kid` matches
`[a-z0-9]{1,16}` and must be unique. The FIRST entry encrypts; every entry
decrypts, so rotating a key means prepending a new kid and keeping the old ones
until all stored blobs are re-sealed.

Blob format: `v1:<kid>:<urlsafe_b64(nonce12‖ciphertext‖tag16)>`. The AAD binds a
blob to its context (e.g. `jira:<user>:refresh`); opening with different AAD
fails authentication.

`enabled()` is fail-closed: True only when the ring parses AND `cryptography`
imports; every other path returns False so callers can disable the feature
cleanly. Nothing here ever logs or returns key material.
"""

import base64
import binascii
import os
import re

from agent_kanban import config

KID_RE = re.compile(r"[a-z0-9]{1,16}")
B64_RE = re.compile(r"[A-Za-z0-9_\-]+={0,2}")
NONCE_LEN = 12
KEY_LEN = 32


class SecretboxError(Exception):
    """Fixed-message failure for seal/open/config problems — never carries key material."""


def _aesgcm():
    """Lazy import (like storage.db._import_psycopg): `cryptography` is a [server] extra."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as e:  # pragma: no cover - environment dependent
        raise SecretboxError("cryptography is not installed: pip install 'agent-kanban[server]'") from e
    return AESGCM


def keys_setting():
    """Raw configured key-ring string ('' when unset)."""
    return (config.setting("crypto", "keys", "", env="KANBAN_ENCRYPTION_KEYS", cast=None) or "").strip()


def _b64decode(s):
    """urlsafe base64, tolerating unpadded input."""
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def keys():
    """Parse the key ring into an ordered {kid: key-bytes} dict; first entry is active.

    Raises SecretboxError when unset or malformed (bad kid shape, bad base64,
    wrong key length, duplicate kid).
    """
    raw = keys_setting()
    if not raw:
        raise SecretboxError("encryption keys not configured")
    ring = {}
    for entry in raw.split(","):
        entry = entry.strip()
        kid, sep, b64 = entry.partition(":")
        if not sep or not KID_RE.fullmatch(kid):
            raise SecretboxError("encryption keys malformed")
        if kid in ring:
            raise SecretboxError("encryption keys malformed: duplicate kid")
        if not B64_RE.fullmatch(b64):
            raise SecretboxError("encryption keys malformed")
        try:
            key = _b64decode(b64)
        except (binascii.Error, ValueError):
            raise SecretboxError("encryption keys malformed")
        if len(key) != KEY_LEN:
            raise SecretboxError("encryption keys malformed")
        ring[kid] = key
    if not ring:
        raise SecretboxError("encryption keys not configured")
    return ring


def enabled():
    """True only when the ring parses AND cryptography imports — fail closed otherwise."""
    try:
        _aesgcm()
        keys()
    except Exception:
        return False
    return True


def seal(plain, aad):
    """Encrypt `plain` (str) bound to `aad` (str) under the ring's first key."""
    aesgcm = _aesgcm()
    ring = keys()
    kid, key = next(iter(ring.items()))
    nonce = os.urandom(NONCE_LEN)
    ct = aesgcm(key).encrypt(nonce, plain.encode("utf-8"), aad.encode("utf-8"))
    return f"v1:{kid}:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def open_(blob, aad):
    """Decrypt a `seal()` blob bound to `aad`; every failure raises SecretboxError
    with the same fixed message so callers cannot distinguish error kinds."""
    try:
        version, kid, b64 = blob.split(":", 2)
        if version != "v1":
            raise ValueError
        raw = _b64decode(b64)
        if len(raw) < NONCE_LEN + 16:  # nonce + GCM tag: an empty secret is exactly this long
            raise ValueError
        key = keys()[kid]
        return _aesgcm()(key).decrypt(raw[:NONCE_LEN], raw[NONCE_LEN:], aad.encode("utf-8")).decode("utf-8")
    except SecretboxError:
        raise
    except Exception:
        raise SecretboxError("cannot open sealed secret") from None
