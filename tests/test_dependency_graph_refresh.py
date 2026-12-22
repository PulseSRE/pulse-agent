"""A graph refresh is all or nothing, and the topology endpoint's grouping helpers."""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sre_agent.api import topology_rest as topo
from sre_agent.dependency_graph import DependencyGraph


def _meta(name, ns="shop", labels=None, owners=None):
    return SimpleNamespace(name=name, namespace=ns, labels=labels or {}, owner_references=owners or [])


def _pod(name, **labels):
    spec = SimpleNamespace(volumes=[], service_account_name="web-sa", node_name="worker-1")
    owner = SimpleNamespace(kind="ReplicaSet", name="web-1")
    return SimpleNamespace(metadata=_meta(name, labels=labels, owners=[owner]), spec=spec)


def _clients():
    def empty():
        return SimpleNamespace(items=[])

    core, apps, other = MagicMock(), MagicMock(), MagicMock()
    for client in (core, apps, other):
        client.configure_mock(
            **{
                f"{call}.side_effect": lambda **_: empty()
                for call in (
                    "list_deployment_for_all_namespaces",
                    "list_stateful_set_for_all_namespaces",
                    "list_replica_set_for_all_namespaces",
                    "list_daemon_set_for_all_namespaces",
                    "list_job_for_all_namespaces",
                    "list_cron_job_for_all_namespaces",
                    "list_ingress_for_all_namespaces",
                    "list_network_policy_for_all_namespaces",
                    "list_horizontal_pod_autoscaler_for_all_namespaces",
                    "list_secret_for_all_namespaces",
                )
            }
        )
    core.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=[_pod("web-1-a", app="web")])
    core.list_service_for_all_namespaces.return_value = SimpleNamespace(
        items=[
            SimpleNamespace(metadata=_meta("web"), spec=SimpleNamespace(selector={"app": "web"})),
            SimpleNamespace(metadata=_meta("web", ns="other"), spec=SimpleNamespace(selector={"app": "web"})),
        ]
    )
    core.list_node.return_value = SimpleNamespace(items=[SimpleNamespace(metadata=_meta("worker-1", ns=""))])
    other.list_cluster_custom_object.return_value = {"items": []}
    return core, apps, other


def _patched(core, apps, other):
    stack = ExitStack()
    for name, client in {
        "get_core_client": core,
        "get_apps_client": apps,
        "get_batch_client": other,
        "get_networking_client": other,
        "get_autoscaling_client": other,
        "get_custom_client": other,
    }.items():
        stack.enter_context(patch(f"sre_agent.k8s_client.{name}", return_value=client))
    return stack


def _edges(graph):
    return {(e.source, e.relationship, e.target) for e in graph.get_edges()}


def test_refresh_links_owner_selector_account_and_node():
    graph = DependencyGraph()
    with _patched(*_clients()):
        graph.refresh_from_cluster()
    pod = "Pod/shop/web-1-a"
    assert _edges(graph) == {
        ("ReplicaSet/shop/web-1", "owns", pod),
        (pod, "uses", "ServiceAccount/shop/web-sa"),
        # Only the Service in the pod's own namespace selects it.
        ("Service/shop/web", "selects", pod),
        ("Node//worker-1", "schedules", pod),
    }


def test_a_failed_refresh_keeps_the_last_graph():
    graph = DependencyGraph()
    clients = _clients()
    with _patched(*clients):
        graph.refresh_from_cluster()
    before, when = _edges(graph), graph._last_refresh
    with _patched(*clients), patch("sre_agent.k8s_client.get_core_client", side_effect=RuntimeError("no config")):
        graph.refresh_from_cluster()
    assert _edges(graph) == before
    assert graph._last_refresh == when


def test_readers_never_see_a_half_filled_graph():
    graph = DependencyGraph()
    core, apps, other = _clients()
    with _patched(core, apps, other):
        graph.refresh_from_cluster()
        full = graph.node_count
        seen: list[int] = []

        def nodes_during_refresh(**_):
            seen.append(graph.node_count)
            return SimpleNamespace(items=[])

        core.list_node.side_effect = nodes_during_refresh
        graph.refresh_from_cluster()
    assert seen == [full]


def test_group_by_node_uses_the_scheduling_edge():
    graph = DependencyGraph()
    with _patched(*_clients()):
        graph.refresh_from_cluster()
    nodes = topo._topology_nodes(graph, {"Pod", "Node", "Service"}, "node", {}, {}, set())
    groups = {n["id"]: n["group"] for n in nodes}
    assert groups["Pod/shop/web-1-a"] == "worker-1"
    assert groups["Node//worker-1"] == "worker-1"
    assert groups["Service/shop/web"] == "unscheduled"


def test_large_groups_are_capped_with_a_count():
    nodes = [{"id": str(i), "kind": "Pod", "namespace": "shop", "group": "a"} for i in range(23)]
    capped = topo._cap_groups(nodes)
    assert len(capped) == 21
    assert capped[-1]["name"] == "+ 3 more"
