"""Live Kubernetes resource dependency graph.

Builds an in-memory graph from K8s API data:
- Nodes: Pods, Deployments, StatefulSets, DaemonSets, Jobs, CronJobs,
  Services, Ingresses, Routes, HPAs, NetworkPolicies, ServiceAccounts,
  PVCs, ConfigMaps, Secrets, Nodes, HelmReleases
- Edges: ownerReferences, service selectors, volume mounts, ingress backends,
  route backends, HPA scale targets, network policy selectors, service accounts,
  helm instance labels, node scheduling
- Refreshed every scan cycle, stored as adjacency dict

Used by: skill selector (topology-aware routing), fix planner (blast radius),
plan runtime (parallel branch isolation), investigation prompts.
"""

from __future__ import annotations

import functools
import logging
import time
import types
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("pulse_agent.dependency_graph")


@dataclass
class ResourceNode:
    """A node in the dependency graph."""

    kind: str  # Pod, Deployment, Service, etc.
    name: str
    namespace: str
    labels: dict = field(default_factory=dict)


@dataclass
class ResourceEdge:
    """An edge in the dependency graph."""

    source: str  # "kind/namespace/name"
    target: str  # "kind/namespace/name"
    relationship: str  # owns, selects, mounts, references, uses, routes_to, applies_to, scales, manages, schedules


def _resource_key(kind: str, namespace: str, name: str) -> str:
    return f"{kind}/{namespace}/{name}"


def _items(list_call: Callable[[], Any]) -> list:
    """The objects a list call returns, or none when it is refused or fails."""
    from .errors import ToolError
    from .k8s_client import safe

    result = safe(list_call)
    return [] if isinstance(result, ToolError) else result.items


def _optional(api: str):
    """A loader for an API a cluster may not have: its failure leaves the rest of the graph."""

    def wrap(load):
        @functools.wraps(load)
        def run(self) -> None:
            try:
                load(self)
            except Exception:
                logger.debug("%s unavailable for topology", api, exc_info=True)

        return run

    return wrap


