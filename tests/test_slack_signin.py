"""Signing a Slack user in to the cluster (sre_agent/slack: crypto, identity_store,
auth_backends, signin, auth_app). docs/SLACK.md, "Sign-in"."""

import base64
import json
import time
import urllib.parse
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from sre_agent.config import _reset_settings
from sre_agent.db import get_database
from sre_agent.slack import auth_backends, crypto, identity_store, signin
from sre_agent.slack.auth_backends import ExternalOIDC, OpenShiftOAuth, SignInError, Tokens

KEY = base64.b64encode(b"k" * 32).decode()
TEAM, USER = "T1", "U1"


@pytest.fixture(autouse=True)
def slack_env(monkeypatch):
    monkeypatch.setenv("PULSE_AGENT_SLACK_TOKEN_KEY", KEY)
    monkeypatch.setenv("PULSE_AGENT_SLACK_AUTH_URL", "https://pulse-slack.apps.example.com")
    monkeypatch.setenv("PULSE_AGENT_SLACK_CLIENT_ID", "pulse-slack")
    monkeypatch.setenv("PULSE_AGENT_SLACK_CLIENT_SECRET", "s3cret")
    _reset_settings()
    auth_backends._backends.clear()
    db = get_database()
    with db.transaction():
        db.execute("DELETE FROM slack_identities")
        db.execute("DELETE FROM slack_link_states")
    yield
    auth_backends._backends.clear()


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


class TestCrypto:
    def test_round_trip(self):
        sealed = crypto.seal("sha256~token", bound_to="row-a")
        assert b"sha256~token" not in sealed
        assert crypto.open_sealed(sealed, bound_to="row-a") == "sha256~token"

    def test_a_ciphertext_moved_to_another_row_does_not_open(self):
        sealed = crypto.seal("tok", bound_to="slack:T1:U1:access")
        with pytest.raises(InvalidTag):
            crypto.open_sealed(sealed, bound_to="slack:T1:U2:access")

    @pytest.mark.parametrize(
        "key,problem",
        [("", "not set"), ("not base64!!", "not valid base64"), (base64.b64encode(b"short").decode(), "32 bytes")],
    )
    def test_bad_keys_are_named(self, monkeypatch, key, problem):
        monkeypatch.setenv("PULSE_AGENT_SLACK_TOKEN_KEY", key)
        _reset_settings()
        assert problem in crypto.key_problem()
        with pytest.raises(crypto.TokenKeyError):
            crypto.seal("x", bound_to="y")


class TestLinks:
    def test_a_link_is_claimed_once(self):
        state, verifier = identity_store.create_link(TEAM, USER)
        claimed = identity_store.claim_link(state)
        assert (claimed.team_id, claimed.slack_user_id, claimed.code_verifier) == (TEAM, USER, verifier)
        assert identity_store.claim_link(state) is None

    def test_peeking_does_not_spend_it(self):
        """Slack fetches links to unfurl them; that fetch must not use up the link."""
        state, _ = identity_store.create_link(TEAM, USER)
        assert identity_store.peek_link(state) is not None
        assert identity_store.peek_link(state) is not None
        assert identity_store.claim_link(state) is not None
        assert identity_store.peek_link(state) is None

    def test_an_expired_link_is_refused(self):
        state, _ = identity_store.create_link(TEAM, USER, now=time.time() - 3600)
        assert identity_store.peek_link(state) is None
        assert identity_store.claim_link(state) is None

    def test_unknown_state_is_refused(self):
        assert identity_store.claim_link("nope") is None

    def test_only_the_hash_of_the_state_is_stored(self):
        state, verifier = identity_store.create_link(TEAM, USER)
        row = get_database().fetchone("SELECT state_hash, code_verifier FROM slack_link_states")
        assert state not in row["state_hash"]
        assert verifier.encode() not in bytes(row["code_verifier"])

    def test_pkce_challenge_is_s256(self):
        """RFC 7636 4.2: BASE64URL(SHA256(verifier)), no padding."""
        import hashlib

        verifier = "a-verifier_with.chars~0123456789-abcdefghijklmnopqrstuvwxyzABCD"
        challenge = identity_store.code_challenge(verifier)
        assert "=" not in challenge and "+" not in challenge and "/" not in challenge
        decoded = base64.urlsafe_b64decode(challenge + "=" * (-len(challenge) % 4))
        assert decoded == hashlib.sha256(verifier.encode()).digest()


