"""A simulated Kubernetes API server for replay fixtures.

Replay fixtures used to hold one canned reply per tool, so any tool the fixture
did not foresee answered "unavailable" and the agent was graded on a scenario
with holes in it. A fixture with a ``cluster`` section instead describes the
cluster itself: Kubernetes objects (as ``oc get -o yaml`` prints them), pod
logs, and reactions to writes. The agent's *real* tools run unchanged; this
module answers their HTTP requests from that state, at the one place every
Kubernetes client call goes through (``rest.RESTClientObject.request``). So:

- every read tool answers, with any arguments, in its production format;
- a write changes the state (or not, under ``dryRun``), and a later read sees it;
- a request the simulator cannot serve gets a 404 "not simulated" and is
  recorded in ``unserved``, so a fixture's coverage gap is visible, not silent.

Nothing here can reach a real cluster: the client is pointed at an ``.invalid``
host and the transport is replaced for the duration of :func:`sim_cluster`.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

SIM_HOST = "http://pulse-sim.invalid"

# kind -> (group, plural, namespaced). Version is ignored when matching, so a
# client asking autoscaling/v1 or v2 for HPAs gets the same objects.
KINDS: dict[str, tuple[str, str, bool]] = {
    "Pod": ("", "pods", True),
    "Node": ("", "nodes", False),
    "Namespace": ("", "namespaces", False),
    "Service": ("", "services", True),
    "Endpoints": ("", "endpoints", True),
    "ConfigMap": ("", "configmaps", True),
    "Secret": ("", "secrets", True),
    "Event": ("", "events", True),
    "PersistentVolumeClaim": ("", "persistentvolumeclaims", True),
    "PersistentVolume": ("", "persistentvolumes", False),
    "ResourceQuota": ("", "resourcequotas", True),
    "LimitRange": ("", "limitranges", True),
    "ServiceAccount": ("", "serviceaccounts", True),
    "Deployment": ("apps", "deployments", True),
    "ReplicaSet": ("apps", "replicasets", True),
    "StatefulSet": ("apps", "statefulsets", True),
    "DaemonSet": ("apps", "daemonsets", True),
    "ControllerRevision": ("apps", "controllerrevisions", True),
    "Job": ("batch", "jobs", True),
    "CronJob": ("batch", "cronjobs", True),
    "HorizontalPodAutoscaler": ("autoscaling", "horizontalpodautoscalers", True),
    "Ingress": ("networking.k8s.io", "ingresses", True),
    "NetworkPolicy": ("networking.k8s.io", "networkpolicies", True),
    "EndpointSlice": ("discovery.k8s.io", "endpointslices", True),
    "StorageClass": ("storage.k8s.io", "storageclasses", False),
    "Role": ("rbac.authorization.k8s.io", "roles", True),
    "RoleBinding": ("rbac.authorization.k8s.io", "rolebindings", True),
    "ClusterRole": ("rbac.authorization.k8s.io", "clusterroles", False),
    "ClusterRoleBinding": ("rbac.authorization.k8s.io", "clusterrolebindings", False),
    "Route": ("route.openshift.io", "routes", True),
    "ClusterOperator": ("config.openshift.io", "clusteroperators", False),
    "ClusterVersion": ("config.openshift.io", "clusterversions", False),
    # Listed so "is this namespace Argo-managed?" gets an empty answer, as on a
    # cluster without Argo CD, rather than counting as unserved.
    "Application": ("argoproj.io", "applications", True),
}
_BY_PLURAL = {(group, plural): kind for kind, (group, plural, _ns) in KINDS.items()}
_EVENTS_GROUP_ALIASES = {"events.k8s.io": ""}

_PATH = re.compile(
    r"^/(?:api/(?P<core>v1)|apis/(?P<group>[^/]+)/(?P<version>[^/]+))"
    r"(?:/namespaces/(?P<ns>[^/]+))?/(?P<plural>[^/]+)(?:/(?P<name>[^/]+))?(?:/(?P<sub>[^/]+))?$"
)


class SimError(Exception):
    """A request the simulator refuses (shown to the client as an API error)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class SimCluster:
    """The state behind the simulated API, and the record of what was asked of it."""

    objects: list[dict]
    logs: dict[str, str] = field(default_factory=dict)
    reactions: list[dict] = field(default_factory=list)
    prometheus: list[dict] = field(default_factory=list)
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    requests: list[dict] = field(default_factory=list)
    unserved: list[str] = field(default_factory=list)
    writes: list[dict] = field(default_factory=list)

    @classmethod
    def from_fixture(cls, spec: dict, now: datetime | None = None) -> SimCluster:
        """Build the cluster from a fixture's ``cluster`` section.

        Timestamps in the fixture are written against ``spec["now"]`` (the moment
        the scenario happens). They are moved so that moment is the real
        present, because the tools compute ages from the real clock: a pod
        created 15 minutes before the fixture's ``now`` reads as 15 minutes old.
        """
        now = now or datetime.now(UTC)
        shift = timedelta(0)
        if spec.get("now"):
            shift = now - _parse_time(spec["now"])
        objects = [_shift_times(copy.deepcopy(o), shift) for o in spec.get("objects", [])]
        for obj in objects:
            kind = obj.get("kind")
            if kind not in KINDS:
                raise ValueError(f"Simulated cluster does not model kind {kind!r}")
            obj.setdefault("metadata", {})
            if not obj["metadata"].get("name"):
                raise ValueError(f"A {kind} in the simulated cluster has no metadata.name")
        reactions = []
        for reaction in spec.get("reactions", []):
            reaction = copy.deepcopy(reaction)
            reaction["upsert"] = [_shift_times(o, shift) for o in reaction.get("upsert", [])]
            reactions.append(reaction)
        _fill_identity(objects)
        return cls(
            objects=objects,
            logs=dict(spec.get("logs", {})),
            reactions=reactions,
            prometheus=[copy.deepcopy(q) for q in spec.get("prometheus", [])],
            now=now,
        )

    def prometheus_query(self, endpoint: str, params: dict | None) -> dict:
        """Answer a Prometheus API call from the fixture's ``prometheus`` entries.

        Each entry has ``match`` (a regular expression tried against the query)
        and ``result`` (the ``data.result`` list); ``result_type`` defaults to
        ``vector``. A query no entry matches is recorded as unserved and gets an
        empty result, as Prometheus gives for a series that does not exist.
        """
        query = str((params or {}).get("query", ""))
        self.requests.append({"method": "PROMQL", "path": endpoint, "query": {"query": query}})
        for entry in self.prometheus:
            if re.search(entry["match"], query):
                return {
                    "status": "success",
                    "data": {
                        "resultType": entry.get("result_type", "vector"),
                        "result": copy.deepcopy(entry["result"]),
                    },
                }
        self.unserved.append(f"PROMQL {query}")
        return {"status": "success", "data": {"resultType": "vector", "result": []}}

    # ------------------------------------------------------------------ store

    def _matches_kind(self, obj: dict, group: str, plural: str) -> bool:
        info = KINDS.get(obj.get("kind", ""))
        return info is not None and info[0] == group and info[1] == plural

    def find(self, group: str, plural: str, namespace: str | None, name: str | None) -> list[dict]:
        found = []
        for obj in self.objects:
            if not self._matches_kind(obj, group, plural):
                continue
            meta = obj["metadata"]
            if namespace is not None and KINDS[obj["kind"]][2] and meta.get("namespace") != namespace:
                continue
            if name is not None and meta.get("name") != name:
                continue
            found.append(obj)
        return found

    # --------------------------------------------------------------- request

    def handle(self, method: str, url: str, headers: dict | None, body: Any) -> tuple[int, Any, str]:
        """Serve one request. Returns (status, payload, content_type)."""
        parts = urlsplit(url)
        path = unquote(parts.path)
        query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        accept = (headers or {}).get("Accept", "") or (headers or {}).get("accept", "")
        self.requests.append({"method": method, "path": path, "query": query})

        m = _PATH.match(path)
        if not m:
            return self._unserved(method, path)
        group = m.group("group") or ""
        group = _EVENTS_GROUP_ALIASES.get(group, group)
        plural, name, sub, ns = m.group("plural"), m.group("name"), m.group("sub"), m.group("ns")
        if (group, plural) not in _BY_PLURAL:
            return self._unserved(method, path)
        kind = _BY_PLURAL[(group, plural)]

        try:
            if method == "GET":
                if sub == "log":
                    return self._log(ns, name, query)
                if sub:
                    return self._unserved(method, path)
                if name is None:
                    return self._list(kind, group, plural, ns, query, accept)
                return 200, copy.deepcopy(self._get_one(kind, group, plural, ns, name)), "application/json"
            dry_run = "dryRun" in query
            if method == "PATCH" and name and sub in (None, "scale"):
                return self._patch(kind, group, plural, ns, name, sub, body, dry_run)
            if method == "DELETE" and name and not sub:
                return self._delete(kind, group, plural, ns, name, dry_run)
            if method == "POST" and name is None:
                return self._create(kind, ns, body, dry_run)
        except SimError as err:
            return err.status, _status(err.status, err.message), "application/json"
        return self._unserved(method, path)

    def _unserved(self, method: str, path: str) -> tuple[int, Any, str]:
        self.unserved.append(f"{method} {path}")
        return 404, _status(404, f"{method} {path} is not simulated in this fixture"), "application/json"

    def _get_one(self, kind: str, group: str, plural: str, ns: str | None, name: str) -> dict:
        found = self.find(group, plural, ns, name)
        if not found:
            raise SimError(404, f'{plural} "{name}" not found')
        return found[0]

    def _list(self, kind: str, group: str, plural: str, ns: str | None, query: dict, accept: str):
        items = [
            o
            for o in self.find(group, plural, ns, None)
            if _labels_match(o, query.get("labelSelector", "")) and _fields_match(o, query.get("fieldSelector", ""))
        ]
        if "as=Table" in accept:
            return 200, _table(kind, items, self.now), "application/json"
        api_version = f"{group}/v1" if group else "v1"
        return (
            200,
            {"apiVersion": api_version, "kind": f"{kind}List", "metadata": {}, "items": copy.deepcopy(items)},
            "application/json",
        )

    def _log(self, ns: str | None, name: str | None, query: dict):
        self._get_one("Pod", "", "pods", ns, name or "")
        container = query.get("container", "")
        previous = query.get("previous") in ("true", "True", "1")
        keys = [f"{ns}/{name}/{container}" if container else "", f"{ns}/{name}"]
        if previous:
            keys = [k + ":previous" for k in keys if k] + keys
        for key in keys:
            if key and key in self.logs:
                text = self.logs[key]
                tail = query.get("tailLines")
                if tail and tail.isdigit():
                    text = "\n".join(text.splitlines()[-int(tail) :])
                return 200, text, "text/plain"
        return 200, "", "text/plain"

    # ----------------------------------------------------------------- writes

    def _patch(self, kind, group, plural, ns, name, sub, body, dry_run):
        current = self._get_one(kind, group, plural, ns, name)
        patched = copy.deepcopy(current)
        if sub == "scale":
            replicas = (body or {}).get("spec", {}).get("replicas")
            if not isinstance(replicas, int):
                raise SimError(422, "scale patch needs spec.replicas")
            patched.setdefault("spec", {})["replicas"] = replicas
        elif isinstance(body, list):
            patched = _json_patch(patched, body)
        elif isinstance(body, dict):
            patched = _merge_patch(patched, body)
        else:
            raise SimError(415, "unsupported patch body")
        sent_rv = (body or {}).get("metadata", {}).get("resourceVersion") if isinstance(body, dict) else None
        if sent_rv and sent_rv != current["metadata"].get("resourceVersion"):
            raise SimError(409, f'Operation cannot be fulfilled on {plural} "{name}": the object has been modified')
        patched["metadata"]["resourceVersion"] = (
            current["metadata"].get("resourceVersion") if dry_run else _next_resource_version()
        )
        if not dry_run:
            current.clear()
            current.update(patched)
            self._after_write("patch", kind, ns, name, body)
        return 200, copy.deepcopy(patched), "application/json"

    def _delete(self, kind, group, plural, ns, name, dry_run):
        obj = self._get_one(kind, group, plural, ns, name)
        if not dry_run:
            self.objects.remove(obj)
            self._after_write("delete", kind, ns, name, None)
        return 200, _status(200, f"{kind} {name} deleted"), "application/json"

    def _create(self, kind, ns, body, dry_run):
        if not isinstance(body, dict) or not body.get("metadata", {}).get("name"):
            raise SimError(422, "create needs an object with metadata.name")
        obj = copy.deepcopy(body)
        obj.setdefault("kind", kind)
        if KINDS[kind][2]:
            obj["metadata"].setdefault("namespace", ns)
        group, plural, _ = KINDS[kind]
        if self.find(group, plural, obj["metadata"].get("namespace"), obj["metadata"]["name"]):
            raise SimError(409, f'{plural} "{obj["metadata"]["name"]}" already exists')
        obj["metadata"].setdefault("uid", _uid(obj))
        obj["metadata"]["resourceVersion"] = _next_resource_version()
        if not dry_run:
            self.objects.append(obj)
            self._after_write("create", kind, ns, obj["metadata"]["name"], body)
        return 201, copy.deepcopy(obj), "application/json"

    def _after_write(self, verb: str, kind: str, ns: str | None, name: str, body: Any) -> None:
        """Record the write and apply the fixture's reactions to it (a controller's effect)."""
        body_text = json.dumps(body, default=str) if body is not None else ""
        self.writes.append({"verb": verb, "kind": kind, "namespace": ns, "name": name})
        for reaction in self.reactions:
            when = reaction.get("when", {})
            if when.get("verb", verb) != verb or when.get("kind", kind) != kind or when.get("name", name) != name:
                continue
            if "namespace" in when and when["namespace"] != ns:
                continue
            if "body_contains" in when and when["body_contains"] not in body_text:
                continue
            for target in reaction.get("delete", []):
                self.objects = [o for o in self.objects if not _same(o, target)]
            upserts = [copy.deepcopy(new) for new in reaction.get("upsert", [])]
            for new in upserts:
                self.objects = [o for o in self.objects if not _same(o, new)]
                self.objects.append(new)
            _fill_identity(upserts)
            for new in upserts:
                new["metadata"]["resourceVersion"] = _next_resource_version()
            self.logs.update(reaction.get("logs", {}))