class DependencyGraph:
    """In-memory resource dependency graph."""

    def __init__(self):
        self._nodes: dict[str, ResourceNode] = {}
        self._edges: list[ResourceEdge] = []
        self._adjacency: dict[str, list[str]] = {}  # key -> [downstream keys]
        self._reverse: dict[str, list[str]] = {}  # key -> [upstream keys]
        self._last_refresh: float = 0

    @property
    def node_count(self) -> int:
        return len(self._nodes)

    @property
    def edge_count(self) -> int:
        return len(self._edges)

    def add_node(self, kind: str, namespace: str, name: str, labels: dict | None = None) -> str:
        key = _resource_key(kind, namespace, name)
        self._nodes[key] = ResourceNode(kind=kind, name=name, namespace=namespace, labels=labels or {})
        if key not in self._adjacency:
            self._adjacency[key] = []
        if key not in self._reverse:
            self._reverse[key] = []
        return key

    def add_edge(self, source_key: str, target_key: str, relationship: str) -> None:
        self._edges.append(ResourceEdge(source=source_key, target=target_key, relationship=relationship))
        if source_key not in self._adjacency:
            self._adjacency[source_key] = []
        self._adjacency[source_key].append(target_key)
        if target_key not in self._reverse:
            self._reverse[target_key] = []
        self._reverse[target_key].append(source_key)

    def upstream_dependencies(self, kind: str, namespace: str, name: str) -> list[str]:
        """Get resources that this resource depends on (upstream)."""
        key = _resource_key(kind, namespace, name)
        return list(self._reverse.get(key, []))

    def downstream_blast_radius(self, kind: str, namespace: str, name: str) -> list[str]:
        """Get resources that depend on this resource (downstream blast radius)."""
        key = _resource_key(kind, namespace, name)
        result: list[str] = []
        visited: set[str] = set()
        queue = deque(self._adjacency.get(key, []))
        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)
            result.append(current)
            queue.extend(self._adjacency.get(current, []))
        return result

    def related_resources(self, kind: str, namespace: str, name: str) -> list[str]:
        """Get all related resources (upstream + downstream)."""
        up = set(self.upstream_dependencies(kind, namespace, name))
        down = set(self.downstream_blast_radius(kind, namespace, name))
        return sorted(up | down)

    def get_node(self, key: str) -> ResourceNode | None:
        return self._nodes.get(key)

    def get_nodes(self) -> types.MappingProxyType[str, ResourceNode]:
        """Return a read-only view of all nodes (key → ResourceNode)."""
        return types.MappingProxyType(self._nodes)

    def get_edges(self) -> tuple[ResourceEdge, ...]:
        """Return an immutable snapshot of all edges."""
        return tuple(self._edges)

    def clear(self) -> None:
        self._nodes.clear()
        self._edges.clear()
        self._adjacency.clear()
        self._reverse.clear()

    def refresh_from_cluster(self) -> None:
        """Refresh the graph from live K8s API data.

        Built aside and swapped in whole: readers (topology, blast radius) never
        see a half-filled graph, and a refresh that fails keeps the last one.
        """
        fresh = DependencyGraph()
        try:
            fresh._load_workloads()
            fresh._load_batch()
            pods = fresh._load_pods()
            fresh._load_services()
            fresh._load_networking()
            fresh._load_routes()
            fresh._load_hpas()
            fresh._load_helm_releases()
            fresh._load_nodes(pods)
        except Exception:
            logger.debug("Failed to refresh dependency graph", exc_info=True)
            return
        self._nodes, self._edges = fresh._nodes, fresh._edges
        self._adjacency, self._reverse = fresh._adjacency, fresh._reverse
        self._last_refresh = time.time()
        logger.info("Dependency graph refreshed: %d nodes, %d edges", self.node_count, self.edge_count)

    def _add_object(self, kind: str, obj, *, owners: bool = False) -> str:
        """Add an API object as a node, and an "owns" edge from each owner if asked."""
        ns = obj.metadata.namespace
        key = self.add_node(kind, ns, obj.metadata.name, dict(obj.metadata.labels or {}))
        for ref in (obj.metadata.owner_references or []) if owners else []:
            owner_ns = "" if ref.kind == "Node" else ns
            owner_key = _resource_key(ref.kind, owner_ns, ref.name)
            if owner_key not in self._nodes:
                self.add_node(ref.kind, owner_ns, ref.name)
            self.add_edge(owner_key, key, "owns")
        return key

    def _link_if_present(self, source: str, kind: str, namespace: str, name: str, relationship: str) -> None:
        target = _resource_key(kind, namespace, name)
        if target in self._nodes:
            self.add_edge(source, target, relationship)

    def _pods_by_namespace(self) -> dict[str, list[tuple[str, ResourceNode]]]:
        pods: dict[str, list[tuple[str, ResourceNode]]] = {}
        for key, node in self._nodes.items():
            if node.kind == "Pod":
                pods.setdefault(node.namespace, []).append((key, node))
        return pods

    def _load_workloads(self) -> None:
        from .k8s_client import get_apps_client

        apps = get_apps_client()
        for d in _items(apps.list_deployment_for_all_namespaces):
            self._add_object("Deployment", d)
        for ss in _items(apps.list_stateful_set_for_all_namespaces):
            self._add_object("StatefulSet", ss)
        # ReplicaSets (explicit — ownerReferences link to Deployment)
        for rs in _items(apps.list_replica_set_for_all_namespaces):
            self._add_object("ReplicaSet", rs, owners=True)
        for ds in _items(apps.list_daemon_set_for_all_namespaces):
            self._add_object("DaemonSet", ds)

    @_optional("Batch API")
    def _load_batch(self) -> None:
        from .k8s_client import get_batch_client

        batch = get_batch_client()
        for job in _items(batch.list_job_for_all_namespaces):
            self._add_object("Job", job, owners=True)
        for cj in _items(batch.list_cron_job_for_all_namespaces):
            self._add_object("CronJob", cj)

    def _load_pods(self) -> list:
        from .k8s_client import get_core_client

        pods = _items(get_core_client().list_pod_for_all_namespaces)
        for p in pods:
            ns = p.metadata.namespace
            pod_key = self._add_object("Pod", p, owners=True)

            # Volume mounts → PVC, ConfigMap, Secret
            for vol in p.spec.volumes or []:
                if vol.persistent_volume_claim:
                    pvc_key = self.add_node("PVC", ns, vol.persistent_volume_claim.claim_name)
                    self.add_edge(pod_key, pvc_key, "mounts")
                if vol.config_map:
                    self.add_edge(pod_key, self.add_node("ConfigMap", ns, vol.config_map.name), "references")
                if vol.secret:
                    self.add_edge(pod_key, self.add_node("Secret", ns, vol.secret.secret_name), "references")

            sa_name = getattr(p.spec, "service_account_name", None)
            if sa_name:
                self.add_edge(pod_key, self.add_node("ServiceAccount", ns, sa_name), "uses")
        return pods

    def _load_services(self) -> None:
        """Services → the pods they select."""
        from .k8s_client import get_core_client

        pods = self._pods_by_namespace()
        for svc in _items(get_core_client().list_service_for_all_namespaces):
            ns = svc.metadata.namespace
            svc_key = self.add_node("Service", ns, svc.metadata.name)
            self._link_selected(svc_key, svc.spec.selector or {}, pods.get(ns, []), "selects")

    def _link_selected(
        self, source: str, selector: dict, pods: list[tuple[str, ResourceNode]], relationship: str
    ) -> None:
        for pod_key, node in pods:
            if all(node.labels.get(k) == v for k, v in selector.items()):
                self.add_edge(source, pod_key, relationship)

    @_optional("Networking API")
    def _load_networking(self) -> None:
        """Ingresses → Service backends, NetworkPolicies → the pods they apply to."""
        from .k8s_client import get_networking_client

        networking = get_networking_client()
        for ing in _items(networking.list_ingress_for_all_namespaces):
            ns = ing.metadata.namespace
            ing_key = self.add_node("Ingress", ns, ing.metadata.name)
            paths = [path for rule in ing.spec.rules or [] if rule.http for path in rule.http.paths or []]
            for path in paths:
                backend = getattr(path, "backend", None)
                if backend and backend.service:
                    self._link_if_present(ing_key, "Service", ns, backend.service.name, "routes_to")

        pods = self._pods_by_namespace()
        for np in _items(networking.list_network_policy_for_all_namespaces):
            ns = np.metadata.namespace
            np_key = self.add_node("NetworkPolicy", ns, np.metadata.name)
            selector = (np.spec.pod_selector.match_labels or {}) if np.spec.pod_selector else {}
            self._link_selected(np_key, selector, pods.get(ns, []), "applies_to")

    @_optional("OpenShift Route API")
    def _load_routes(self) -> None:
        from .errors import ToolError
        from .k8s_client import get_custom_client, safe

        custom = get_custom_client()
        routes = safe(lambda: custom.list_cluster_custom_object("route.openshift.io", "v1", "routes"))
        if isinstance(routes, ToolError):
            return
        for r in routes.get("items", []):
            ns = r["metadata"]["namespace"]
            route_key = self.add_node("Route", ns, r["metadata"]["name"])
            svc_name = r.get("spec", {}).get("to", {}).get("name", "")
            if svc_name:
                self._link_if_present(route_key, "Service", ns, svc_name, "routes_to")

    @_optional("Autoscaling API")
    def _load_hpas(self) -> None:
        """HPAs → their scale targets."""
        from .k8s_client import get_autoscaling_client

        for hpa in _items(get_autoscaling_client().list_horizontal_pod_autoscaler_for_all_namespaces):
            ns = hpa.metadata.namespace
            hpa_key = self.add_node("HPA", ns, hpa.metadata.name)
            ref = hpa.spec.scale_target_ref
            if ref:
                self._link_if_present(hpa_key, ref.kind, ns, ref.name, "scales")

    @_optional("Helm release discovery")
    def _load_helm_releases(self) -> None:
        """Helm releases (stored as Secrets with owner=helm label) → what they manage."""
        from .k8s_client import get_core_client

        core = get_core_client()
        for s in _items(lambda: core.list_secret_for_all_namespaces(label_selector="owner=helm")):
            labels = dict(s.metadata.labels or {})
            release_name = labels.get("name", "")
            if not release_name or labels.get("status") != "deployed":
                continue
            ns = s.metadata.namespace
            helm_key = self.add_node("HelmRelease", ns, release_name, labels)
            for node_key, node in self._nodes.items():
                if node.namespace == ns and node.labels.get("app.kubernetes.io/instance") == release_name:
                    self.add_edge(helm_key, node_key, "manages")

    def _load_nodes(self, pods: list) -> None:
        """Cluster nodes → the pods scheduled on them."""
        from .k8s_client import get_core_client

        for n in _items(get_core_client().list_node):
            self.add_node("Node", "", n.metadata.name, dict(n.metadata.labels or {}))
        for p in pods:
            node_key = _resource_key("Node", "", getattr(p.spec, "node_name", None) or "")
            if node_key in self._nodes:
                self._link_if_present(node_key, "Pod", p.metadata.namespace, p.metadata.name, "schedules")

    def summary(self) -> dict:
        """Return a summary of the graph for analytics."""
        kinds: dict[str, int] = {}
        for node in self._nodes.values():
            kinds[node.kind] = kinds.get(node.kind, 0) + 1
        return {
            "nodes": self.node_count,
            "edges": self.edge_count,
            "kinds": kinds,
            "last_refresh": self._last_refresh,
        }

    def memory_stats(self) -> dict:
        """Return memory-related stats for the debug endpoint."""
        stats = self.summary()
        stats["adjacency_keys"] = len(self._adjacency)
        stats["reverse_keys"] = len(self._reverse)
        stats["metrics_cache_entries"] = len(_metrics_cache)
        return stats


