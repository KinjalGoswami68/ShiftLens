"""
Encryption of stored secrets and, from phase B, of stored text (AES-256-GCM in the app, before
anything reaches the database).

The key is SHIFTLENS_DATA_KEY (Render -> Environment only): 32 random bytes, URL-safe base64.
It never goes into the database, the repo or a log. Losing it makes the encrypted values
unreadable, so the owner keeps an offline copy.

Format of a stored value: "enc1:" + base64(12-byte nonce + ciphertext + 16-byte tag).
Each value is bound to where it belongs (`context`, e.g. "bot_settings.slack_webhook:12"), so an
encrypted value copied into another bot's row does not decrypt there.

What this protects against: someone who gets the database (a leaked copy, the table editor, a
query that reads rows) without the key. It does not protect against someone with the key: the
service and whoever controls the Render environment can decrypt.
"""

import base64
import os
import secrets

PREFIX = "enc1:"


class KeyMissing(RuntimeError):
    """SHIFTLENS_DATA_KEY is not set (or not 32 bytes)."""


def _key():
    raw = os.environ.get("SHIFTLENS_DATA_KEY", "").strip()
    if not raw:
        raise KeyMissing("SHIFTLENS_DATA_KEY is not set")
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except ValueError as e:
        raise KeyMissing("SHIFTLENS_DATA_KEY is not valid base64") from e
    if len(key) != 32:
        raise KeyMissing("SHIFTLENS_DATA_KEY must be 32 bytes")
    return key


def available():
    try:
        _key()
        return True
    except KeyMissing:
        return False


def encrypt(plaintext, context):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_key()).encrypt(nonce, plaintext.encode("utf-8"), context.encode("utf-8"))
    return PREFIX + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt(value, context):
    """Plain text of a stored value. A value without the prefix is returned as is (stored before
    encryption existed)."""
    if value is None or not value.startswith(PREFIX):
        return value
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    blob = base64.urlsafe_b64decode(value[len(PREFIX):])
    return AESGCM(_key()).decrypt(blob[:12], blob[12:], context.encode("utf-8")).decode("utf-8")


def new_key():
    """A fresh key in the expected format (for the owner to run locally, never on the server)."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