# ---------------------------------------------------------------------- helpers

_rv_lock = threading.Lock()
_rv_counter = [1000]


def _next_resource_version() -> str:
    with _rv_lock:
        _rv_counter[0] += 1
        return str(_rv_counter[0])


def _uid(obj: dict) -> str:
    meta = obj["metadata"]
    return f"sim-{obj['kind'].lower()}-{meta.get('namespace') or 'cluster'}-{meta['name']}"


def _fill_identity(objects: list[dict]) -> None:
    """Give every object a uid and resourceVersion, and owner references their owner's uid.

    Fixture authors write names; tools match owners by uid and guard writes
    with resourceVersion, as a real API server provides both.
    """
    for obj in objects:
        meta = obj["metadata"]
        meta.setdefault("uid", _uid(obj))
        meta.setdefault("resourceVersion", _next_resource_version())
    by_name = {(o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]): o for o in objects}
    for obj in objects:
        for ref in obj["metadata"].get("ownerReferences") or []:
            owner = by_name.get((ref.get("kind"), obj["metadata"].get("namespace"), ref.get("name"))) or by_name.get(
                (ref.get("kind"), None, ref.get("name"))
            )
            if owner is not None:
                ref["uid"] = owner["metadata"]["uid"]


def _same(obj: dict, ref: dict) -> bool:
    om, rm = obj.get("metadata", {}), ref.get("metadata", {})
    return (
        obj.get("kind") == ref.get("kind")
        and om.get("name") == rm.get("name")
        and om.get("namespace") == rm.get("namespace")
    )


