"""Who the current chat request is for, visible to tools.

Set once per agent WebSocket connection. Tools run in an executor, but
``agent._in_context`` copies the context into it, so a tool reads the user of
the conversation that called it rather than trusting a parameter the model
filled in.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field

_current_user: ContextVar[str | None] = ContextVar("pulse_current_user", default=None)

ANONYMOUS = "anonymous"


def set_current_user(user: str | None) -> None:
    _current_user.set(user)


def get_current_user() -> str | None:
    """The authenticated user of this request, or None if there is none."""
    user = _current_user.get()
    if not user or user == ANONYMOUS:
        return None
    return user


def turn_owner() -> str:
    """Who to record as the owner of something this turn learned.

    "" outside a chat session (the monitor, the CLI), which means shared. A chat
    whose user could not be identified gets ANONYMOUS, which no reader matches.
    """
    return _current_user.get() or ""


@dataclass
class TurnSignals:
    """What happened in one agent turn that routing and tool learning need.

    Created by ``run_agent_streaming`` and read by whoever records the turn
    afterwards. Tools run in an executor with a *copy* of the context, so they
    see this same object and can append to it.
    """

    # The tools the model was actually offered, after adaptive selection —
    # not the skill's full tool set, which is a superset it never saw.
    offered_tools: list[str] | None = None
    # Skills the agent pulled in by name with skill_load. Loading a different
    # skill than routing chose is the agent saying routing picked wrong.
    loaded_skills: list[str] = field(default_factory=list)
    # plan_dashboard was called in this turn. A plan is shown so the person can
    # change it; create_dashboard refuses to save in the same turn.
    planned_dashboard: bool = False
    # A plan_dashboard from an earlier turn has not been followed by a
    # create_dashboard yet: the person has seen it, so this turn may build.
    plan_awaiting_build: bool = False
    # The person has seen a plan or said they do not need one. False means the
    # agent loop refuses create_dashboard for the turn (dashboard_build_allowed).
    may_build_dashboard: bool = True


_turn: ContextVar[TurnSignals | None] = ContextVar("pulse_turn_signals", default=None)


def begin_turn(messages: list[dict] | None = None) -> TurnSignals:
    signals = TurnSignals(
        plan_awaiting_build=plan_awaiting_build(messages or []),
        may_build_dashboard=dashboard_build_allowed(messages or []),
    )
    _turn.set(signals)
    return signals


def _field(block: object, name: str) -> object:
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)


def _blocks(messages: list[dict], role: str, kind: str) -> list[object]:
    return [
        block
        for msg in messages
        if msg.get("role") == role and isinstance(msg.get("content"), list)
        for block in msg["content"]
        if _field(block, "type") == kind
    ]


def _unsaved_calls(messages: list[dict]) -> set[object]:
    """Ids of create_dashboard calls answered "Not saved ...": refused, or held back for fixes."""
    ids = set()
    for block in _blocks(messages, "user", "tool_result"):
        content = _field(block, "content")
        if isinstance(content, list):
            content = " ".join(str(_field(b, "text") or "") for b in content)
        if isinstance(content, str) and "Not saved" in content[:80]:
            ids.add(_field(block, "tool_use_id"))
    return ids


def plan_awaiting_build(messages: list[dict]) -> bool:
    """Whether an earlier assistant turn showed a dashboard plan not yet built.

    Reads the tool_use blocks the conversation carries between turns: the last
    plan_dashboard must come after the last create_dashboard that saved. A
    refused call built nothing, so the plan before it is still waiting.
    """
    unsaved = _unsaved_calls(messages)
    waiting = False
    for block in _blocks(messages, "assistant", "tool_use"):
        name = _field(block, "name")
        if name == "plan_dashboard":
            waiting = True
        elif name == "create_dashboard" and _field(block, "id") not in unsaved:
            waiting = False
    return waiting


# "just build it", "no need to check the plan with me", "skip the plan".
_PLAN_WAIVED = re.compile(
    r"\bjust\s+(?:build|create|make|save)\b"
    r"|\bno\s+need\s+(?:to|for)\b[^.!?\n]{0,40}\b(?:plan|check|ask|confirm|approv\w*)\b"
    r"|\b(?:skip|without)\s+(?:the\s+|a\s+|any\s+)?(?:plan(?:ning)?|asking|checking|confirming)\b"
    r"|\b(?:don'?t|do\s+not|you\s+needn'?t)\s+(?:need\s+to\s+)?(?:ask|check|confirm|plan|show\s+me\s+(?:the|a)\s+plan)\b",
    re.IGNORECASE,
)
_BUILD_APPROVED = re.compile(
    r"^\s*(?:yes|yep|yeah|ok(?:ay)?|sure|approved?|confirm(?:ed)?|lgtm|perfect|great|do\s+it|go\s+ahead|looks?\s+good)\b"
    r"|\b(?:build|save|create|ship)\s+(?:it|that|this)\b",
    re.IGNORECASE,
)
_NOT_YET = re.compile(
    r"\b(?:don'?t|do\s+not|not|never|before\s+you|hold\s+off(?:\s+on)?|wait\s+to)\s+(?:\w+\s+){0,2}?"
    r"(?:build|building|save|saving|create|creating|make|making)\b",
    re.IGNORECASE,
)
_PLAN_WORDS = re.compile(r"\b(?:plan|layout|rows?|widgets?)\b", re.IGNORECASE)

DASHBOARD_PLAN_FIRST = (
    "Not saved: the user has not seen a plan for this dashboard. Call plan_dashboard with the title and rows "
    "(or write the plan in your reply if that tool is not offered), then end your reply with the plan and ask whether to build it or what to change. Build it with "
    "create_dashboard after they answer. Do not say the dashboard was created."
)


def _last_assistant_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        texts = [b.get("text") if isinstance(b, dict) else getattr(b, "text", None) for b in content or []]
        text = "\n".join(t for t in texts if isinstance(t, str))
        if text:
            return text
    return ""


def dashboard_build_allowed(messages: list[dict]) -> bool:
    """Whether the person has seen a plan for a dashboard, or said they do not need one.

    The refusal in create_dashboard only covered a plan shown in the same turn,
    so a model that skipped the plan saved straight away ("build me a dashboard
    of these findings"). A plan written as text, without plan_dashboard, counts
    once the person answers it with an approval.
    """
    from .action_policy import latest_user_text

    text = latest_user_text(messages)
    if not text:
        return True  # nobody asked in words: no person to show a plan to
    if _NOT_YET.search(text):
        return False
    if plan_awaiting_build(messages) or _PLAN_WAIVED.search(text):
        return True
    return bool(_BUILD_APPROVED.search(text) and _PLAN_WORDS.search(_last_assistant_text(messages)))


def current_turn() -> TurnSignals | None:
    return _turn.get()
