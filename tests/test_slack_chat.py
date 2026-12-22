"""Read-only chat from Slack (sre_agent/slack: chat, socket_mode, service). docs/SLACK.md."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sre_agent.config import _reset_settings
from sre_agent.db import get_database
from sre_agent.slack import chat, identity_store, service, socket_mode
from sre_agent.slack.auth_backends import SignInError

TEAM = "T1"
TOKEN = "sha256~alice-token"


@pytest.fixture(autouse=True)
def slack_env(monkeypatch):
    monkeypatch.setenv("PULSE_AGENT_SLACK_TOKEN_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("PULSE_AGENT_SLACK_AUTH_URL", "https://pulse-slack.apps.example.com")
    monkeypatch.setenv("PULSE_AGENT_SLACK_CLIENT_ID", "pulse-slack")
    monkeypatch.setenv("PULSE_AGENT_SLACK_ALLOWED_CHANNELS", "C-ops")
    monkeypatch.setenv("PULSE_AGENT_SLACK_PULSE_URL", "https://pulse.apps.example.com")
    _reset_settings()
    chat._reset_for_tests()
    db = get_database()
    with db.transaction():
        db.execute("DELETE FROM slack_identities")
        db.execute("DELETE FROM slack_link_states")
    yield
    chat._reset_for_tests()


def dm(text, user="U1", ts="100.1", thread_ts=None, event_id=None):
    event = {"type": "message", "channel_type": "im", "channel": "D1", "user": user, "text": text, "ts": ts}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return {"team_id": TEAM, "event_id": event_id or f"Ev{ts}{user}", "event": event}


def mention(text, channel="C-ops", user="U1", ts="200.1", thread_ts=None):
    event = {"type": "app_mention", "channel": channel, "user": user, "text": f"<@UBOT> {text}", "ts": ts}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return {"team_id": TEAM, "event_id": f"Ev{ts}{user}{channel}", "event": event}


def sign_in(user="U1", username="alice", token=TOKEN):
    identity_store.save_identity(
        TEAM,
        user,
        username=username,
        auth_mode="oauth",
        access_token=token,
        refresh_token=None,
        expires_at=int(time.time()) + 3600,
    )


class Slack:
    """Captures what Pulse posts."""

    def __init__(self):
        self.posts, self.ephemeral, self.replaced = [], [], []

    async def post_message(self, channel, text, *, thread_ts=None):
        self.posts.append((channel, text, thread_ts))
        return f"ts{len(self.posts)}"

    async def post_ephemeral(self, channel, user, text, *, thread_ts=None):
        self.ephemeral.append((channel, user, text))

    async def replace_message(self, channel, ts, text, *, thread_ts=None):
        self.replaced.append((channel, ts, text, thread_ts))


@pytest.fixture
def slack():
    s = Slack()
    with (
        patch.object(chat.web_api, "post_message", s.post_message),
        patch.object(chat.web_api, "post_ephemeral", s.post_ephemeral),
        patch.object(chat.web_api, "replace_message", s.replace_message),
    ):
        yield s


class FakeAgent:
    """Stands in for run_agent_streaming and records each call."""

    def __init__(self, answer="Checkout is crashlooping: **OOMKilled**.", components=(), fail=False, gate=None):
        self.calls, self.answer, self.components, self.fail, self.gate = [], answer, components, fail, gate

    async def __call__(self, **kw):
        self.calls.append(kw)
        if self.gate:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("model unavailable")
        for kind in self.components:
            await kw["on_component"](kind, {"kind": kind})
        kw["messages"].append({"role": "assistant", "content": self.answer})
        return self.answer


@pytest.fixture
def agent():
    fake = FakeAgent()
    with (
        patch("sre_agent.agent.run_agent_streaming", fake),
        patch("sre_agent.agent.create_async_client", return_value=object()),
        patch.object(chat, "whoami", new=AsyncMock(return_value="alice")),
    ):
        yield fake


class TestParse:
    def test_direct_message(self):
        msg = chat.parse(dm("why is checkout down"))
        assert msg.is_dm and msg.text == "why is checkout down" and msg.reply_thread is None

    def test_mention_in_an_allowed_channel_answers_in_a_thread(self):
        msg = chat.parse(mention("what's firing?"))
        assert not msg.is_dm and msg.text == "what's firing?" and msg.reply_thread == "200.1"

    def test_mention_in_another_channel_is_ignored(self):
        assert chat.parse(mention("hi", channel="C-random")) is None

    @pytest.mark.parametrize(
        "change",
        [{"bot_id": "B1"}, {"subtype": "message_changed"}, {"subtype": "bot_message"}, {"user": None}],
    )
    def test_bots_edits_and_system_messages_are_ignored(self, change):
        payload = dm("hello")
        payload["event"].update(change)
        assert chat.parse(payload) is None

    def test_plain_channel_messages_are_ignored(self):
        payload = dm("hello")
        payload["event"]["channel_type"] = "channel"
        assert chat.parse(payload) is None

    def test_two_people_in_one_thread_get_separate_conversations(self):
        a = chat.parse(mention("q", user="U1", thread_ts="1.0"))
        b = chat.parse(mention("q", user="U2", thread_ts="1.0", ts="2.0"))
        assert a.session_key != b.session_key


@pytest.mark.asyncio
class TestSignedOut:
    async def test_dm_gets_a_sign_in_link(self, slack):
        await chat.handle(dm("why is checkout down"))
        assert len(slack.posts) == 1
        text = slack.posts[0][1]
        assert "<https://pulse-slack.apps.example.com/slack/oauth/start?s=" in text and "Sign in to OpenShift" in text

    async def test_in_a_channel_the_link_goes_only_to_the_asker(self, slack):
        await chat.handle(mention("why is checkout down"))
        assert slack.posts == []
        assert slack.ephemeral[0][1] == "U1" and "slack/oauth/start" in slack.ephemeral[0][2]

    async def test_a_token_the_cluster_rejects_is_forgotten(self, slack):
        sign_in()
        with patch.object(chat, "whoami", new=AsyncMock(side_effect=SignInError("401"))):
            await chat.handle(dm("status?"))
        assert identity_store.get_identity(TEAM, "U1") is None
        assert "stopped working" in slack.posts[0][1]

    async def test_sign_in_not_configured_says_so(self, slack, monkeypatch):
        monkeypatch.setenv("PULSE_AGENT_SLACK_AUTH_URL", "")
        _reset_settings()
        await chat.handle(dm("status?"))
        assert "isn't set up" in slack.posts[0][1]


@pytest.mark.asyncio
class TestCommands:
    async def test_help(self, slack):
        await chat.handle(dm("help"))
        assert "can't change anything from Slack" in slack.posts[0][1]

    async def test_whoami(self, slack):
        sign_in()
        await chat.handle(dm("whoami"))
        assert "*alice*" in slack.posts[0][1]

    async def test_sign_out(self, slack):
        sign_in()
        await chat.handle(dm("sign out"))
        assert identity_store.get_identity(TEAM, "U1") is None
        assert "Signed out" in slack.posts[0][1]

    async def test_sign_in_command_in_a_channel_is_private(self, slack):
        await chat.handle(mention("sign in"))
        assert slack.posts == [] and "slack/oauth/start" in slack.ephemeral[0][2]


@pytest.mark.asyncio
class TestAnswering:
    async def test_runs_read_only_as_the_person(self, slack, agent):
        sign_in()
        await chat.handle(dm("why is checkout down?"))
        call = agent.calls[0]
        assert call["user_token"] == TOKEN
        assert call["write_tools"] == set()
        assert await call["on_confirm"]("delete_pod", {}) is False
        from sre_agent.tool_registry import WRITE_TOOL_NAMES

        names = {t["name"] for t in call["tool_defs"]}
        assert not names & WRITE_TOOL_NAMES
        assert not names & chat._EXTRA_EXCLUDED_TOOLS
        system = call["system_prompt"]
        system_text = system if isinstance(system, str) else json.dumps(system)
        assert "You are answering in Slack" in system_text
        # placeholder, then replaced with the answer in Slack formatting
        assert slack.posts[0][1] == chat.PLACEHOLDER
        assert slack.replaced[0][2] == "Checkout is crashlooping: *OOMKilled*."

    async def test_components_point_to_pulse(self, slack, agent):
        agent.components = ("data_table",)
        sign_in()
        await chat.handle(dm("list pods"))
        assert "<https://pulse.apps.example.com|Open Pulse>" in slack.replaced[0][2]

    async def test_follow_ups_in_a_thread_keep_context(self, slack, agent):
        sign_in()
        await chat.handle(mention("what's wrong with checkout?", ts="1.0"))
        await chat.handle(mention("and since when?", ts="2.0", thread_ts="1.0"))
        second = agent.calls[1]["messages"]
        assert [m["content"] for m in second if m["role"] == "user"] == [
            "what's wrong with checkout?",
            "and since when?",
        ]

    async def test_another_person_in_the_thread_starts_fresh_and_as_themselves(self, slack, agent):
        sign_in("U1", "alice", "tok-a")
        sign_in("U2", "bob", "tok-b")
        await chat.handle(mention("what's wrong?", user="U1", ts="1.0"))
        await chat.handle(mention("and now?", user="U2", ts="2.0", thread_ts="1.0"))
        assert agent.calls[1]["user_token"] == "tok-b"
        assert [m["content"] for m in agent.calls[1]["messages"] if m["role"] == "user"] == ["and now?"]

    async def test_saved_to_chat_history_under_the_openshift_user(self, slack, agent):
        sign_in()
        with (
            patch("sre_agent.chat_history.create_session") as create,
            patch("sre_agent.chat_history.save_turn") as save,
        ):
            await chat.handle(dm("status?"))
            await chat.handle(dm("more?", ts="100.2"))
        create.assert_called_once()
        assert create.call_args.args[1:] == ("alice", "slack")
        assert save.call_count == 2

    async def test_a_failed_turn_is_rolled_back_and_said(self, slack, agent):
        agent.fail = True
        sign_in()
        await chat.handle(dm("status?"))
        assert "Something went wrong" in slack.replaced[0][2]
        session = next(iter(chat._sessions.values()))
        assert session.messages == []

    async def test_one_question_at_a_time(self, slack, agent):
        sign_in()
        agent.gate = asyncio.Event()
        first = asyncio.create_task(chat.handle(dm("slow question", ts="1.0")))
        await asyncio.sleep(0.05)
        await chat.handle(dm("another", ts="2.0"))
        assert any("still working" in p[1] for p in slack.posts)
        agent.gate.set()
        await first
        assert len(agent.calls) == 1

    async def test_rate_limited(self, slack, agent):
        sign_in()
        for i in range(chat.MAX_MESSAGES_PER_MINUTE + 1):
            await chat.handle(dm(f"q{i}", ts=f"{i}.0"))
        assert len(agent.calls) == chat.MAX_MESSAGES_PER_MINUTE
        assert "a lot of questions" in slack.posts[-1][1]

    async def test_a_redelivered_event_is_answered_once(self, slack, agent):
        sign_in()
        payload = dm("status?", event_id="Ev-same")
        await chat.handle(payload)
        await chat.handle(payload)
        assert len(agent.calls) == 1


class TestHelpers:
    def test_mrkdwn(self):
        text = "## Cause\n**OOMKilled** in [pod](https://x.example/p)\n- one\n  * two"
        assert chat.to_mrkdwn(text) == "*Cause*\n*OOMKilled* in <https://x.example/p|pod>\n• one\n  • two"

    def test_trim_never_starts_mid_tool_exchange(self):
        msgs = [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": [{"type": "tool_use"}]},
            {"role": "user", "content": [{"type": "tool_result"}]},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": "a2"},
        ]
        chat._trim(msgs, 4)
        assert msgs[0] == {"role": "user", "content": "q2"}

    def test_read_only_config_has_no_write_tools(self):
        from sre_agent.tool_registry import WRITE_TOOL_NAMES

        config = chat.read_only_config("scale the checkout deployment to 5 and restart it")
        names = {t["name"] for t in config["tool_defs"]}
        assert names and not names & WRITE_TOOL_NAMES
        assert not set(config["tool_map"]) & WRITE_TOOL_NAMES

    def test_dashboard_requests_do_not_get_the_view_designer(self):
        with patch("sre_agent.skill_router.classify_query", return_value=SimpleNamespace(name="view_designer")):
            assert chat.read_only_config("build me a dashboard")["mode"] == "sre"


class FakeWS:
    def __init__(self, frames):
        self.frames, self.sent = list(frames), []

    async def send(self, data):
        self.sent.append(json.loads(data))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


@pytest.mark.asyncio
class TestSocketMode:
    async def test_acks_then_dispatches(self):
        ws, handled, tasks = FakeWS([]), [], set()

        async def handler(payload):
            handled.append(payload)

        frame = json.dumps({"envelope_id": "e1", "type": "events_api", "payload": {"event": {"type": "message"}}})
        assert await socket_mode.handle_envelope(frame, ws, handler, tasks) is True
        await asyncio.gather(*tasks)
        assert ws.sent == [{"envelope_id": "e1"}]
        assert handled == [{"event": {"type": "message"}}]

    async def test_disconnect_means_reconnect(self):
        ws = FakeWS([])
        assert await socket_mode.handle_envelope(json.dumps({"type": "disconnect"}), ws, AsyncMock(), set()) is False

    async def test_garbage_is_ignored(self):
        assert await socket_mode.handle_envelope("not json", FakeWS([]), AsyncMock(), set()) is True

    async def test_reconnects_after_a_drop(self):
        connects = []

        def connect(url, **kw):
            connects.append(url)
            if len(connects) >= 2:
                raise asyncio.CancelledError
            return FakeWS([json.dumps({"type": "hello"})])

        with (
            patch.object(socket_mode.web_api, "open_socket_url", new=AsyncMock(return_value="wss://x")),
            patch.object(socket_mode.asyncio, "sleep", new=AsyncMock()),
        ):
            with pytest.raises(asyncio.CancelledError):
                await socket_mode.run(AsyncMock(), connect=connect)
        assert connects == ["wss://x", "wss://x"]


class TestService:
    def test_disabled_starts_nothing(self):
        assert service.start() == []

    def test_missing_settings_are_named(self, monkeypatch):
        monkeypatch.setenv("PULSE_AGENT_SLACK_ENABLED", "true")
        monkeypatch.setenv("PULSE_AGENT_SLACK_TOKEN_KEY", "")
        _reset_settings()
        problems = " ".join(service.config_problems())
        assert "BOT_TOKEN" in problems and "APP_TOKEN" in problems and "TOKEN_KEY is not set" in problems
        assert service.start() == []

    def test_token_forwarding_off_blocks_chat(self, monkeypatch):
        monkeypatch.setenv("PULSE_AGENT_TOKEN_FORWARDING", "false")
        _reset_settings()
        assert any("TOKEN_FORWARDING" in p for p in service.config_problems())

    def test_oidc_needs_an_issuer(self, monkeypatch):
        monkeypatch.setenv("PULSE_AGENT_SLACK_AUTH_MODE", "oidc")
        _reset_settings()
        assert any("OIDC_ISSUER" in p for p in service.config_problems())
