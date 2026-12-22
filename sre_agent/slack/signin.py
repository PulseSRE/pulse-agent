"""The sign-in flow and the one place chat gets a person's token.

``link_for`` makes the URL Pulse sends in Slack. ``start_redirect`` and
``complete`` are the two sign-in pages. ``token_for`` is what chat calls before
every turn: the stored token, refreshed when the back end can, or None, which
means "ask them to sign in".
"""

from __future__ import annotations

import logging
import time
import urllib.parse

from ..config import get_settings
from . import identity_store
from .auth_backends import SignInError, get_backend, whoami

logger = logging.getLogger("pulse_agent.slack")

START_PATH = "/slack/oauth/start"


def link_for(team_id: str, slack_user_id: str) -> str:
    """A new single-use sign-in link for this Slack user."""
    base = get_settings().slack.auth_url.rstrip("/")
    if not base:
        raise SignInError("Slack sign-in is not set up: PULSE_AGENT_SLACK_AUTH_URL is empty")
    state, _ = identity_store.create_link(team_id, slack_user_id)
    return f"{base}{START_PATH}?{urllib.parse.urlencode({'s': state})}"


async def start_redirect(state: str) -> str:
    """Where ``/slack/oauth/start`` sends the browser. Does not spend the link."""
    pending = identity_store.peek_link(state)
    if pending is None:
        raise SignInError("This sign-in link has expired or was already used. Ask Pulse in Slack for a new one.")
    return await get_backend().authorize_url(state, identity_store.code_challenge(pending.code_verifier))


async def complete(state: str, code: str) -> identity_store.Identity:
    """Finish a sign-in: spend the link, exchange the code, ask the cluster who it is, store it."""
    pending = identity_store.claim_link(state)
    if pending is None:
        raise SignInError("This sign-in link has expired or was already used. Ask Pulse in Slack for a new one.")
    backend = get_backend()
    tokens = await backend.exchange(code, pending.code_verifier)
    username = await whoami(tokens.access_token)
    identity_store.save_identity(
        pending.team_id,
        pending.slack_user_id,
        username=username,
        auth_mode=backend.mode,
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_at=tokens.expires_at,
    )
    logger.info("Slack user %s signed in as %s (%s)", pending.slack_user_id, username, backend.mode)
    identity = identity_store.get_identity(pending.team_id, pending.slack_user_id)
    assert identity is not None
    return identity


async def token_for(team_id: str, slack_user_id: str) -> identity_store.Identity | None:
    """The person's usable identity, refreshing it if possible; None means sign in again."""
    identity = identity_store.get_identity(team_id, slack_user_id)
    if identity is None:
        return None
    if not identity.expired():
        return identity
    if not identity.refresh_token or identity.auth_mode != get_backend().mode:
        return None
    tokens = await get_backend().refresh(identity.refresh_token)
    if tokens is None:
        return None
    identity_store.save_identity(
        team_id,
        slack_user_id,
        username=identity.username,
        auth_mode=identity.auth_mode,
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_at=tokens.expires_at,
        now=identity.linked_at,  # a refresh is not a new sign-in
    )
    return identity_store.get_identity(team_id, slack_user_id)


def describe(identity: identity_store.Identity, now: float | None = None) -> str:
    """'Signed in as alice until 14:05 UTC', for ``whoami`` and the sign-in DM."""
    now = now or time.time()
    text = f"Signed in to OpenShift as *{identity.username}*"
    if identity.expires_at:
        until = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(identity.expires_at))
        text += f" until {until}" if identity.expires_at > now else f" (expired {until})"
        if identity.refresh_token:
            text += ", renewed automatically"
    return text + "."
