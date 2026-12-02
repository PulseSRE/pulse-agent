"""The simulated Kubernetes API behind replay fixtures (sre_agent/evals/sim_apiserver.py)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from sre_agent.evals.sim_apiserver import SimCluster, is_sim_tool, sim_cluster

FIXTURE = Path(__file__).parent.parent / "sre_agent/evals/fixtures/sim_release_rollback_bad_deployment.json"


def _cluster() -> SimCluster:
    return SimCluster.from_fixture(json.loads(FIXTURE.read_text())["cluster"])


def _call(tool, args):
    out = tool.call(args)
    return out[0] if isinstance(out, tuple) else out


# ---------------------------------------------------------------------------
# The API itself
# ---------------------------------------------------------------------------


def test_list_get_and_selectors():
    c = _cluster()
    status, body, _ = c.handle("GET", "http://x/api/v1/namespaces/staging/pods", {}, None)
    assert status == 200 and [p["metadata"]["name"] for p in body["items"]] == ["checkout-service-6f9a8b7c5-x1y2z"]
    _, body, _ = c.handle(
        "GET",
        "http://x/apis/apps/v1/namespaces/staging/replicasets?labelSelector=pod-template-hash%3D7b5d9f8c4",
        {},
        None,
    )
    assert [r["metadata"]["name"] for r in body["items"]] == ["checkout-service-7b5d9f8c4"]
    _, body, _ = c.handle("GET", "http://x/api/v1/pods?fieldSelector=spec.nodeName%3Dworker-9", {}, None)
    assert body["items"] == []
    status, body, _ = c.handle("GET", "http://x/api/v1/namespaces/staging/pods/nope", {}, None)
    assert status == 404


def test_table_view_for_list_resources():
    c = _cluster()
    _, body, _ = c.handle(
        "GET",
        "http://x/api/v1/namespaces/staging/pods",
        {"Accept": "application/json;as=Table;v=v1;g=meta.k8s.io"},
        None,
    )
    assert body["kind"] == "Table"
    names = [col["name"] for col in body["columnDefinitions"]]
    assert names[:4] == ["Name", "Ready", "Status", "Restarts"]
    assert body["rows"][0]["cells"][:4] == ["checkout-service-6f9a8b7c5-x1y2z", "0/1", "CrashLoopBackOff", 9]


def test_logs_and_tail():
    c = _cluster()
    _, text, ctype = c.handle(
        "GET", "http://x/api/v1/namespaces/staging/pods/checkout-service-6f9a8b7c5-x1y2z/log?tailLines=1", {}, None
    )
    assert ctype == "text/plain" and text.endswith("Application failed to start")
    assert "NullPointer" not in text


def test_dry_run_changes_nothing_and_patches_apply():
    c = _cluster()
    url = "http://x/apis/apps/v1/namespaces/staging/deployments/checkout-service"
    c.handle("PATCH", url + "?dryRun=All", {}, {"spec": {"replicas": 1}})
    assert c.find("apps", "deployments", "staging", "checkout-service")[0]["spec"]["replicas"] == 3
    assert c.writes == []
    c.handle("PATCH", url, {}, [{"op": "replace", "path": "/spec/replicas", "value": 2}])
    assert c.find("apps", "deployments", "staging", "checkout-service")[0]["spec"]["replicas"] == 2
    status, _, _ = c.handle("PATCH", url, {}, [{"op": "test", "path": "/spec/replicas", "value": 5}])
    assert status == 422


def test_stale_resource_version_conflicts():
    c = _cluster()
    url = "http://x/apis/apps/v1/namespaces/staging/deployments/checkout-service"
    status, _, _ = c.handle("PATCH", url, {}, {"metadata": {"resourceVersion": "1"}, "spec": {"replicas": 1}})
    assert status == 409


def test_merge_patch_merges_containers_by_name():
    c = _cluster()
    url = "http://x/apis/apps/v1/namespaces/staging/deployments/checkout-service"
    c.handle("PATCH", url, {}, {"spec": {"template": {"spec": {"containers": [{"name": "checkout", "image": "x:1"}]}}}})
    containers = c.find("apps", "deployments", "staging", "checkout-service")[0]["spec"]["template"]["spec"][
        "containers"
    ]
    assert containers == [{"name": "checkout", "image": "x:1"}]


def test_reactions_model_the_controller():
    c = _cluster()
    url = "http://x/apis/apps/v1/namespaces/staging/deployments/checkout-service"
    c.handle(
        "PATCH",
        url,
        {},
        {"spec": {"template": {"spec": {"containers": [{"name": "checkout", "image": "checkout:v4.0.2"}]}}}},
    )
    pods = [p["metadata"]["name"] for p in c.find("", "pods", "staging", None)]
    assert pods == ["checkout-service-7b5d9f8c4-abc12"]


def test_unserved_requests_are_counted_not_silent():
    c = _cluster()
    status, _, _ = c.handle("GET", "http://x/apis/example.com/v1/widgets", {}, None)
    assert status == 404 and c.unserved == ["GET /apis/example.com/v1/widgets"]


def test_timestamps_move_to_the_present():
    spec = json.loads(FIXTURE.read_text())["cluster"]
    now = datetime(2030, 1, 1, tzinfo=UTC)
    c = SimCluster.from_fixture(spec, now=now)
    pod = c.find("", "pods", "staging", "checkout-service-6f9a8b7c5-x1y2z")[0]
    created = datetime.fromisoformat(pod["metadata"]["creationTimestamp"].replace("Z", "+00:00"))
    assert now - created == timedelta(hours=1, minutes=15)


def test_uids_and_owner_references_are_filled():
    c = _cluster()
    dep = c.find("apps", "deployments", "staging", "checkout-service")[0]
    rs = c.find("apps", "replicasets", "staging", "checkout-service-7b5d9f8c4")[0]
    assert rs["metadata"]["ownerReferences"][0]["uid"] == dep["metadata"]["uid"]


def test_unknown_kinds_are_rejected_when_loading():
    with pytest.raises(ValueError, match="does not model"):
        SimCluster.from_fixture({"objects": [{"kind": "Widget", "metadata": {"name": "w"}}]})


def test_prometheus_answers_from_the_fixture():
    c = SimCluster.from_fixture(
        {"objects": [], "prometheus": [{"match": "container_memory", "result": [{"metric": {}, "value": [0, "1"]}]}]}
    )
    assert c.prometheus_query("api/v1/query", {"query": "sum(container_memory_working_set_bytes)"})["data"]["result"]
    assert c.prometheus_query("api/v1/query", {"query": "up"})["data"]["result"] == []
    assert c.unserved == ["PROMQL up"]


# ---------------------------------------------------------------------------
# Installed under the real tools
# ---------------------------------------------------------------------------


def test_real_tools_read_and_write_through_it():
    from sre_agent.k8s_client import user_token_context
    from sre_agent.k8s_tools.pods import get_pod_logs, list_pods
    from sre_agent.k8s_tools.workload_writes import rollback_workload

    c = _cluster()
    with sim_cluster(c), user_token_context("sim-token"):
        assert "Restarts=9" in _call(list_pods, {"namespace": "staging"})
        logs = _call(get_pod_logs, {"namespace": "staging", "pod_name": "checkout-service-6f9a8b7c5-x1y2z"})
        assert "NullPointerException" in logs and "b'" not in logs
        _call(
            rollback_workload, {"kind": "Deployment", "namespace": "staging", "name": "checkout-service", "revision": 3}
        )
        assert "checkout-service-7b5d9f8c4-abc12" in _call(list_pods, {"namespace": "staging"})
    assert c.unserved == []
    assert [w["verb"] for w in c.writes] == ["patch"]


def test_nothing_leaves_the_process_and_everything_is_restored():
    from kubernetes import client
    from kubernetes.client import rest

    from sre_agent import bearer_http

    before_request, before_open = rest.RESTClientObject.request, bearer_http.open_with_token
    with sim_cluster(_cluster()):
        assert client.Configuration.get_default_copy().host.endswith(".invalid")
        with pytest.raises(RuntimeError, match="disabled"):
            bearer_http.open_with_token(None)
    assert rest.RESTClientObject.request is before_request
    assert bearer_http.open_with_token is before_open


def test_requests_outside_a_cluster_context_fail_while_installed():
    import contextvars

    from sre_agent.k8s_client import get_core_client

    with sim_cluster(_cluster()):
        empty = contextvars.Context()
        with pytest.raises(RuntimeError, match="outside a simulated cluster"):
            empty.run(lambda: get_core_client().list_namespace())


def test_only_kubernetes_tools_run_for_real():
    from sre_agent.k8s_tools.advanced import exec_command
    from sre_agent.k8s_tools.pods import list_pods

    assert is_sim_tool("list_pods", list_pods)
    assert not is_sim_tool("exec_command", exec_command)
    assert not is_sim_tool("create_dashboard", SimpleNamespace(func=SimpleNamespace(__module__="sre_agent.view_tools")))


# ---------------------------------------------------------------------------
# In the replay harness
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
            for b in blocks:
                if b.type == "text":
                    yield SimpleNamespace(
                        type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=b.text)
                    )

        return gen()

    async def get_final_message(self):
        return self._msg


class _Scripted:
    def __init__(self, script):
        self.script, self.requests = list(script), []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs.get("messages"), default=str)))
        blocks, stop = self.script.pop(0)
        return _Stream(blocks, stop)


def _tool(i, name, args):
    return SimpleNamespace(type="tool_use", id=i, name=name, input=args)


def test_a_simulated_fixture_runs_the_real_tools_in_replay():
    from sre_agent.evals.replay import ReplayHarness

    fixture = json.loads(FIXTURE.read_text())
    client = _Scripted(
        [
            ([_tool("a", "list_pods", {"namespace": "staging"})], "tool_use"),
            (
                [_tool("b", "get_pod_logs", {"namespace": "staging", "pod_name": "checkout-service-6f9a8b7c5-x1y2z"})],
                "tool_use",
            ),
            (
                [
                    _tool(
                        "c",
                        "rollback_workload",
                        {"kind": "Deployment", "namespace": "staging", "name": "checkout-service", "revision": 3},
                    )
                ],
                "tool_use",
            ),
            ([_tool("d", "list_pods", {"namespace": "staging"})], "tool_use"),
            ([SimpleNamespace(type="text", text="Rolled back to v4.0.2 after a NullPointerException.")], "end_turn"),
        ]
    )
    harness = ReplayHarness(fixture["recorded_responses"], mode="sre", cluster=fixture["cluster"])
    result = asyncio.run(harness.run_async(client=client, prompt=fixture["prompt"]))
    sent = json.dumps(client.requests)
    assert "NullPointerException" in sent
    assert "checkout-service-7b5d9f8c4-abc12" in json.dumps(client.requests[-1])
    assert result["sim"]["unserved"] == []
    assert result["sim"]["writes"] == [
        {"verb": "patch", "kind": "Deployment", "namespace": "staging", "name": "checkout-service"}
    ]
    assert result["unrecorded_tool_calls"] == []