def _status(code: int, message: str) -> dict:
    return {
        "kind": "Status",
        "apiVersion": "v1",
        "status": "Success" if code < 300 else "Failure",
        "code": code,
        "message": message,
    }


def _merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 merge patch; lists of named items (containers, env) merge by name like a strategic patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, list) and isinstance(out.get(key), list) and _named(value) and _named(out[key]):
            merged = {item["name"]: item for item in out[key]}
            for item in value:
                merged[item["name"]] = _merge_patch(merged.get(item["name"], {}), item)
            out[key] = list(merged.values())
        else:
            out[key] = _merge_patch(out.get(key), value)
    return out


def _named(items: list) -> bool:
    return bool(items) and all(isinstance(i, dict) and "name" in i for i in items)


def _json_patch(doc: Any, ops: list) -> Any:
    doc = copy.deepcopy(doc)
    for op in ops:
        path = [p.replace("~1", "/").replace("~0", "~") for p in op.get("path", "").split("/")[1:]]
        parent = doc
        for part in path[:-1]:
            parent = parent[int(part)] if isinstance(parent, list) else parent.setdefault(part, {})
        last = path[-1] if path else ""
        kind = op.get("op")
        if kind == "test":
            actual = parent[int(last)] if isinstance(parent, list) else parent.get(last)
            if actual != op.get("value"):
                raise SimError(422, f"test failed at {op.get('path')}")
        elif kind in ("add", "replace"):
            if isinstance(parent, list):
                index = len(parent) if last == "-" else int(last)
                if kind == "add":
                    parent.insert(index, op.get("value"))
                else:
                    parent[index] = op.get("value")
            else:
                parent[last] = op.get("value")
        elif kind == "remove":
            if isinstance(parent, list):
                parent.pop(int(last))
            else:
                parent.pop(last, None)
        else:
            raise SimError(422, f"unsupported JSON patch op {kind!r}")
    return doc


