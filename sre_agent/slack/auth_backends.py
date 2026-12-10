"""Signing a Slack user in to the cluster (docs/SLACK.md, "Sign-in").

Two back ends, one per way a cluster authenticates people:

- ``OpenShiftOAuth``: the built-in OAuth server, through an OAuthClient the
  operator creates. Authorization code with PKCE. It issues no refresh
  tokens, so an expired token means signing in again.
- ``ExternalOIDC``: the cluster trusts an external identity provider directly
  (``Authentication`` ``spec.type: OIDC``). Pulse signs in at the provider,
  sends the ID token to the API server, and refreshes it.

Whoever signs in, the cluster says who the token is (``SelfSubjectReview``),
so the username Pulse records is the one RBAC uses, whatever claim mapping
the cluster has.
"""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

from ..bearer_http import open_with_token
from ..config import get_settings

CALLBACK_PATH = "/slack/oauth/callback"


class SignInError(RuntimeError):
    """Sign-in failed; the message is safe to show the person."""


@dataclass(frozen=True)
class Tokens:
    access_token: str  # what goes to the API server as the bearer token
    refresh_token: str | None
    expires_at: int  # epoch seconds; 0 when unknown


class Backend(Protocol):
    mode: str

    async def authorize_url(self, state: str, challenge: str) -> str: ...
    async def exchange(self, code: str, verifier: str) -> Tokens: ...
    async def refresh(self, refresh_token: str) -> Tokens | None: ...


def redirect_uri() -> str:
    base = get_settings().slack.auth_url.rstrip("/")
    if not base:
        raise SignInError("Slack sign-in is not set up: PULSE_AGENT_SLACK_AUTH_URL is empty")
    return base + CALLBACK_PATH


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    bundle = get_settings().slack.ca_bundle
    if bundle:
        ctx.load_verify_locations(cafile=bundle)
    return ctx


def _request_json(url: str, form: dict[str, str] | None = None) -> dict[str, Any]:
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with open_with_token(req, timeout=10, context=_ssl_context()) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        # The token endpoint explains itself in the body (RFC 6749 5.2); keep
        # the error code, never the request (it carried the client secret).
        try:
            body = json.loads(e.read())
            reason = body.get("error_description") or body.get("error") or ""
        except Exception:
            reason = ""
        raise SignInError(f"The login server refused the request ({e.code}{': ' + reason if reason else ''})") from e
    except (urllib.error.URLError, TimeoutError, ssl.SSLError) as e:
        raise SignInError(f"Could not reach the login server: {type(e).__name__}") from e


def _client_form() -> dict[str, str]:
    cfg = get_settings().slack
    form = {"client_id": cfg.client_id}
    secret = cfg.client_secret.get_secret_value()
    if secret:
        form["client_secret"] = secret
    return form


