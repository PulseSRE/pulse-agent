"""Encryption for what Pulse keeps on a Slack user's behalf.

A stored OpenShift token is the person's credential: anyone who can read it
can act as them on the cluster. It is kept only AES-256-GCM encrypted, with a
key that lives in a Secret (``PULSE_AGENT_SLACK_TOKEN_KEY``, 32 bytes,
base64), never in the database. The associated data binds each ciphertext to
the row it was written for, so a token copied onto another Slack user's row
does not decrypt there.
"""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..config import get_settings

_NONCE_BYTES = 12


class TokenKeyError(RuntimeError):
    """The encryption key is missing or malformed: Slack sign-in cannot run."""


def _key() -> bytes:
    raw = get_settings().slack.token_key.get_secret_value().strip()
    if not raw:
        raise TokenKeyError("PULSE_AGENT_SLACK_TOKEN_KEY is not set")
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as e:
        raise TokenKeyError("PULSE_AGENT_SLACK_TOKEN_KEY is not valid base64") from e
    if len(key) != 32:
        raise TokenKeyError(f"PULSE_AGENT_SLACK_TOKEN_KEY must decode to 32 bytes, not {len(key)}")
    return key


def key_problem() -> str | None:
    """Why the key cannot be used, or None when it can."""
    try:
        _key()
    except TokenKeyError as e:
        return str(e)
    return None


def seal(plaintext: str, *, bound_to: str) -> bytes:
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + AESGCM(_key()).encrypt(nonce, plaintext.encode(), bound_to.encode())


def open_sealed(sealed: bytes, *, bound_to: str) -> str:
    """Decrypt; raises ``cryptography.exceptions.InvalidTag`` on tampering or the wrong row."""
    data = bytes(sealed)
    return AESGCM(_key()).decrypt(data[:_NONCE_BYTES], data[_NONCE_BYTES:], bound_to.encode()).decode()
