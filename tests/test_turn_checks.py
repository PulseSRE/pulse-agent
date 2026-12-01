"""Turn checks: guidance in tool results and a read-back after a change (sre_agent/turn_checks.py)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sre_agent.turn_checks import FAILED_READ_NOTE, TurnChecks, with_note


@pytest.fixture(autouse=True)
def _turn_checks_on(monkeypatch):
    """conftest turns them off for scripted tests; these are about them."""
    from sre_agent.config import _reset_settings

    monkeypatch.setenv("PULSE_AGENT_TURN_CHECKS", "true")
    _reset_settings()
    yield
    _reset_settings()


# ---------------------------------------------------------------------------
# TurnChecks on its own
# ---------------------------------------------------------------------------


def test_a_failed_read_gets_the_unverified_note():
    checks = TurnChecks()
    assert checks.note_for("get_pod_logs", {}, is_write=False, ok=False) == FAILED_READ_NOTE
    assert checks.note_for("get_pod_logs", {}, is_write=False, ok=True) == ""


def test_an_applied_write_names_its_target_and_asks_for_a_read_back():
    checks = TurnChecks()
    note = checks.note_for(
        "scale_workload", {"kind": "Deployment", "name": "checkout", "namespace": "shop"}, is_write=True, ok=True
    )
    assert "Deployment shop/checkout" in note
    assert "read it back" in note


def test_the_deployment_tools_infer_the_kind():
    checks = TurnChecks()
    note = checks.note_for("rollback_deployment", {"name": "api", "namespace": "prod"}, is_write=True, ok=True)
    assert "Deployment prod/api" in note


def test_a_write_not_read_back_sends_the_turn_back_once():
    checks = TurnChecks()
    checks.note_for("restart_workload", {"name": "api", "namespace": "prod"}, is_write=True, ok=True)
    first = checks.completion_nudge()
    assert "prod/api" in first
    assert checks.completion_nudge() == ""


def test_a_read_after_the_write_satisfies_the_check():
    checks = TurnChecks()
    checks.note_for("restart_workload", {"name": "api"}, is_write=True, ok=True)
    checks.note_for("list_pods", {}, is_write=False, ok=True)
    assert checks.completion_nudge() == ""


def test_a_failed_read_does_not_count_as_verification():
    checks = TurnChecks()
    checks.note_for("restart_workload", {"name": "api"}, is_write=True, ok=True)
    checks.note_for("list_pods", {}, is_write=False, ok=False)
    assert checks.completion_nudge() != ""


def test_a_denied_or_failed_write_needs_no_read_back():
    checks = TurnChecks()
    assert checks.note_for("scale_workload", {"name": "api"}, is_write=True, ok=False) == ""
    assert checks.completion_nudge() == ""


def test_writes_with_nothing_to_read_back_are_exempt():
    checks = TurnChecks()
    assert checks.note_for("propose_git_change", {}, is_write=True, ok=True) == ""
    assert checks.completion_nudge() == ""


def test_the_setting_turns_them_off_in_the_loop(monkeypatch):
    from sre_agent.config import _reset_settings

    monkeypatch.setenv("PULSE_AGENT_TURN_CHECKS", "false")
    _reset_settings()
    client = _ScriptedClient(
        [
            ([_tool("w1", "restart_workload", {"name": "api", "namespace": "prod"})], "tool_use"),
            ([_text("Restarted.")], "end_turn"),
        ]
    )
    _run(client, {"restart_workload": _mock_tool("restarted")}, {"restart_workload"})
    assert len(client.requests) == 2
    assert "[Pulse]" not in json.dumps(client.requests[1])


def test_disabled_checks_do_nothing():
    checks = TurnChecks(enabled=False)
    assert checks.note_for("get_pod_logs", {}, is_write=False, ok=False) == ""
    assert checks.note_for("scale_workload", {"name": "x"}, is_write=True, ok=True) == ""
    assert checks.completion_nudge() == ""


def test_notes_append_to_text_and_block_results():
    assert with_note("out", "n") == "out\n\nn"
    blocks = [{"type": "image", "source": {}}]
    assert with_note(blocks, "n")[-1] == {"type": "text", "text": "n"}
    assert with_note("out", "") == "out"


# ---------------------------------------------------------------------------
# In the agent loop
# ---------------------------------------------------------------------------


class _Stream:
    def __init__(self, blocks, stop):
        self._msg = SimpleNamespace(content=blocks, stop_reason=stop, usage=None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        blocks = self._msg.content

        async def gen():
            # Text reaches the loop as streamed deltas, as from the API.
            for b in blocks:
                if b.type == "text":
                    yield SimpleNamespace(
                        type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=b.text)
                    )

        return gen()

    async def get_final_message(self):
        return self._msg


def _tool(id_, name, args):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=args)


def _text(t):
    return SimpleNamespace(type="text", text=t)


class _ScriptedClient:
    def __init__(self, script):
        self.script = list(script)
        self.requests: list[list] = []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs.get("messages"), default=str)))
        blocks, stop = self.script.pop(0)
        return _Stream(blocks, stop)


def _run(client, tool_map, write_tools):
    from sre_agent.agent import run_agent_streaming

    async def confirm(*_a, **_k):
        return True

    return asyncio.run(
        run_agent_streaming(
            client=client,
            messages=[{"role": "user", "content": "scale checkout in shop to 5"}],
            system_prompt="s",
            tool_defs=[],
            tool_map=tool_map,
            write_tools=write_tools,
            on_confirm=confirm,
            honor_plan_requests=False,
        )
    )


def _mock_tool(result):
    tool = MagicMock()
    tool.call.return_value = result
    return tool


def test_the_loop_asks_for_a_read_back_after_an_unverified_write():
    client = _ScriptedClient(
        [
            (
                [_tool("w1", "scale_workload", {"kind": "Deployment", "name": "checkout", "namespace": "shop"})],
                "tool_use",
            ),
            ([_text("Scaled checkout to 5.")], "end_turn"),
            ([_tool("r1", "list_pods", {"namespace": "shop"})], "tool_use"),
            ([_text("5 of 5 pods are running.")], "end_turn"),
        ]
    )
    text = _run(
        client,
        {"scale_workload": _mock_tool("scaled to 5"), "list_pods": _mock_tool("5 Running")},
        {"scale_workload"},
    )
    assert len(client.requests) == 4
    write_result = json.dumps(client.requests[1])
    assert "Change applied to Deployment shop/checkout" in write_result
    assert "have not read it back" in json.dumps(client.requests[2][-1])
    assert "Scaled checkout to 5." in text and "5 of 5 pods are running." in text


def test_the_loop_does_not_nudge_when_the_write_was_read_back():
    client = _ScriptedClient(
        [
            ([_tool("w1", "scale_workload", {"name": "checkout", "namespace": "shop"})], "tool_use"),
            ([_tool("r1", "list_pods", {"namespace": "shop"})], "tool_use"),
            ([_text("5 of 5 running.")], "end_turn"),
        ]
    )
    _run(client, {"scale_workload": _mock_tool("ok"), "list_pods": _mock_tool("5 Running")}, {"scale_workload"})
    assert len(client.requests) == 3


def test_the_loop_nudges_only_once():
    client = _ScriptedClient(
        [
            ([_tool("w1", "restart_workload", {"name": "api", "namespace": "prod"})], "tool_use"),
            ([_text("Restarted.")], "end_turn"),
            ([_text("I'll leave it there.")], "end_turn"),
        ]
    )
    text = _run(client, {"restart_workload": _mock_tool("restarted")}, {"restart_workload"})
    assert len(client.requests) == 3
    assert "I'll leave it there." in text


def test_a_failed_read_result_carries_the_note():
    failing = MagicMock()
    failing.call.side_effect = RuntimeError("boom")
    client = _ScriptedClient(
        [
            ([_tool("r1", "get_pod_logs", {"namespace": "shop"})], "tool_use"),
            ([_text("Could not read the logs.")], "end_turn"),
        ]
    )
    _run(client, {"get_pod_logs": failing}, set())
    assert "not evidence either way" in json.dumps(client.requests[1])
