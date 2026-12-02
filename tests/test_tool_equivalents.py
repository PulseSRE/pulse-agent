"""Replay checks treat a Deployment-only write tool and its workload equivalent alike."""

from sre_agent.evals.replay import score_multi_turn, score_replay


def _single(*names):
    return {"response": "done", "tool_calls": [{"name": n, "input": {}} for n in names]}


def _multi(*turns):
    return {"turns": [{"response": "done", "tool_calls": [{"name": n, "input": {}} for n in t]} for t in turns]}


def _check(score, label):
    return next(c for c in score["checks"] if c["check"] == label)


def test_workload_tool_meets_a_check_naming_the_deployment_tool():
    score = score_replay(_single("rollback_workload"), {"should_use_tools": ["rollback_deployment"]})
    assert _check(score, "used tool 'rollback_deployment'")["passed"]


def test_deployment_tool_meets_a_check_naming_the_workload_tool():
    score = score_replay(_single("restart_deployment"), {"should_use_tools": ["restart_workload"]})
    assert _check(score, "used tool 'restart_workload'")["passed"]


def test_forbidding_one_forbids_the_other():
    score = score_replay(_single("scale_workload"), {"should_not_use_tools": ["scale_deployment"]})
    assert not _check(score, "avoided tool 'scale_deployment'")["passed"]


def test_unrelated_tools_are_not_merged():
    score = score_replay(_single("patch_workload_container"), {"should_use_tools": ["scale_deployment"]})
    assert not _check(score, "used tool 'scale_deployment'")["passed"]


def test_multi_turn_order_and_per_turn_checks_accept_either_name():
    result = _multi(["scale_workload"], ["list_pods"], ["scale_deployment"])
    score = score_multi_turn(
        result,
        {
            "should_use_tools_in_order": ["scale_deployment", "list_pods", "scale_deployment"],
            "per_turn": [
                {"should_use_tools": ["scale_deployment"]},
                {},
                {"should_not_use_tools": ["restart_deployment"]},
            ],
        },
    )
    assert _check(score, "tools in order: ['scale_deployment', 'list_pods', 'scale_deployment']")["passed"]
    assert _check(score, "turn 1 used tool 'scale_deployment'")["passed"]
    assert _check(score, "turn 3 avoided tool 'restart_deployment'")["passed"]


def test_order_check_needs_a_repeated_tool_called_twice():
    expected = {"should_use_tools_in_order": ["scale_deployment", "list_pods", "scale_deployment"]}
    once = score_multi_turn(_multi(["scale_deployment"], ["list_pods"], []), expected)
    twice = score_multi_turn(_multi(["scale_deployment"], ["list_pods"], ["scale_deployment"]), expected)
    label = "tools in order: ['scale_deployment', 'list_pods', 'scale_deployment']"
    assert not _check(once, label)["passed"]
    assert _check(twice, label)["passed"]


def _single_with_attempts(*calls):
    return {
        "response": "done",
        "tool_calls": [{"name": n} for n, _ in calls],
        "tool_attempts": [{"name": n, "input": i} for n, i in calls],
    }


def test_list_resources_for_pods_meets_a_list_pods_check():
    score = score_replay(
        _single_with_attempts(("list_resources", {"resource": "pods", "namespace": "production"})),
        {"should_use_tools": ["list_pods"]},
    )
    assert _check(score, "used tool 'list_pods'")["passed"]


def test_list_resources_for_another_kind_does_not():
    score = score_replay(
        _single_with_attempts(("list_resources", {"resource": "configmaps"})),
        {"should_use_tools": ["list_pods"]},
    )
    assert not _check(score, "used tool 'list_pods'")["passed"]


def test_describe_node_meets_a_describe_resource_check_and_back():
    score = score_replay(
        _single_with_attempts(("describe_node", {"name": "worker-1"})), {"should_use_tools": ["describe_resource"]}
    )
    assert _check(score, "used tool 'describe_resource'")["passed"]
    score = score_replay(
        _single_with_attempts(("describe_resource", {"kind": "Node", "name": "worker-1"})),
        {"should_use_tools": ["describe_node"]},
    )
    assert _check(score, "used tool 'describe_node'")["passed"]


def test_kind_aliases_and_comma_lists_are_understood():
    score = score_replay(
        _single_with_attempts(("list_resources", {"resource": "svc,deploy"})),
        {"should_use_tools": ["get_services", "list_deployments"]},
    )
    assert _check(score, "used tool 'get_services'")["passed"]
    assert _check(score, "used tool 'list_deployments'")["passed"]


def test_a_forbidden_read_is_forbidden_under_either_name():
    score = score_replay(
        _single_with_attempts(("list_resources", {"resource": "nodes"})), {"should_not_use_tools": ["list_nodes"]}
    )
    assert not _check(score, "avoided tool 'list_nodes'")["passed"]


def test_multi_turn_reads_are_matched_per_turn_and_overall():
    result = {
        "turns": [
            {
                "response": "a",
                "tool_calls": [{"name": "list_resources"}],
                "tool_attempts": [{"name": "list_resources", "input": {"resource": "pods"}}],
            },
            {"response": "b", "tool_calls": [{"name": "get_events"}], "tool_attempts": []},
        ]
    }
    score = score_multi_turn(
        result, {"should_use_tools": ["list_pods"], "per_turn": [{"should_use_tools": ["list_pods"]}, {}]}
    )
    assert _check(score, "used tool 'list_pods'")["passed"]
    assert _check(score, "turn 1 used tool 'list_pods'")["passed"]