def _labels_match(obj: dict, selector: str) -> bool:
    labels = obj.get("metadata", {}).get("labels") or {}
    for term in [t.strip() for t in re.split(r",(?![^(]*\))", selector) if t.strip()]:
        if m := re.match(r"^([\w./-]+)\s+(in|notin)\s+\(([^)]*)\)$", term):
            key, op, values = m.group(1), m.group(2), {v.strip() for v in m.group(3).split(",")}
            if (labels.get(key) in values) != (op == "in"):
                return False
        elif "!=" in term:
            key, value = term.split("!=", 1)
            if labels.get(key.strip()) == value.strip():
                return False
        elif "=" in term:
            key, value = term.replace("==", "=").split("=", 1)
            if labels.get(key.strip()) != value.strip():
                return False
        elif term.startswith("!"):
            if term[1:] in labels:
                return False
        elif term not in labels:
            return False
    return True


def _field(obj: dict, path: str) -> Any:
    cur: Any = obj
    for part in path.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def _fields_match(obj: dict, selector: str) -> bool:
    for term in [t.strip() for t in selector.split(",") if t.strip()]:
        negate = "!=" in term
        key, value = term.replace("==", "=").split("!=" if negate else "=", 1)
        if (str(_field(obj, key.strip()) or "") == value.strip()) == negate:
            return False
    return True


