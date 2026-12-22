"""Saved thinking must fit the request that sends it back.

``_BindingClient`` enforces the API's rule: a thinking block is signed over the
system prompt, the tools and every message before it, and a request carrying a
block whose signature no longer matches gets the same 400 the API returns.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anthropic
import pytest

import sre_agent.agent as agent_mod
from sre_agent.agent import run_agent_streaming
from sre_agent.evals.replay import _for_turn
from sre_agent.thinking_blocks import drop_thinking, is_binding_error
from sre_agent.tool_images import attach_image

_REQ = SimpleNamespace(method="POST", url="https://api.anthropic.com/v1/messages")


def _binding_error(where: str = "messages.1.content.0") -> anthropic.APIStatusError:
    text = f"{where}: Invalid `signature` in `thinking` block. The block is bound to a different conversation."
    return anthropic.APIStatusError(
        text, response=SimpleNamespace(status_code=400, headers={}, request=_REQ), body=None
    )


def _signature(kwargs: dict, before: list) -> str:
    return json.dumps([kwargs["system"], kwargs["tools"], before], sort_keys=True, default=str)


def _without_thinking(message: dict) -> dict:
    # Leaving out a run of thinking blocks is not a change to the prefix.
    content = message["content"]
    if isinstance(content, list):
        content = [b for b in content if b.get("type") != "thinking"]
    return {**message, "content": content}


class _BindingClient:
    """Plays a script of tool names (or None to finish), checking every thinking block it is sent."""

    def __init__(self, script: list[str | None], refuse_first: bool = False):
        self.script, self.refuse_first = list(script), refuse_first
        self.requests: list[dict] = []
        self.thinking_seen: list[int] = []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        history = json.loads(json.dumps(kwargs["messages"], default=str))
        self.requests.append({**kwargs, "messages": history})
        return self._Context(self, kwargs, history)

    class _Context:
        def __init__(self, client, kwargs, history):
            self.client, self.kwargs, self.history = client, kwargs, history

        async def __aenter__(self):
            seen = 0
            for i, message in enumerate(self.history):
                for j, block in enumerate(message["content"] if isinstance(message["content"], list) else []):
                    if block.get("type") != "thinking":
                        continue
                    seen += 1
                    before = [_without_thinking(m) for m in self.history[:i]]
                    if block["signature"] != _signature(self.kwargs, before) or self.client.refuse_first:
                        self.client.refuse_first = False
                        raise _binding_error(f"messages.{i}.content.{j}")
            self.client.thinking_seen.append(seen)
            return self

        async def __aexit__(self, *exc):
            return False

        async def __aiter__(self):
            return
            yield

        async def get_final_message(self):
            step = self.client.script.pop(0)
            before = [_without_thinking(m) for m in self.history]
            thinking = SimpleNamespace(type="thinking", thinking="hm", signature=_signature(self.kwargs, before))
            if step is None:
                content = [thinking, SimpleNamespace(type="text", text="Done.")]
                return SimpleNamespace(stop_reason="end_turn", content=content, usage=None)
            use = SimpleNamespace(type="tool_use", id=f"t{len(self.client.requests)}", name=step, input={})
            return SimpleNamespace(stop_reason="tool_use", content=[thinking, use], usage=None)


def _tool(name: str, result: str):
    return SimpleNamespace(name=name, call=lambda _input: result, to_dict=lambda: {"name": name})


@pytest.fixture(autouse=True)
def _loop(monkeypatch):
    monkeypatch.setenv("PULSE_AGENT_HARNESS", "0")
    fresh = agent_mod.CircuitBreaker(failure_threshold=5, recovery_timeout=60)
    with patch.object(agent_mod, "_circuit_breaker", fresh), patch.object(agent_mod.asyncio, "sleep", AsyncMock()):
        yield


async def _turn(client, messages, text, system="You are Pulse.", result="3 pods running"):
    messages.append({"role": "user", "content": text})
    tool = _tool("list_pods", result)
    answer = await run_agent_streaming(
        client=client,
        messages=messages,
        system_prompt=system,
        tool_defs=[tool.to_dict()],
        tool_map={"list_pods": tool},
        honor_plan_requests=False,
    )
    messages.append({"role": "assistant", "content": answer})


@pytest.mark.asyncio
async def test_a_follow_up_with_a_new_system_prompt_is_accepted():
    client, messages = _BindingClient(["list_pods", None, "list_pods", None]), []
    await _turn(client, messages, "why is api down?", system="Context: 1 pod failing.")
    await _turn(client, messages, "and its memory?", system="Context: 0 pods failing.")
    assert len(client.requests) == 4  # nothing was refused and retried
    # The first turn's tool call and result are still there for the follow-up.
    assert any(b.get("type") == "tool_result" for m in client.requests[2]["messages"] for b in _blocks(m))


@pytest.mark.asyncio
async def test_thinking_is_kept_within_a_turn():
    client, messages = _BindingClient(["list_pods", "list_pods", None]), []
    await _turn(client, messages, "why is api down?")
    assert client.thinking_seen == [0, 1, 2]


@pytest.mark.asyncio
async def test_shortening_old_results_does_not_break_a_long_turn():
    client, messages = _BindingClient(["list_pods"] * 8 + [None]), []
    await _turn(client, messages, "audit everything", result="x" * 30_000)
    assert len(client.requests) == 9
    assert "earlier tool result compacted" in json.dumps(client.requests[-1]["messages"])


@pytest.mark.asyncio
async def test_removing_an_old_screenshot_does_not_break_the_turn():
    client, messages = _BindingClient(["list_pods", "list_pods", None]), []
    await _turn(client, messages, "check the page", result=attach_image("rendered", "aGk="))
    assert len(client.requests) == 3
    assert "earlier screenshot was removed" in json.dumps(client.requests[-1]["messages"])


@pytest.mark.asyncio
async def test_a_refusal_for_another_reason_is_retried_without_thinking():
    client, messages = _BindingClient(["list_pods", None], refuse_first=True), []
    await _turn(client, messages, "why is api down?")
    assert messages[-1]["content"] == ""  # finished: this client streams no text
    assert client.thinking_seen == [0, 0]


def _blocks(message: dict) -> list:
    return message["content"] if isinstance(message["content"], list) else []


class TestDropThinking:
    def test_from_a_point_on_and_empty_messages_go(self):
        t = {"type": "thinking", "thinking": "a", "signature": "s"}
        text = {"type": "text", "text": "x"}
        messages = [
            {"role": "assistant", "content": [t, text]},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "d"}]},
            {"role": "assistant", "content": [t, text]},
        ]
        same = messages
        assert drop_thinking(messages, start=1) == 2
        assert same is messages
        assert [m["content"] for m in messages] == [[t, text], "q", [text]]
        assert drop_thinking(messages) == 1
        assert drop_thinking(messages) == 0

    def test_only_the_binding_error_counts(self):
        assert is_binding_error(_binding_error())
        assert not is_binding_error(ValueError("thinking block bound to a different conversation"))


def test_replay_gives_each_turn_its_own_system_prompt():
    assert _for_turn("sys", 1) == "sys"
    assert _for_turn("sys", 2) != _for_turn("sys", 3)
    blocks = [{"type": "text", "text": "sys"}]
    assert _for_turn(blocks, 2)[0] == blocks[0] and len(_for_turn(blocks, 2)) == 2 and len(blocks) == 1
