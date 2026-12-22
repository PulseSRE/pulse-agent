"""Who the current chat request is for, visible to tools.

Set once per agent WebSocket connection. Tools run in an executor, but
``agent._in_context`` copies the context into it, so a tool reads the user of
the conversation that called it rather than trusting a parameter the model
filled in.
"""

from __future__ import annotations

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


_turn: ContextVar[TurnSignals | None] = ContextVar("pulse_turn_signals", default=None)


def begin_turn(messages: list[dict] | None = None) -> TurnSignals:
    signals = TurnSignals(plan_awaiting_build=plan_awaiting_build(messages or []))
    _turn.set(signals)
    return signals


def _tool_uses(content: object) -> list[str]:
    if not isinstance(content, list):
        return []
    names = []
    for block in content:
        btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        if btype == "tool_use":
            name = block.get("name") if isinstance(block, dict) else getattr(block, "name", None)
            if name:
                names.append(name)
    return names


def plan_awaiting_build(messages: list[dict]) -> bool:
    """Whether an earlier assistant turn showed a dashboard plan not yet built.

    Reads the tool_use blocks the conversation carries between turns: the last
    plan_dashboard must come after the last create_dashboard.
    """
    last_plan = last_create = -1
    i = 0
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for name in _tool_uses(msg.get("content")):
            i += 1
            if name == "plan_dashboard":
                last_plan = i
            elif name == "create_dashboard":
                last_create = i
    return last_plan > last_create


def current_turn() -> TurnSignals | None:
    return _turn.get()
