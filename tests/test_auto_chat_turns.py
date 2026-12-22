"""How one message in an auto-routed chat is routed and answered (`_AutoChat`)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sre_agent.api import ws_endpoints as ws


@pytest.mark.parametrize(
    ("content", "routed", "last", "expected"),
    [
        # A dashboard session keeps its skill until the topic clearly changes.
        ("make the chart wider", "sre", "view_designer", "view_designer"),
        ("why are pods crashlooping", "sre", "view_designer", "sre"),
        # A plain new topic follows the router.
        ("scan rbac for risky roles", "security", "sre", "security"),
        ("list nodes", "sre", "sre", "sre"),
    ],
)
def test_settle_intent(content, routed, last, expected):
    assert ws._settle_intent(content, routed, True, last) == expected


class _Socket:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)


def _chat():
    chat = ws._AutoChat(_Socket(), "s1", "alice", None)
    chat.messages.append({"role": "user", "content": "q"})
    return chat


def _turn():
    return ws._Turn(content="q", number=1, intent="sre", secondary=SimpleNamespace(name="security"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "answered", "empty"), [("pods ok", "", "sre", "security"), ("", "no risks", "security", "sre")]
)
async def test_one_empty_skill_is_named(first, second, answered, empty):
    chat = _chat()
    with patch.object(ws, "_persist_multi_skill_turn"):
        await chat._send_partial_result(_turn(), first, second)
    done = chat.websocket.sent[-1]
    assert done["type"] == "done"
    assert done["skill_name"] == answered
    assert done["multi_skill"] == {"skills": ["sre", "security"], "empty_skill": empty}
    assert f"{empty} skill did not return results" in done["full_response"]
    assert chat.messages[-1] == {"role": "assistant", "content": done["full_response"]}


@pytest.mark.asyncio
async def test_two_empty_skills_say_so():
    chat = _chat()
    with patch.object(ws, "_persist_multi_skill_turn"):
        await chat._send_partial_result(_turn(), "", "")
    assert "Both skills returned empty results" in chat.websocket.sent[-1]["full_response"]
    assert "multi_skill" not in chat.websocket.sent[-1]


@pytest.mark.asyncio
async def test_fallback_after_a_recorded_reply_still_ends_with_the_question():
    """A two-skill run that failed after saving its reply left the history ending
    in an assistant message, which the single-skill request then sent."""
    chat = ws._AutoChat(_Socket(), "s1", "alice", None)

    async def fails_late(turn):
        chat.messages.append({"role": "assistant", "content": "half"})
        raise RuntimeError("socket hiccup")

    seen: list[list[dict]] = []

    async def single(turn, system, config):
        seen.append([dict(m) for m in chat.messages])

    config = {"system_prompt": "p", "tool_map": {}, "tool_defs": [], "write_tools": set()}
    skill = SimpleNamespace(name="sre")
    with (
        patch.object(
            ws, "_classify_message", AsyncMock(return_value=("sre", True, skill, SimpleNamespace(name="security")))
        ),
        patch.object(ws, "build_orchestrated_config", return_value=config),
        patch.object(ws, "_turn_prompt", return_value=[]),
        patch.object(ws, "_model_reachable", return_value=True),
        patch.object(chat, "_answer_with_two_skills", fails_late),
        patch.object(chat, "_answer_with_one_skill", single),
    ):
        await chat.answer({}, "check pods", 1)
    assert [m["role"] for m in seen[0]] == ["user"]
