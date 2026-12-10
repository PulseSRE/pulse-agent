"""Which Slack user is which OpenShift user, and their pending sign-in links.

Two tables (migration 046):

- ``slack_link_states``: one row per sign-in link Pulse sent. The link's
  secret is kept only as its SHA-256, bound to one Slack team and user, valid
  for ``LINK_TTL_SECONDS`` and claimed once, atomically, at the callback.
- ``slack_identities``: one row per signed-in Slack user, with their token
  (and, for external OIDC, refresh token) encrypted (``crypto.py``).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass

from ..db import get_database
from . import crypto

LINK_TTL_SECONDS = 600


@dataclass(frozen=True)
class PendingLink:
    team_id: str
    slack_user_id: str
    code_verifier: str


@dataclass(frozen=True)
class Identity:
    team_id: str
    slack_user_id: str
    username: str
    auth_mode: str
    access_token: str
    refresh_token: str | None
    expires_at: int
    linked_at: int

    def expired(self, now: float | None = None, *, leeway: int = 60) -> bool:
        return bool(self.expires_at) and (now or time.time()) >= self.expires_at - leeway


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def _row_key(team_id: str, slack_user_id: str, field: str) -> str:
    return f"slack:{team_id}:{slack_user_id}:{field}"


def code_challenge(verifier: str) -> str:
    """PKCE S256 challenge for a verifier (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def create_link(team_id: str, slack_user_id: str, *, now: float | None = None) -> tuple[str, str]:
    """A new sign-in link for one Slack user. Returns (state, code_verifier).

    The state goes in the link; only its hash is stored. Older unused links
    for the same user stay valid until they expire, so a person who asks
    twice can use either.
    """
    now = int(now or time.time())
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    sealed = crypto.seal(verifier, bound_to=_row_key(team_id, slack_user_id, "pkce"))
    db = get_database()
    with db.transaction():
        db.execute("DELETE FROM slack_link_states WHERE expires_at < ?", (now - LINK_TTL_SECONDS,))
        db.execute(
            "INSERT INTO slack_link_states (state_hash, team_id, slack_user_id, code_verifier, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_state_hash(state), team_id, slack_user_id, sealed, now, now + LINK_TTL_SECONDS),
        )
    return state, verifier


def peek_link(state: str, *, now: float | None = None) -> PendingLink | None:
    """The link behind a state if it is still usable, without claiming it.

    Used by ``/slack/oauth/start``, which Slack itself fetches to unfurl the
    link: claiming there would spend the link before the person clicks it.
    """
    now = int(now or time.time())
    row = get_database().fetchone(
        "SELECT team_id, slack_user_id, code_verifier FROM slack_link_states"
        " WHERE state_hash = ? AND used_at IS NULL AND expires_at > ?",
        (_state_hash(state), now),
    )
    return _pending(row) if row else None


def claim_link(state: str, *, now: float | None = None) -> PendingLink | None:
    """Spend a link, once. None when unknown, expired or already used."""
    now = int(now or time.time())
    db = get_database()
    with db.transaction():
        cur = db.execute(
            "UPDATE slack_link_states SET used_at = ?"
            " WHERE state_hash = ? AND used_at IS NULL AND expires_at > ?"
            " RETURNING team_id, slack_user_id, code_verifier",
            (now, _state_hash(state), now),
        )
        row = cur.fetchone()
        cols = [d[0] for d in cur.description] if row else []
    return _pending(dict(zip(cols, row))) if row else None


def _pending(row: dict) -> PendingLink:
    team_id, user_id = row["team_id"], row["slack_user_id"]
    verifier = crypto.open_sealed(row["code_verifier"], bound_to=_row_key(team_id, user_id, "pkce"))
    return PendingLink(team_id=team_id, slack_user_id=user_id, code_verifier=verifier)


def save_identity(
    team_id: str,
    slack_user_id: str,
    *,
    username: str,
    auth_mode: str,
    access_token: str,
    refresh_token: str | None,
    expires_at: int,
    now: float | None = None,
) -> None:
    now = int(now or time.time())
    access = crypto.seal(access_token, bound_to=_row_key(team_id, slack_user_id, "access"))
    refresh = (
        crypto.seal(refresh_token, bound_to=_row_key(team_id, slack_user_id, "refresh")) if refresh_token else None
    )
    db = get_database()
    with db.transaction():
        db.execute(
            "INSERT INTO slack_identities (team_id, slack_user_id, username, auth_mode, access_token, refresh_token,"
            " expires_at, linked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (team_id, slack_user_id) DO UPDATE SET username = EXCLUDED.username,"
            " auth_mode = EXCLUDED.auth_mode, access_token = EXCLUDED.access_token,"
            " refresh_token = EXCLUDED.refresh_token, expires_at = EXCLUDED.expires_at,"
            " linked_at = EXCLUDED.linked_at",
            (team_id, slack_user_id, username, auth_mode, access, refresh, expires_at, now),
        )


def get_identity(team_id: str, slack_user_id: str) -> Identity | None:
    row = get_database().fetchone(
        "SELECT username, auth_mode, access_token, refresh_token, expires_at, linked_at FROM slack_identities"
        " WHERE team_id = ? AND slack_user_id = ?",
        (team_id, slack_user_id),
    )
    if not row:
        return None
    access = crypto.open_sealed(row["access_token"], bound_to=_row_key(team_id, slack_user_id, "access"))
    refresh = (
        crypto.open_sealed(row["refresh_token"], bound_to=_row_key(team_id, slack_user_id, "refresh"))
        if row["refresh_token"]
        else None
    )
    return Identity(
        team_id=team_id,
        slack_user_id=slack_user_id,
        username=row["username"],
        auth_mode=row["auth_mode"],
        access_token=access,
        refresh_token=refresh,
        expires_at=int(row["expires_at"] or 0),
        linked_at=int(row["linked_at"]),
    )


def touch(team_id: str, slack_user_id: str, *, now: float | None = None) -> None:
    db = get_database()
    with db.transaction():
        db.execute(
            "UPDATE slack_identities SET last_used_at = ? WHERE team_id = ? AND slack_user_id = ?",
            (int(now or time.time()), team_id, slack_user_id),
        )


def delete_identity(team_id: str, slack_user_id: str) -> bool:
    """Sign a Slack user out. True when there was something to delete."""
    db = get_database()
    with db.transaction():
        cur = db.execute(
            "DELETE FROM slack_identities WHERE team_id = ? AND slack_user_id = ?", (team_id, slack_user_id)
        )
        deleted = cur.rowcount > 0
    return deleted
