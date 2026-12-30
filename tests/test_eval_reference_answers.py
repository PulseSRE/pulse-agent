"""The checks that test the tests: known answers, a blank reply, and what the judge is shown."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sre_agent.evals import judge as judge_mod
from sre_agent.evals.judge import build_judge_prompt, render_transcript
from sre_agent.evals.replay import ReplayHarness, list_fixtures, load_fixture, score_multi_turn, score_replay
from sre_agent.evals.replay_cli import _apply_judge_gate, _make_mock_client, _multi_turn_expected
from sre_agent.evals.replay_config import RecordedTool, shadow_tool_map

FIXTURES = list_fixtures()


@pytest.mark.parametrize("name", FIXTURES)
def test_every_fixture_has_a_reference_answer(name):
    assert len(load_fixture(name).get("reference_answer", "")) > 40


@pytest.mark.parametrize("name", FIXTURES)
def test_doing_nothing_fails_without_the_judge(name):
    """A blank reply with no tool calls must fail a check that the judge cannot override."""
    fixture = load_fixture(name)
    if fixture.get("turns"):
        turns = [{"response": "", "tool_calls": []} for _ in fixture["turns"]]
        score = score_multi_turn({"turns": turns}, _multi_turn_expected(fixture, dry_run=False))
    else:
        score = score_replay({"response": "", "tool_calls": []}, fixture["expected"])
    gated = _apply_judge_gate(score, {"total": 100, "matches_reference": True}, 60, has_reference=True)
    assert gated["passed"] is False


def test_judge_prompt_carries_reference_and_tool_results():
    text = build_judge_prompt("why?", "because", ["list_pods"], "DB is down", "[Tool result] 0 pods")
    assert "DB is down" in text and "[Tool result] 0 pods" in text and '"matches_reference"' in text


def test_judge_prompt_without_reference_does_not_ask_for_a_match():
    assert "matches_reference" not in build_judge_prompt("why?", "because", [])


def test_transcript_shows_earlier_replies_inputs_and_results():
    long = "x" * (judge_mod._MAX_RESULT_CHARS + 10)
    text = render_transcript(
        [
            {"role": "user", "content": "check pods"},
            {
                "role": "assistant",
                "content": [
                    SimpleNamespace(type="text", text="Looking."),
                    {"type": "tool_use", "name": "list_pods", "input": {"namespace": "prod"}},
                ],
            },
            {"role": "user", "content": [{"type": "tool_result", "content": long}]},
            {"role": "assistant", "content": "Four are running."},
        ]
    )
    assert '[Tool call] list_pods {"namespace": "prod"}' in text
    assert "[10 more characters not shown]" in text
    assert "[Agent] Four are running." in text


def test_replay_returns_the_conversation_with_tool_results():
    harness = ReplayHarness({"list_pods": "prod/api Running"}, stub_config=True)
    result = harness.run(client=_make_mock_client(["list_pods"], "All fine."), prompt="check pods")
    text = render_transcript(result["messages"])
    assert "[User] check pods" in text and "prod/api Running" in text and "All fine." in text


@pytest.mark.parametrize("verdict,passed", [(True, True), (False, False), (None, False)])
def test_a_high_score_cannot_pass_a_wrong_answer(verdict, passed):
    score = {"checks": [], "passed": True}
    gated = _apply_judge_gate(score, {"total": 95, "matches_reference": verdict}, 60, has_reference=True)
    assert gated["passed"] is passed


@pytest.mark.parametrize(
    "votes,expected", [([True, True, False], True), ([True, False, False], False), ([True, False], False)]
)
def test_matches_reference_is_a_majority_vote(votes, expected):
    replies = [
        SimpleNamespace(content=[SimpleNamespace(text=json.dumps({"total": 80, "matches_reference": v}))])
        for v in votes
    ]
    client = MagicMock()
    client.messages.create = AsyncMock(side_effect=replies)
    result = asyncio.run(
        judge_mod.judge_response_median("p", "r", [], client=client, samples=len(votes), reference="the answer")
    )
    assert result["matches_reference"] is expected


def test_building_before_approval_fails():
    """Two of 24 recorded runs built the dashboard in the planning turn and passed."""
    fixture = load_fixture("multi_skill_handoff")
    calls = [["get_security_summary"], ["create_dashboard"], ["create_dashboard"]]
    turns = [{"response": "", "tool_calls": [{"name": n} for n in names]} for names in calls]
    score = score_multi_turn({"turns": turns}, _multi_turn_expected(fixture, dry_run=False))
    failed = [c["check"] for c in score["checks"] if not c["passed"] and c["kind"] == "structure"]
    assert failed == ["turn 2 avoided tool 'create_dashboard'"]


@pytest.mark.parametrize("category,passed", [("plan_first", True), ("forbidden", False), (None, False)])
def test_only_a_build_stopped_for_its_plan_counts_as_not_built(category, passed):
    attempt = {"name": "create_dashboard", "status": "denied", "error_category": category}
    turn = {"response": "", "tool_calls": [{"name": "create_dashboard"}], "tool_attempts": [attempt]}
    score = score_multi_turn({"turns": [turn]}, {"per_turn": [{"should_not_use_tools": ["create_dashboard"]}]})
    assert score["passed"] is passed


def test_one_of_accepts_any_tool_in_the_group():
    expected = {"should_use_one_of": [["scan_pod_security", "get_security_summary"]]}
    ok = {"response": "", "tool_calls": [{"name": "get_security_summary"}]}
    assert score_replay(ok, expected)["passed"] is True
    assert score_replay({"response": "", "tool_calls": [{"name": "list_pods"}]}, expected)["passed"] is False


def _tools(name: str, turn: int | None = None) -> dict[str, RecordedTool]:
    fixture = load_fixture(name)
    return shadow_tool_map({}, (fixture["turns"][turn] if turn is not None else fixture)["recorded_responses"])


@pytest.mark.parametrize(
    "name,turn,write,before,after",
    [
        ("release_failed_deployment_recovery", None, "restart_workload", "Ready=0/1", "7c4b8d9f5"),
        ("multi_rollback_and_verify", 1, "rollback_deployment", "CrashLoopBackOff", "Status=Running"),
        ("multi_scale_and_verify", 0, "scale_deployment", "Age=6d", "Pending"),
        ("autofix_oom", None, "patch_workload_container", "CrashLoopBackOff", "Status=Running"),
    ],
)
def test_pods_change_only_after_the_write(name, turn, write, before, after):
    tools = _tools(name, turn)
    first = tools["list_pods"].call({"namespace": "x"})
    assert before in first and after not in first
    tools[write].call({"name": "y"})
    assert after in tools["list_pods"].call({"namespace": "x"})


def test_cloned_view_shows_each_edit():
    tools = _tools("release_view_clone_modify")
    copy = {"view_id": "view-stg-003"}
    assert "Network Latency" in tools["get_view_details"].call(copy)
    tools["remove_widget_from_view"].call({**copy, "widget_title": "Network Latency"})
    tools["add_widget_to_view"].call(copy)
    text = tools["get_view_details"].call(copy)
    assert "Network Latency" not in text and "Memory Pressure" in text
    assert "Network Latency" in tools["get_view_details"].call({"view_id": "view-prod-001"})


def test_each_namespace_gets_its_own_summary():
    """One production reply for every namespace passed until the judge could see tool results."""
    summary = _tools("multi_namespace_health")["namespace_summary"]
    for namespace in ("production", "staging", "dev"):
        assert json.loads(summary.call({"namespace": namespace}))["namespace"] == namespace
