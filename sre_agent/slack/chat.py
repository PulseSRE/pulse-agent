"""Answering people in Slack, read-only, with their own permissions (docs/SLACK.md).

One Slack event in, at most a few Slack messages out. The rules:

- Direct messages are answered. A channel is answered only on a mention and
  only if an admin listed it: an answer there is visible to everyone in the
  channel, but it was produced with the asker's permissions.
- Every turn runs with the asker's own OpenShift token, checked with the
  cluster before the turn. No token: Pulse sends a private sign-in link.
- Only read tools are offered. Changes are made in Pulse.
- A conversation is one thread for one person: two people in the same thread
  never share context.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from ..config import get_settings
from . import identity_store, signin, web_api
from .auth_backends import SignInError, whoami

logger = logging.getLogger("pulse_agent.slack")

MAX_SESSIONS = 500
SESSION_IDLE_SECONDS = 2 * 3600
MAX_MESSAGES_PER_MINUTE = 6
PLACEHOLDER = ":hourglass_flowing_sand: Looking into it…"

# Tools that change something, file things in Pulse or hand off to other
# agents: none of them belong in a read-only Slack answer.
_EXTRA_EXCLUDED_TOOLS = frozenset(
    {
        "create_inbox_task",
        "request_security_scan",
        "request_sre_investigation",
        "record_audit_entry",
        "plan_dashboard",
        "create_dashboard",
        "prepare_deploy_form",
    }
)

SLACK_PROMPT = """
## You are answering in Slack
- You are read-only here: you have no tools that change the cluster. If the person asks for a change, say what you would change and that they can make it in Pulse.
- Slack can't show tables, charts or dashboards. Answer in short plain text: a direct answer first, then the evidence in a few bullets.
- Format with Slack mrkdwn: *bold*, `code`, bullet lines starting with "•". No headings and no Markdown tables.
- Keep it under about 1,500 characters unless they ask for detail.
"""

HELP = (
    "I'm Pulse. Ask me about the cluster in plain English, for example "
    "_why is checkout crashlooping?_ or _what changed in payments in the last hour?_\n"
    "I answer with *your* OpenShift permissions, and I can't change anything from Slack.\n"
    "Commands: `sign in`, `sign out`, `whoami`, `help`."
)

_MENTION = re.compile(r"<@[A-Z0-9]+>")
_COMMANDS = {
    "help": "help",
    "sign in": "sign_in",
    "signin": "sign_in",
    "login": "sign_in",
    "log in": "sign_in",
    "sign out": "sign_out",
    "signout": "sign_out",
    "logout": "sign_out",
    "log out": "sign_out",
    "whoami": "whoami",
    "who am i": "whoami",
}


@dataclass
class Session:
    session_id: str
    username: str
    messages: list[dict] = field(default_factory=list)
    updated: float = field(default_factory=time.time)
    saved: bool = False


@dataclass(frozen=True)
class Incoming:
    team_id: str
    user: str
    channel: str
    text: str
    ts: str
    thread_ts: str | None
    is_dm: bool

    @property
    def reply_thread(self) -> str | None:
        """Channels always answer in a thread; DMs only when asked in one."""
        return self.thread_ts or (None if self.is_dm else self.ts)

    @property
    def session_key(self) -> tuple[str, str, str, str]:
        return (self.team_id, self.channel, self.thread_ts or ("dm" if self.is_dm else self.ts), self.user)


_sessions: OrderedDict[tuple, Session] = OrderedDict()
_busy: set[tuple[str, str]] = set()
_recent: dict[tuple[str, str], deque[float]] = {}
_seen_events: OrderedDict[str, None] = OrderedDict()


def _reset_for_tests() -> None:
    _sessions.clear()
    _busy.clear()
    _recent.clear()
    _seen_events.clear()


def parse(payload: dict[str, Any]) -> Incoming | None:
    """The message to answer from an Events API payload, or None to ignore it."""
    event = payload.get("event") or {}
    etype = event.get("type")
    # Ignore bots (including Pulse itself), edits, joins and other subtypes.
    if event.get("bot_id") or event.get("subtype") or not event.get("user"):
        return None
    if etype == "message" and event.get("channel_type") == "im":
        is_dm = True
    elif etype == "app_mention":
        is_dm = False
        if event.get("channel") not in get_settings().slack.allowed_channel_ids():
            return None
    else:
        return None
    text = _MENTION.sub("", event.get("text") or "").strip()
    return Incoming(
        team_id=str(payload.get("team_id") or event.get("team") or ""),
        user=event["user"],
        channel=event["channel"],
        text=text,
        ts=event.get("ts", ""),
        thread_ts=event.get("thread_ts"),
        is_dm=is_dm,
    )


def _first_time(event_id: str) -> bool:
    if not event_id:
        return True
    if event_id in _seen_events:
        return False
    _seen_events[event_id] = None
    while len(_seen_events) > 2000:
        _seen_events.popitem(last=False)
    return True


def _rate_limited(team_id: str, user: str, now: float) -> bool:
    window = _recent.setdefault((team_id, user), deque())
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= MAX_MESSAGES_PER_MINUTE:
        return True
    window.append(now)
    return False


def to_mrkdwn(text: str) -> str:
    """The model's Markdown, made readable in Slack."""
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", text)
    out = re.sub(r"\*\*(.+?)\*\*", r"*\1*", out)
    out = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"*\1*", out)
    out = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", out)
    return out.strip()