def _jwt_exp(token: str) -> int:
    """The ``exp`` claim, read without verifying (the API server verifies)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


def _expires_at(body: dict[str, Any], now: float) -> int:
    try:
        return int(now + int(body["expires_in"])) if body.get("expires_in") else 0
    except (TypeError, ValueError):
        return 0


class OpenShiftOAuth:
    """The built-in OAuth server (``oauth-openshift``)."""

    mode = "oauth"
    # user:full is the scope the console and oc use: the token can do what the
    # person can. Pulse in Slack only offers read tools; RBAC still decides.
    scope = "user:full"

    def __init__(self) -> None:
        self._metadata: dict[str, Any] | None = None

    async def _endpoints(self) -> dict[str, Any]:
        if self._metadata is None:
            from ..k8s_client import get_raw_json

            meta = await asyncio.to_thread(get_raw_json, "/.well-known/oauth-authorization-server")
            if not isinstance(meta, dict) or "authorization_endpoint" not in meta:
                raise SignInError("This cluster's OAuth server did not describe itself; is it using external OIDC?")
            self._metadata = meta
        return self._metadata

    async def authorize_url(self, state: str, challenge: str) -> str:
        meta = await self._endpoints()
        query = {
            "client_id": get_settings().slack.client_id,
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "scope": self.scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{meta['authorization_endpoint']}?{urllib.parse.urlencode(query)}"

    async def exchange(self, code: str, verifier: str) -> Tokens:
        meta = await self._endpoints()
        now = time.time()
        form = {
            **_client_form(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(),
            "code_verifier": verifier,
        }
        body = await asyncio.to_thread(_request_json, meta["token_endpoint"], form)
        token = body.get("access_token")
        if not token:
            raise SignInError("The OAuth server returned no access token")
        return Tokens(access_token=token, refresh_token=None, expires_at=_expires_at(body, now))

    async def refresh(self, refresh_token: str) -> Tokens | None:
        return None  # the built-in OAuth server issues no refresh tokens


class ExternalOIDC:
    """An external OIDC provider the API server trusts directly."""

    mode = "oidc"
    scope = "openid offline_access email profile"

    def __init__(self) -> None:
        self._metadata: dict[str, Any] | None = None

    async def _endpoints(self) -> dict[str, Any]:
        if self._metadata is None:
            issuer = get_settings().slack.oidc_issuer.rstrip("/")
            if not issuer:
                raise SignInError("Slack sign-in is set to external OIDC but PULSE_AGENT_SLACK_OIDC_ISSUER is empty")
            meta = await asyncio.to_thread(_request_json, f"{issuer}/.well-known/openid-configuration")
            if "authorization_endpoint" not in meta or "token_endpoint" not in meta:
                raise SignInError("The identity provider's discovery document has no authorize or token endpoint")
            self._metadata = meta
        return self._metadata

    async def authorize_url(self, state: str, challenge: str) -> str:
        meta = await self._endpoints()
        query = {
            "client_id": get_settings().slack.client_id,
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "scope": self.scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{meta['authorization_endpoint']}?{urllib.parse.urlencode(query)}"

    def _tokens(self, body: dict[str, Any], previous_refresh: str | None) -> Tokens:
        id_token = body.get("id_token")
        if not id_token:
            raise SignInError("The identity provider returned no ID token (is the 'openid' scope allowed?)")
        return Tokens(
            access_token=id_token,
            refresh_token=body.get("refresh_token") or previous_refresh,
            expires_at=_jwt_exp(id_token),
        )

    async def exchange(self, code: str, verifier: str) -> Tokens:
        meta = await self._endpoints()
        form = {
            **_client_form(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(),
            "code_verifier": verifier,
        }
        body = await asyncio.to_thread(_request_json, meta["token_endpoint"], form)
        return self._tokens(body, None)

    async def refresh(self, refresh_token: str) -> Tokens | None:
        meta = await self._endpoints()
        form = {**_client_form(), "grant_type": "refresh_token", "refresh_token": refresh_token}
        try:
            body = await asyncio.to_thread(_request_json, meta["token_endpoint"], form)
            return self._tokens(body, refresh_token)
        except SignInError:
            return None  # revoked or expired: the person signs in again


_backends: dict[str, Backend] = {}


def get_backend() -> Backend:
    mode = get_settings().slack.auth_mode
    if mode not in _backends:
        _backends[mode] = ExternalOIDC() if mode == "oidc" else OpenShiftOAuth()
    return _backends[mode]


def _whoami_sync(token: str) -> str:
    from kubernetes import client
    from kubernetes.client.rest import ApiException

    from ..k8s_client import _load_k8s

    _load_k8s()
    cfg = client.Configuration.get_default_copy()
    cfg.refresh_api_key_hook = None
    cfg.api_key = {"authorization": f"Bearer {token}"}
    cfg.api_key_prefix = {}
    api = client.AuthenticationV1Api(client.ApiClient(configuration=cfg))
    try:
        review = api.create_self_subject_review(client.V1SelfSubjectReview())
    except ApiException as e:
        if e.status == 401:
            raise SignInError("The cluster did not accept the new sign-in (401)") from e
        raise SignInError(f"Could not ask the cluster who you are ({e.status})") from e
    username = (review.status.user_info.username if review.status and review.status.user_info else "") or ""
    if not username:
        raise SignInError("The cluster accepted the sign-in but did not say who you are")
    return username


async def whoami(token: str) -> str:
    """The OpenShift username a token acts as, as RBAC sees it."""
    return await asyncio.to_thread(_whoami_sync, token)