class TestIdentities:
    def _save(self, **kw):
        args = dict(
            username="alice",
            auth_mode="oauth",
            access_token="sha256~alice",
            refresh_token=None,
            expires_at=int(time.time()) + 3600,
        )
        args.update(kw)
        identity_store.save_identity(TEAM, USER, **args)

    def test_save_get_delete(self):
        self._save()
        ident = identity_store.get_identity(TEAM, USER)
        assert (ident.username, ident.access_token, ident.refresh_token) == ("alice", "sha256~alice", None)
        assert not ident.expired()
        assert identity_store.delete_identity(TEAM, USER) is True
        assert identity_store.get_identity(TEAM, USER) is None
        assert identity_store.delete_identity(TEAM, USER) is False

    def test_tokens_are_not_stored_in_the_clear(self):
        self._save(refresh_token="refresh-xyz")
        row = get_database().fetchone("SELECT access_token, refresh_token FROM slack_identities")
        assert b"sha256~alice" not in bytes(row["access_token"])
        assert b"refresh-xyz" not in bytes(row["refresh_token"])

    def test_signing_in_again_replaces_the_token(self):
        self._save()
        self._save(username="alice", access_token="sha256~new")
        assert identity_store.get_identity(TEAM, USER).access_token == "sha256~new"

    def test_expiry_has_leeway(self):
        self._save(expires_at=int(time.time()) + 30)
        assert identity_store.get_identity(TEAM, USER).expired()


OAUTH_META = {
    "authorization_endpoint": "https://oauth-openshift.apps.example.com/oauth/authorize",
    "token_endpoint": "https://oauth-openshift.apps.example.com/oauth/token",
}
OIDC_META = {
    "authorization_endpoint": "https://idp.example.com/authorize",
    "token_endpoint": "https://idp.example.com/token",
}


@pytest.mark.asyncio
class TestOpenShiftOAuth:
    async def test_authorize_url(self):
        backend = OpenShiftOAuth()
        with patch("sre_agent.k8s_client.get_raw_json", return_value=OAUTH_META):
            url = await backend.authorize_url("st", "ch")
        parsed = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        assert url.startswith(OAUTH_META["authorization_endpoint"])
        assert q == {
            "client_id": "pulse-slack",
            "redirect_uri": "https://pulse-slack.apps.example.com/slack/oauth/callback",
            "response_type": "code",
            "scope": "user:full",
            "state": "st",
            "code_challenge": "ch",
            "code_challenge_method": "S256",
        }

    async def test_exchange_sends_the_verifier_and_returns_no_refresh(self):
        backend = OpenShiftOAuth()
        backend._metadata = OAUTH_META
        with patch.object(
            auth_backends, "_request_json", return_value={"access_token": "sha256~t", "expires_in": 86400}
        ) as req:
            tokens = await backend.exchange("code1", "verifier1")
        url, form = req.call_args.args
        assert url == OAUTH_META["token_endpoint"]
        assert form["code_verifier"] == "verifier1" and form["grant_type"] == "authorization_code"
        assert form["client_secret"] == "s3cret"
        assert tokens.access_token == "sha256~t" and tokens.refresh_token is None
        assert tokens.expires_at > time.time() + 86000
        assert await backend.refresh("anything") is None

    async def test_a_cluster_without_the_oauth_server_is_explained(self):
        with patch("sre_agent.k8s_client.get_raw_json", return_value="404 not found"):
            with pytest.raises(SignInError, match="external OIDC"):
                await OpenShiftOAuth().authorize_url("s", "c")