def read_only_config(query: str) -> dict[str, Any]:
    """The skill config for this question, with every write tool removed."""
    from ..orchestrator import build_orchestrated_config
    from ..skill_router import classify_query
    from ..tool_registry import WRITE_TOOL_NAMES

    try:
        skill = classify_query(query)
        mode = getattr(skill, "name", None) or "sre"
    except Exception:
        mode = "sre"
    if mode == "view_designer":
        mode = "sre"  # dashboards can't be shown in Slack
    config = build_orchestrated_config(mode, query=query)
    blocked = set(config.get("write_tools") or ()) | WRITE_TOOL_NAMES | _EXTRA_EXCLUDED_TOOLS
    tool_defs = [t for t in config["tool_defs"] if t.get("name") not in blocked]
    tool_map = {k: v for k, v in config["tool_map"].items() if k not in blocked}
    system = config["system_prompt"]
    if isinstance(system, list):
        system = [*system, {"type": "text", "text": SLACK_PROMPT}]
    else:
        system = f"{system}\n{SLACK_PROMPT}"
    return {"mode": mode, "system_prompt": system, "tool_defs": tool_defs, "tool_map": tool_map}


def _session(msg: Incoming, username: str, now: float) -> Session:
    for key in [k for k, s in _sessions.items() if now - s.updated > SESSION_IDLE_SECONDS]:
        del _sessions[key]
    session = _sessions.get(msg.session_key)
    if session is None or session.username != username:
        session = Session(session_id=str(uuid.uuid4()), username=username)
        _sessions[msg.session_key] = session
    _sessions.move_to_end(msg.session_key)
    while len(_sessions) > MAX_SESSIONS:
        _sessions.popitem(last=False)
    session.updated = now
    return session


def _trim(messages: list[dict], limit: int) -> None:
    """Keep the newest turns, starting at a plain user message (never mid tool exchange)."""
    if len(messages) <= limit:
        return
    cut = len(messages) - limit
    while cut < len(messages):
        m = messages[cut]
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            break
        cut += 1
    del messages[:cut]


async def _reply(msg: Incoming, text: str, *, private: bool = False) -> None:
    if private and not msg.is_dm:
        await web_api.post_ephemeral(msg.channel, msg.user, text, thread_ts=msg.thread_ts)
    else:
        await web_api.post_message(msg.channel, text, thread_ts=msg.reply_thread)


async def _send_sign_in(msg: Incoming, reason: str) -> None:
    try:
        link = signin.link_for(msg.team_id, msg.user)
    except Exception as e:
        logger.error("Could not make a Slack sign-in link: %s", e)
        await _reply(msg, "Slack sign-in isn't set up on this Pulse yet. Ask your Pulse admin.", private=True)
        return
    text = f"{reason} <{link}|Sign in to OpenShift> (link works once, for 10 minutes, and only for you)."
    # The link is personal: in a channel it goes only to the asker.
    await _reply(msg, text, private=True)