# Metrics cache
_metrics_cache: dict[str, tuple[float, tuple[dict, dict]]] = {}
_METRICS_TTL = 30


_MAX_METRICS_CACHE_ENTRIES = 100


def _fetch_metrics(namespace: str = "") -> tuple[dict[str, dict], dict[str, dict]]:
    """Fetch CPU/memory metrics from metrics-server with 30s TTL cache.

    Returns (node_metrics_by_name, pod_metrics_by_key) where key is "namespace/name".
    Returns ({}, {}) if metrics-server is unavailable.
    """
    cache_key = namespace or "__all__"
    now = time.time()
    cached = _metrics_cache.get(cache_key)
    if cached and now - cached[0] < _METRICS_TTL:
        return cached[1]

    # Evict expired entries to prevent unbounded growth
    expired = [k for k, (ts, _) in _metrics_cache.items() if now - ts > _METRICS_TTL]
    for k in expired:
        del _metrics_cache[k]
    # Hard cap: if still too large, drop oldest entries
    if len(_metrics_cache) >= _MAX_METRICS_CACHE_ENTRIES:
        oldest = sorted(_metrics_cache, key=lambda k: _metrics_cache[k][0])
        for k in oldest[: len(_metrics_cache) - _MAX_METRICS_CACHE_ENTRIES + 1]:
            del _metrics_cache[k]

    node_metrics: dict[str, dict] = {}
    pod_metrics: dict[str, dict] = {}

    try:
        from .errors import ToolError
        from .k8s_client import get_core_client, get_custom_client, safe
        from .units import format_cpu, format_memory, parse_cpu_millicores, parse_memory_bytes

        custom = get_custom_client()

        raw_nodes = safe(lambda: custom.list_cluster_custom_object("metrics.k8s.io", "v1beta1", "nodes"))
        if not isinstance(raw_nodes, ToolError):
            core = get_core_client()
            node_list = safe(lambda: core.list_node())
            capacity_map: dict[str, dict] = {}
            if not isinstance(node_list, ToolError):
                for n in node_list.items:
                    cap = n.status.capacity or {}
                    capacity_map[n.metadata.name] = {
                        "cpu": str(cap.get("cpu", "0")),
                        "memory": str(cap.get("memory", "0")),
                    }
            for item in raw_nodes.get("items", []):
                name = item["metadata"]["name"]
                usage = item.get("usage", {})
                cap = capacity_map.get(name, {})
                cpu_usage_m = parse_cpu_millicores(usage.get("cpu", "0"))
                cpu_cap_m = parse_cpu_millicores(cap.get("cpu", "0"))
                mem_usage_b = parse_memory_bytes(usage.get("memory", "0"))
                mem_cap_b = parse_memory_bytes(cap.get("memory", "0"))
                node_metrics[name] = {
                    "cpu_usage": format_cpu(cpu_usage_m),
                    "cpu_capacity": format_cpu(cpu_cap_m),
                    "memory_usage": format_memory(mem_usage_b),
                    "memory_capacity": format_memory(mem_cap_b),
                    "cpu_usage_m": cpu_usage_m,
                    "cpu_capacity_m": cpu_cap_m,
                    "memory_usage_b": mem_usage_b,
                    "memory_capacity_b": mem_cap_b,
                }

        if namespace:
            raw_pods = safe(
                lambda: custom.list_namespaced_custom_object("metrics.k8s.io", "v1beta1", namespace, "pods")
            )
        else:
            raw_pods = safe(lambda: custom.list_cluster_custom_object("metrics.k8s.io", "v1beta1", "pods"))
        if not isinstance(raw_pods, ToolError):
            for item in raw_pods.get("items", []):
                ns = item["metadata"]["namespace"]
                name = item["metadata"]["name"]
                containers = item.get("containers", [])
                total_cpu_m = sum(parse_cpu_millicores(c.get("usage", {}).get("cpu", "0")) for c in containers)
                total_mem_b = sum(parse_memory_bytes(c.get("usage", {}).get("memory", "0")) for c in containers)
                pod_metrics[f"{ns}/{name}"] = {
                    "cpu_usage": format_cpu(total_cpu_m),
                    "memory_usage": format_memory(total_mem_b),
                    "cpu_usage_m": total_cpu_m,
                    "memory_usage_b": total_mem_b,
                }

    except Exception:
        logger.debug("Metrics-server unavailable for topology enrichment", exc_info=True)

    result = (node_metrics, pod_metrics)
    _metrics_cache[cache_key] = (now, result)
    return result


# Singleton
_graph: DependencyGraph | None = None


def get_dependency_graph() -> DependencyGraph:
    global _graph
    if _graph is None:
        _graph = DependencyGraph()
    return _graph