_TIME_KEYS = frozenset(
    {
        "creationTimestamp",
        "deletionTimestamp",
        "lastTimestamp",
        "firstTimestamp",
        "eventTime",
        "lastTransitionTime",
        "lastProbeTime",
        "lastHeartbeatTime",
        "lastUpdateTime",
        "startTime",
        "startedAt",
        "finishedAt",
        "completionTime",
        "lastScheduleTime",
        "lastSuccessfulTime",
    }
)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _shift_times(obj: Any, shift: timedelta) -> Any:
    """Move every Kubernetes timestamp field in ``obj`` by ``shift`` (in place; returns obj)."""
    if not shift:
        return obj
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _TIME_KEYS and isinstance(value, str):
                try:
                    obj[key] = (_parse_time(value) + shift).strftime("%Y-%m-%dT%H:%M:%SZ")
                except ValueError:
                    pass
            else:
                _shift_times(value, shift)
    elif isinstance(obj, list):
        for item in obj:
            _shift_times(item, shift)
    return obj


def _age(meta: dict, now: datetime) -> str:
    stamp = meta.get("creationTimestamp")
    if not stamp:
        return "<unknown>"
    try:
        created = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return "<unknown>"
    secs = max(0, int((now - created).total_seconds()))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit}"
    return f"{secs}s"