async def _command(msg: Incoming, command: str) -> None:
    if command == "help":
        await _reply(msg, HELP)
    elif command == "sign_in":
        await _send_sign_in(msg, "Here's your sign-in link.")
    elif command == "sign_out":
        removed = identity_store.delete_identity(msg.team_id, msg.user)
        for key in [k for k in _sessions if k[0] == msg.team_id and k[3] == msg.user]:
            del _sessions[key]
        await _reply(
            msg, "Signed out. I no longer hold a token for you." if removed else "You weren't signed in.", private=True
        )
    elif command == "whoami":
        identity = identity_store.get_identity(msg.team_id, msg.user)
        await _reply(
            msg, signin.describe(identity) if identity else "You're not signed in. Say `sign in`.", private=True
        )


async def handle(payload: dict[str, Any]) -> None:
    """Answer one Slack event. Never raises."""
    try:
        if not _first_time(str(payload.get("event_id") or "")):
            return
        msg = parse(payload)
        if msg is None:
            return
        await _handle(msg)
    except Exception:
        logger.exception("Slack event failed")


async def _handle(msg: Incoming) -> None:
    command = _COMMANDS.get(msg.text.lower().rstrip(".!?"))
    if command:
        await _command(msg, command)
        return
    if not msg.text:
        await _reply(msg, HELP)
        return

    now = time.time()
    if _rate_limited(msg.team_id, msg.user, now):
        await _reply(msg, "That's a lot of questions at once. Give me a minute.", private=True)
        return

    identity = await signin.token_for(msg.team_id, msg.user)
    if identity is None:
        await _send_sign_in(msg, "To answer, I need to act as you on the cluster.")
        return
    try:
        username = await whoami(identity.access_token)
    except SignInError:
        # Revoked, expired early, or the cluster's login changed. Forget it.
        identity_store.delete_identity(msg.team_id, msg.user)
        await _send_sign_in(msg, "Your OpenShift sign-in stopped working.")
        return

    busy_key = (msg.team_id, msg.user)
    if busy_key in _busy:
        await _reply(msg, "I'm still working on your last question.", private=True)
        return
    _busy.add(busy_key)
    try:
        await _answer(msg, username, identity.access_token, now)
    finally:
        _busy.discard(busy_key)
    identity_store.touch(msg.team_id, msg.user)


async def _answer(msg: Incoming, username: str, token: str, now: float) -> None:
    from ..agent import create_async_client, run_agent_streaming
    from ..request_context import set_current_user

    session = _session(msg, username, now)
    placeholder_ts = await web_api.post_message(msg.channel, PLACEHOLDER, thread_ts=msg.reply_thread)
    config = read_only_config(msg.text)
    turn_start = len(session.messages)
    session.messages.append({"role": "user", "content": msg.text})
    components: list[str] = []

    async def on_component(name: str, spec: dict) -> None:
        components.append(str(spec.get("kind") or name))

    async def on_confirm(tool_name: str, tool_input: dict) -> bool:
        return False  # no write tools are offered; refuse anything that asks anyway

    set_current_user(username)
    try:
        answer = await run_agent_streaming(
            client=create_async_client(),
            messages=session.messages,
            system_prompt=config["system_prompt"],
            tool_defs=config["tool_defs"],
            tool_map=config["tool_map"],
            write_tools=set(),
            on_confirm=on_confirm,
            on_component=on_component,
            mode=config["mode"],
            user_token=token,
        )
    except Exception:
        del session.messages[turn_start:]
        logger.exception("Slack turn failed for %s", username)
        await web_api.replace_message(
            msg.channel,
            placeholder_ts,
            "Something went wrong answering that. Try again, or ask in Pulse.",
            thread_ts=msg.reply_thread,
        )
        return

    text = to_mrkdwn(answer or "") or "I couldn't find an answer to that."
    pulse_url = get_settings().slack.pulse_url.rstrip("/")
    if components and pulse_url:
        text += f"\n\n_Some of this is easier to read in Pulse:_ <{pulse_url}|Open Pulse>"
    await web_api.replace_message(msg.channel, placeholder_ts, text, thread_ts=msg.reply_thread)
    _trim(session.messages, get_settings().server.max_conversation_messages)
    _record(session, msg.text, answer or "", components)


def _record(session: Session, question: str, answer: str, components: list[str]) -> None:
    """Chat history under the OpenShift username, mode ``slack`` (the audit trail)."""
    from .. import chat_history

    if not session.saved:
        chat_history.create_session(session.session_id, session.username, "slack")
    chat_history.save_turn(
        session.session_id,
        question,
        answer,
        components=[{"kind": c} for c in components] or None,
        is_first_turn=not session.saved,
    )
    session.saved = True