@pytest.mark.asyncio
class TestExternalOIDC:
    @pytest.fixture(autouse=True)
    def _issuer(self, monkeypatch):
        monkeypatch.setenv("PULSE_AGENT_SLACK_AUTH_MODE", "oidc")
        monkeypatch.setenv("PULSE_AGENT_SLACK_OIDC_ISSUER", "https://idp.example.com")
        _reset_settings()

    async def test_discovery_and_authorize(self):
        with patch.object(auth_backends, "_request_json", return_value=OIDC_META) as req:
            url = await ExternalOIDC().authorize_url("st", "ch")
        assert req.call_args.args[0] == "https://idp.example.com/.well-known/openid-configuration"
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        assert "offline_access" in q["scope"] and "openid" in q["scope"]

    async def test_the_id_token_is_what_goes_to_the_api_server(self):
        exp = int(time.time()) + 300
        idt = _jwt({"sub": "alice", "exp": exp})
        backend = ExternalOIDC()
        backend._metadata = OIDC_META
        with patch.object(
            auth_backends,
            "_request_json",
            return_value={"id_token": idt, "access_token": "opaque", "refresh_token": "r1"},
        ):
            tokens = await backend.exchange("c", "v")
        assert tokens == Tokens(access_token=idt, refresh_token="r1", expires_at=exp)

    async def test_refresh_keeps_the_old_refresh_token_when_not_rotated(self):
        idt = _jwt({"exp": int(time.time()) + 300})
        backend = ExternalOIDC()
        backend._metadata = OIDC_META
        with patch.object(auth_backends, "_request_json", return_value={"id_token": idt}):
            tokens = await backend.refresh("r1")
        assert tokens.refresh_token == "r1"

    async def test_a_revoked_refresh_token_means_sign_in_again(self):
        backend = ExternalOIDC()
        backend._metadata = OIDC_META
        with patch.object(auth_backends, "_request_json", side_effect=SignInError("refused")):
            assert await backend.refresh("r1") is None

    async def test_no_id_token_is_an_error(self):
        backend = ExternalOIDC()
        backend._metadata = OIDC_META
        with patch.object(auth_backends, "_request_json", return_value={"access_token": "x"}):
            with pytest.raises(SignInError, match="no ID token"):
                await backend.exchange("c", "v")

    async def test_missing_issuer_is_named(self, monkeypatch):
        monkeypatch.setenv("PULSE_AGENT_SLACK_OIDC_ISSUER", "")
        _reset_settings()
        with pytest.raises(SignInError, match="OIDC_ISSUER"):
            await ExternalOIDC().authorize_url("s", "c")


class FakeBackend:
    mode = "oauth"

    def __init__(self, tokens=None, refreshed=None):
        self.tokens = tokens or Tokens("sha256~alice", None, int(time.time()) + 3600)
        self.refreshed = refreshed
        self.exchanged = []

    async def authorize_url(self, state, challenge):
        return f"https://login.example.com/authorize?state={state}&code_challenge={challenge}"

    async def exchange(self, code, verifier):
        self.exchanged.append((code, verifier))
        return self.tokens

    async def refresh(self, refresh_token):
        return self.refreshed


@pytest.mark.asyncio
class TestFlow:
    async def test_link_start_complete(self):
        backend = FakeBackend()
        link = signin.link_for(TEAM, USER)
        assert link.startswith("https://pulse-slack.apps.example.com/slack/oauth/start?s=")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)["s"][0]
        with (
            patch.object(signin, "get_backend", return_value=backend),
            patch.object(signin, "whoami", new=AsyncMock(return_value="alice")),
        ):
            redirect = await signin.start_redirect(state)
            assert "code_challenge=" in redirect
            ident = await signin.complete(state, "code1")
            with pytest.raises(SignInError, match="expired or was already used"):
                await signin.complete(state, "code1")
        assert ident.username == "alice" and ident.access_token == "sha256~alice"
        assert backend.exchanged[0][0] == "code1"
        # The verifier sent at exchange matches the challenge sent at start
        challenge = urllib.parse.parse_qs(urllib.parse.urlparse(redirect).query)["code_challenge"][0]
        assert identity_store.code_challenge(backend.exchanged[0][1]) == challenge

    async def test_a_token_the_cluster_rejects_is_not_stored(self):
        state, _ = identity_store.create_link(TEAM, USER)
        with (
            patch.object(signin, "get_backend", return_value=FakeBackend()),
            patch.object(signin, "whoami", new=AsyncMock(side_effect=SignInError("401"))),
        ):
            with pytest.raises(SignInError):
                await signin.complete(state, "c")
        assert identity_store.get_identity(TEAM, USER) is None

    async def test_token_for_returns_a_live_token(self):
        identity_store.save_identity(
            TEAM,
            USER,
            username="alice",
            auth_mode="oauth",
            access_token="t",
            refresh_token=None,
            expires_at=int(time.time()) + 3600,
        )
        with patch.object(signin, "get_backend", return_value=FakeBackend()):
            assert (await signin.token_for(TEAM, USER)).access_token == "t"

    async def test_an_expired_oauth_token_means_sign_in_again(self):
        identity_store.save_identity(
            TEAM,
            USER,
            username="alice",
            auth_mode="oauth",
            access_token="t",
            refresh_token=None,
            expires_at=int(time.time()) - 10,
        )
        with patch.object(signin, "get_backend", return_value=FakeBackend()):
            assert await signin.token_for(TEAM, USER) is None

    async def test_an_expired_oidc_token_is_refreshed(self):
        identity_store.save_identity(
            TEAM,
            USER,
            username="alice",
            auth_mode="oidc",
            access_token="old",
            refresh_token="r1",
            expires_at=int(time.time()) - 10,
        )
        backend = FakeBackend(refreshed=Tokens("new", "r2", int(time.time()) + 300))
        backend.mode = "oidc"
        with patch.object(signin, "get_backend", return_value=backend):
            ident = await signin.token_for(TEAM, USER)
        assert (ident.access_token, ident.refresh_token, ident.username) == ("new", "r2", "alice")

    async def test_nobody_signed_in(self):
        assert await signin.token_for(TEAM, "U-unknown") is None

    async def test_describe(self):
        ident = identity_store.Identity(TEAM, USER, "alice", "oidc", "t", "r", 2_000_000_000, 0)
        text = signin.describe(ident, now=1_900_000_000)
        assert "*alice*" in text and "until 2033-05-18" in text and "renewed automatically" in text