def _pod_cells(pod: dict) -> list:
    statuses = pod.get("status", {}).get("containerStatuses") or []
    ready = sum(1 for s in statuses if s.get("ready"))
    total = len(pod.get("spec", {}).get("containers") or statuses)
    restarts = sum(int(s.get("restartCount", 0)) for s in statuses)
    reason = pod.get("status", {}).get("phase", "Unknown")
    for s in statuses:
        waiting = (s.get("state") or {}).get("waiting") or {}
        terminated = (s.get("state") or {}).get("terminated") or {}
        if waiting.get("reason"):
            reason = waiting["reason"]
        elif terminated.get("reason"):
            reason = terminated["reason"]
    return [f"{ready}/{total}", reason, restarts]


def _node_cells(node: dict) -> list:
    conditions = {c.get("type"): c.get("status") for c in node.get("status", {}).get("conditions") or []}
    status = "Ready" if conditions.get("Ready") == "True" else "NotReady"
    if node.get("spec", {}).get("unschedulable"):
        status += ",SchedulingDisabled"
    labels = node.get("metadata", {}).get("labels") or {}
    roles = ",".join(sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/"))) or "<none>"
    version = node.get("status", {}).get("nodeInfo", {}).get("kubeletVersion", "")
    return [status, roles, version]


def _deployment_cells(dep: dict) -> list:
    spec, status = dep.get("spec", {}), dep.get("status", {})
    return [
        f"{status.get('readyReplicas', 0)}/{spec.get('replicas', 0)}",
        status.get("updatedReplicas", 0),
        status.get("availableReplicas", 0),
    ]


_TABLES: dict[str, tuple[list[str], Any]] = {
    "Pod": (["Ready", "Status", "Restarts"], _pod_cells),
    "Node": (["Status", "Roles", "Version"], _node_cells),
    "Deployment": (["Ready", "Up-to-date", "Available"], _deployment_cells),
}


def _table(kind: str, items: list[dict], now: datetime) -> dict:
    """The server-side Table view ``kubectl get`` and ``list_resources`` read."""
    headers, cells = _TABLES.get(kind, ([], lambda _o: []))
    columns = [{"name": "Name", "type": "string", "priority": 0}]
    columns += [{"name": h, "type": "string", "priority": 0} for h in headers]
    columns.append({"name": "Age", "type": "string", "priority": 0})
    if kind == "Pod":
        columns += [{"name": "IP", "type": "string", "priority": 1}, {"name": "Node", "type": "string", "priority": 1}]
    rows = []
    for obj in items:
        meta = obj.get("metadata", {})
        row = [meta.get("name", ""), *cells(obj), _age(meta, now)]
        if kind == "Pod":
            row += [obj.get("status", {}).get("podIP", "<none>"), obj.get("spec", {}).get("nodeName", "<none>")]
        rows.append(
            {
                "cells": row,
                "object": {
                    "kind": "PartialObjectMetadata",
                    "metadata": {
                        k: v
                        for k, v in meta.items()
                        if k in ("name", "namespace", "labels", "annotations", "ownerReferences", "uid")
                    },
                },
            }
        )
    return {"kind": "Table", "apiVersion": "meta.k8s.io/v1", "columnDefinitions": columns, "rows": rows}


# ------------------------------------------------------------------ installing

# Kubernetes tools that do not go through the REST client: exec and port tests
# open a websocket stream, which the simulator does not answer.
SIM_TOOL_EXCLUDE = frozenset({"exec_command", "test_connectivity"})


def is_sim_tool(name: str, tool: Any) -> bool:
    """A real tool the simulated cluster can answer: one of Pulse's Kubernetes tools."""
    func = getattr(tool, "func", None)
    module = getattr(func, "__module__", "") or ""
    return name not in SIM_TOOL_EXCLUDE and module.startswith("sre_agent.k8s_tools.")


_install_lock = threading.Lock()
_install_depth = 0
_saved: dict[str, Any] = {}
# The cluster the current task's requests go to. Tool calls run in a thread
# pool with the caller's context copied (agent._in_caller_context), so the
# value set by sim_cluster() follows each fixture's own calls even when
# several fixtures run at once.
_current: contextvars.ContextVar[SimCluster | None] = contextvars.ContextVar("pulse_sim_cluster", default=None)


class _FakeHTTPResponse:
    def __init__(self, status: int, data: bytes, content_type: str):
        self.status = status
        self.reason = "OK" if status < 300 else "Error"
        self.data = data
        self.headers = {"content-type": content_type}

    def getheaders(self):
        return self.headers

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)


