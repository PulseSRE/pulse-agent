"""A dashboard plan is shown to the person before anything is saved.

The view-designer skill said "wait for approval" after plan_dashboard, but only
in the prompt: the model planned and saved in the same turn, then spent the
person's "Looks good, build it" turn second-guessing what it had saved
(view_incident_triage failed the live gate two runs in three). create_dashboard
now refuses to save in the turn a plan was shown.
"""

import contextvars
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from sre_agent.request_context import begin_turn, current_turn, plan_awaiting_build
from sre_agent.view_planner import plan_dashboard
from sre_agent.view_tools import SIGNAL_PREFIX, create_dashboard

ROWS = "Row 1 — Pod Status, Restarts\nRow 2 — Memory chart"


def _use(name: str, *, as_dict: bool = True):
    if as_dict:
        return {"type": "tool_use", "id": f"id-{name}", "name": name, "input": {}}
    return SimpleNamespace(type="tool_use", id=f"id-{name}", name=name, input={})


def _assistant(*names: str, as_dict: bool = True) -> dict:
    return {"role": "assistant", "content": [_use(n, as_dict=as_dict) for n in names]}


def _in_turn(messages, fn):
    """Run fn in a fresh context with this turn's signals, as the agent loop does."""

    def run():
        begin_turn(messages)
        return fn()

    return contextvars.copy_context().run(run)


def _plan():
    return plan_dashboard.call({"title": "Triage", "rows": ROWS})


def _create():
    return create_dashboard.call({"title": "Triage"})


def _saved(text: str) -> bool:
    if SIGNAL_PREFIX not in text:
        return False
    return json.loads(text.split(SIGNAL_PREFIX, 1)[1])["type"] == "view_spec"


class TestPlanAwaitingBuild:
    def test_empty_history(self):
        assert plan_awaiting_build([]) is False

    def test_plan_not_yet_built(self):
        msgs = [{"role": "user", "content": "make a dashboard"}, _assistant("get_events", "plan_dashboard")]
        assert plan_awaiting_build(msgs) is True

    def test_plan_already_built(self):
        msgs = [_assistant("plan_dashboard"), _assistant("create_dashboard")]
        assert plan_awaiting_build(msgs) is False

    def test_new_plan_after_an_earlier_build(self):
        msgs = [_assistant("plan_dashboard"), _assistant("create_dashboard"), _assistant("plan_dashboard")]
        assert plan_awaiting_build(msgs) is True

    def test_sdk_content_blocks(self):
        assert plan_awaiting_build([_assistant("plan_dashboard", as_dict=False)]) is True

    def test_text_only_history_and_user_tool_results_ignored(self):
        msgs = [
            {"role": "assistant", "content": "Here is the plan"},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "plan_dashboard"}]},
        ]
        assert plan_awaiting_build(msgs) is False


class TestCreateDashboard:
    def test_refused_in_the_turn_a_plan_was_shown(self):
        def turn():
            plan = _plan()
            return plan, _create()

        plan, result = _in_turn([{"role": "user", "content": "make a triage dashboard"}], turn)
        assert "Shall I build this?" in plan
        assert "end your reply" in plan
        assert not _saved(result)
        assert result.startswith("Not saved: you showed a dashboard plan in this turn")

    def test_saves_once_the_person_has_seen_the_plan(self):
        history = [
            {"role": "user", "content": "make a triage dashboard"},
            _assistant("plan_dashboard"),
            {"role": "user", "content": "Looks good, build it."},
        ]
        assert _saved(_in_turn(history, _create))

    def test_re_planning_in_the_approval_turn_still_saves(self):
        history = [_assistant("plan_dashboard"), {"role": "user", "content": "build it, but add a log viewer"}]

        def turn():
            _plan()
            return _create()

        assert _saved(_in_turn(history, turn))

    def test_without_a_plan_saves_as_before(self):
        # "Just build it", adding to an existing view, and monitor-created views.
        assert _saved(_in_turn([{"role": "user", "content": "just build it"}], _create))

    def test_a_built_plan_does_not_approve_a_new_one(self):
        history = [
            _assistant("plan_dashboard"),
            _assistant("create_dashboard"),
            {"role": "user", "content": "now one for staging"},
        ]

        def turn():
            _plan()
            return _create()

        assert not _saved(_in_turn(history, turn))

    def test_outside_an_agent_turn_saves(self):
        # Direct callers (REST, tests) have no turn signals and are not gated.
        ctx = contextvars.Context()
        assert ctx.run(current_turn) is None
        assert _saved(ctx.run(_create))


@patch.dict("os.environ", {"PULSE_AGENT_HARNESS": "0"})
@pytest.mark.asyncio
async def test_inside_real_agent_turns():
    """The tools run in a pool thread with a copy of the turn's context; both turns behave."""
    from sre_agent.agent import run_agent_streaming
    from tests.test_agent import _MockAsyncStream

    def step(*names):
        return SimpleNamespace(
            stop_reason="tool_use",
            content=[
                SimpleNamespace(
                    type="tool_use",
                    id=f"c-{n}-{i}",
                    name=n,
                    input={"title": "Triage", "rows": ROWS} if n == "plan_dashboard" else {"title": "Triage"},
                )
                for i, n in enumerate(names)
            ],
        )

    done = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")])
    tool_map = {"plan_dashboard": plan_dashboard, "create_dashboard": create_dashboard}

    def results(messages, start):
        return [
            block["content"]
            for m in messages[start:]
            if m["role"] == "user" and isinstance(m["content"], list)
            for block in m["content"]
        ]

    client = MagicMock()
    client.messages.stream = MagicMock(
        side_effect=[
            _MockAsyncStream(step("plan_dashboard")),
            _MockAsyncStream(step("create_dashboard")),
            _MockAsyncStream(done),
            _MockAsyncStream(step("create_dashboard")),
            _MockAsyncStream(done),
        ]
    )
    messages = [{"role": "user", "content": "Create an incident triage dashboard"}]
    kwargs = dict(client=client, system_prompt="t", tool_defs=[], tool_map=tool_map)

    await run_agent_streaming(messages=messages, **kwargs)
    turn1 = results(messages, 0)
    assert "Shall I build this?" in turn1[0]
    assert turn1[1].startswith("Not saved: you showed a dashboard plan")

    start = len(messages)
    messages.append({"role": "user", "content": "Looks good, build it."})
    await run_agent_streaming(messages=messages, **kwargs)
    assert _saved(results(messages, start)[0])