class TestPages:
    @pytest.fixture
    def client(self):
        from sre_agent.slack.auth_app import app

        return TestClient(app)

    def test_only_three_paths(self, client):
        from sre_agent.slack.auth_app import app

        paths = {r.path for r in app.routes}
        assert paths == {"/healthz", "/slack/oauth/start", "/slack/oauth/callback"}
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404

    def test_start_redirects_without_spending_the_link(self, client):
        state, _ = identity_store.create_link(TEAM, USER)
        with patch.object(signin, "get_backend", return_value=FakeBackend()):
            r1 = client.get(f"/slack/oauth/start?s={state}", follow_redirects=False)
            r2 = client.get(f"/slack/oauth/start?s={state}", follow_redirects=False)
        assert r1.status_code == r2.status_code == 302
        assert r1.headers["location"].startswith("https://login.example.com/authorize")
        assert r1.headers["cache-control"] == "no-store"
        assert identity_store.peek_link(state) is not None

    def test_start_with_a_dead_link(self, client):
        r = client.get("/slack/oauth/start?s=bogus")
        assert r.status_code == 400 and "expired or was already used" in r.text

    def test_callback_signs_in_and_dms(self, client):
        state, _ = identity_store.create_link(TEAM, USER)
        dm = AsyncMock()
        with (
            patch.object(signin, "get_backend", return_value=FakeBackend()),
            patch.object(signin, "whoami", new=AsyncMock(return_value="alice")),
            patch("sre_agent.slack.web_api.dm", dm),
        ):
            r = client.get(f"/slack/oauth/callback?state={state}&code=c1")
        assert r.status_code == 200 and "You&#x27;re signed in" in r.text and "alice" in r.text
        assert "sha256~alice" not in r.text
        assert dm.await_args.args[0] == USER and "*alice*" in dm.await_args.args[1]
        assert r.headers["x-frame-options"] == "DENY"

    def test_a_failed_dm_still_signs_in(self, client):
        state, _ = identity_store.create_link(TEAM, USER)
        with (
            patch.object(signin, "get_backend", return_value=FakeBackend()),
            patch.object(signin, "whoami", new=AsyncMock(return_value="alice")),
            patch("sre_agent.slack.web_api.dm", AsyncMock(side_effect=RuntimeError("slack down"))),
        ):
            r = client.get(f"/slack/oauth/callback?state={state}&code=c1")
        assert r.status_code == 200
        assert identity_store.get_identity(TEAM, USER).username == "alice"

    def test_cancelled_at_the_login_page_leaves_the_link_usable(self, client):
        state, _ = identity_store.create_link(TEAM, USER)
        r = client.get(f"/slack/oauth/callback?state={state}&error=access_denied")
        assert r.status_code == 400 and "access_denied" in r.text
        assert identity_store.peek_link(state) is not None

    def test_error_text_is_escaped(self, client):
        r = client.get("/slack/oauth/callback?state=x&error=<script>alert(1)</script>")
        assert "<script>" not in r.text and "&lt;script&gt;" in r.text

    def test_an_unexpected_failure_says_nothing_internal(self, client):
        state, _ = identity_store.create_link(TEAM, USER)
        with patch.object(signin, "get_backend", side_effect=RuntimeError("db password=hunter2")):
            r = client.get(f"/slack/oauth/callback?state={state}&code=c")
        assert r.status_code == 500 and "hunter2" not in r.text