def _install() -> None:
    """Point the Kubernetes and Prometheus clients at the simulator (once, refcounted)."""
    global _install_depth
    from kubernetes import client
    from kubernetes.client import rest

    from sre_agent import bearer_http
    from sre_agent import k8s_client as kc
    from sre_agent import prometheus as prom

    with _install_lock:
        _install_depth += 1
        if _install_depth > 1:
            return
        _saved.update(
            default=client.Configuration.get_default_copy(),
            initialized=kc._initialized,
            clients=dict(kc._clients),
            request=rest.RESTClientObject.request,
            prom_request=prom.PrometheusClient.request,
            open_with_token=bearer_http.open_with_token,
        )
        cfg = client.Configuration()
        cfg.host = SIM_HOST
        cfg.api_key = {"authorization": "Bearer sim-token"}
        client.Configuration.set_default(cfg)
        kc._clients.clear()
        kc._initialized = True

        def request(self, method, url, query_params=None, headers=None, body=None, post_params=None, **kw):
            cluster = _current.get()
            if cluster is None:
                raise RuntimeError("Kubernetes request outside a simulated cluster while the simulator is installed")
            if query_params:
                sep = "&" if "?" in url else "?"
                url = url + sep + "&".join(f"{k}={v}" for k, v in query_params)
            status, payload, content_type = cluster.handle(method, url, headers, body)
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            raw = _FakeHTTPResponse(status, data, content_type)
            response = rest.RESTResponse(raw) if kw.get("_preload_content", True) else raw
            if not 200 <= status <= 299:
                raise rest.ApiException(http_resp=response)
            return response

        def prom_request(self, endpoint, params, timeout, backend):
            cluster = _current.get()
            if cluster is None:
                raise RuntimeError("Prometheus request outside a simulated cluster while the simulator is installed")
            return cluster.prometheus_query(endpoint, params)

        def no_http(*_a, **_kw):
            raise RuntimeError("Outbound HTTP is disabled while a simulated cluster is installed")

        rest.RESTClientObject.request = request  # type: ignore[method-assign]
        prom.PrometheusClient.request = prom_request  # type: ignore[method-assign]
        bearer_http.open_with_token = no_http  # type: ignore[assignment]


def _uninstall() -> None:
    global _install_depth
    from kubernetes import client
    from kubernetes.client import rest

    from sre_agent import bearer_http
    from sre_agent import k8s_client as kc
    from sre_agent import prometheus as prom

    with _install_lock:
        _install_depth -= 1
        if _install_depth > 0:
            return
        rest.RESTClientObject.request = _saved["request"]  # type: ignore[method-assign]
        prom.PrometheusClient.request = _saved["prom_request"]  # type: ignore[method-assign]
        bearer_http.open_with_token = _saved["open_with_token"]  # type: ignore[assignment]
        client.Configuration.set_default(_saved["default"])
        kc._clients.clear()
        kc._clients.update(_saved["clients"])
        kc._initialized = _saved["initialized"]
        _saved.clear()


@contextlib.contextmanager
def sim_cluster(cluster: SimCluster) -> Iterator[SimCluster]:
    """Send this task's Kubernetes and Prometheus requests to ``cluster``.

    While any simulated cluster is active, the shared Kubernetes client points
    at an ``.invalid`` host, its transport is replaced, Prometheus answers from
    the fixture and every other outbound HTTP call raises. Several fixtures may
    run at once; each one's requests reach its own cluster.
    """
    _install()
    token = _current.set(cluster)
    try:
        yield cluster
    finally:
        _current.reset(token)
        _uninstall()
