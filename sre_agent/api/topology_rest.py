"""Topology and blast-radius analysis REST endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel as _BaseModel
from pydantic import Field

from ..k8s_client import user_token_context
from .auth import get_user_token, require_user_token, verify_token

logger = logging.getLogger("pulse_agent.api")

router = APIRouter(tags=["topology"])


# ── Topology / Dependency Graph ────────────────────────────────────────────


# A node's colour follows its worst open finding. Warning used to map to
# "error", so a warning painted the node the same red as a critical and the
# map could not tell the two apart.
_STATUS_RANK = {"warning": 1, "error": 2}


def finding_node_status(severity: str) -> str:
    """Topology node status for a finding of ``severity``: critical is an error, anything else a warning."""
    return "error" if (severity or "").lower() == "critical" else "warning"


_CLUSTER_SCOPED = {"Node", "HPA"}
_MAX_GROUP_SIZE = 20


def _csv_filter(raw: str, allowed: set[str] | frozenset[str]) -> tuple[set[str] | None, str]:
    """A comma-separated filter as a set (None when empty), and any values not allowed."""
    values = {v.strip() for v in raw.split(",") if v.strip()}
    return values or None, ", ".join(sorted(values - allowed))


def _finding_resources(finding: dict) -> list[str]:
    return [r.strip() for r in (finding.get("resources") or "").split(",") if r.strip()]


async def _finding_statuses() -> dict[str, str]:
    """Worst open-finding status per resource."""
    statuses: dict[str, str] = {}
    try:
        from ..repositories import get_monitor_repo

        for f in await get_monitor_repo().async_fetch_active_findings() or []:
            status = finding_node_status(f.get("severity", ""))
            for res in _finding_resources(f):
                if _STATUS_RANK[status] > _STATUS_RANK.get(statuses.get(res, ""), -1):
                    statuses[res] = status
    except Exception:
        logger.debug("Failed to fetch finding status for topology", exc_info=True)
    return statuses


def _change_marks() -> tuple[dict[str, int], set[str]]:
    """Deploy risk score per Deployment, and the resources changed in the last 15 minutes. Blocking."""
    from ..repositories import get_monitor_repo

    risks: dict[str, int] = {}
    try:
        from ..change_risk import score_deployment_change

        for f in get_monitor_repo().fetch_deployment_risk_findings() or []:
            for res in _finding_resources(f):
                kind, ns, name = res.split(":", 2)
                if kind == "Deployment":
                    risks[res] = score_deployment_change(deployment_name=name, namespace=ns).score
    except Exception:
        logger.debug("Failed to compute risk scores for topology", exc_info=True)

    changed: set[str] = set()
    try:
        for f in get_monitor_repo().fetch_recent_deployments(15) or []:
            changed.update(_finding_resources(f))
    except Exception:
        logger.debug("Failed to fetch recent changes for topology", exc_info=True)
    return risks, changed


def _risk_level(risk: int) -> str:
    return "critical" if risk >= 70 else "high" if risk >= 50 else "medium" if risk >= 25 else "low"


def _node_group(key: str, node, group_by: str, scheduled_on: dict[str, str]) -> str:
    if group_by == "namespace":
        return node.namespace or "cluster-scoped"
    if group_by == "node":
        return node.name if node.kind == "Node" else scheduled_on.get(key, "unscheduled")
    return node.labels.get(group_by, "unlabeled")


def _topology_nodes(
    graph,
    kind_set: set[str] | None,
    group_by: str,
    statuses: dict[str, str],
    risks: dict[str, int],
    changed: set[str],
) -> list[dict[str, Any]]:
    scheduled_on: dict[str, str] = {}
    if group_by == "node":
        for edge in graph.get_edges():
            src = graph.get_node(edge.source) if edge.relationship == "schedules" else None
            if src and src.kind == "Node":
                scheduled_on.setdefault(edge.target, src.name)

    nodes: list[dict[str, Any]] = []
    for key, node in graph.get_nodes().items():
        if kind_set and node.kind not in kind_set:
            continue
        resource = f"{node.kind}:{node.namespace}:{node.name}"
        data: dict[str, Any] = {
            "id": key,
            "kind": node.kind,
            "name": node.name,
            "namespace": node.namespace,
            "status": statuses.get(resource, "healthy"),
        }
        risk = risks.get(resource, 0)
        if risk > 0:
            data["risk"] = risk
            data["riskLevel"] = _risk_level(risk)
        if resource in changed:
            data["recentlyChanged"] = True
        if group_by:
            data["group"] = _node_group(key, node, group_by, scheduled_on)
        nodes.append(data)
    return nodes


async def _add_metrics(nodes: list[dict], namespace: str, user_token: str | None) -> None:
    """Add CPU and memory use to Node and Pod entries, read as the caller."""
    from ..dependency_graph import _fetch_metrics

    def _fetch_with_token():
        with user_token_context(user_token):
            return _fetch_metrics(namespace)

    def _pct(used: float, capacity: float) -> int:
        return round(used * 100 / capacity) if capacity else 0

    node_met, pod_met = await asyncio.to_thread(_fetch_with_token)
    for n in nodes:
        if n["kind"] == "Node" and (m := node_met.get(n["name"])):
            n["metrics"] = {
                "cpu_usage": m["cpu_usage"],
                "cpu_capacity": m["cpu_capacity"],
                "cpu_percent": _pct(m["cpu_usage_m"], m["cpu_capacity_m"]),
                "memory_usage": m["memory_usage"],
                "memory_capacity": m["memory_capacity"],
                "memory_percent": _pct(m["memory_usage_b"], m["memory_capacity_b"]),
            }
        elif n["kind"] == "Pod" and (m := pod_met.get(f"{n['namespace']}/{n['name']}")):
            n["metrics"] = {
                "cpu_usage": m["cpu_usage"],
                "memory_usage": m["memory_usage"],
                "cpu_percent": 0,
                "memory_percent": 0,
            }


def _cap_groups(nodes: list[dict]) -> list[dict]:
    """At most ``_MAX_GROUP_SIZE`` nodes per group, with a "+ N more" entry for the rest."""
    groups: dict[str, list[dict]] = {}
    for n in nodes:
        groups.setdefault(n.get("group", ""), []).append(n)
    capped: list[dict] = []
    for group, members in groups.items():
        capped.extend(members[:_MAX_GROUP_SIZE])
        overflow = len(members) - _MAX_GROUP_SIZE
        if overflow > 0:
            capped.append(
                {
                    "id": f"_summary/{group}",
                    "kind": "Summary",
                    "name": f"+ {overflow} more",
                    "namespace": members[0]["namespace"],
                    "status": "healthy",
                    "group": group,
                }
            )
    return capped


def _topology_edges(graph, nodes: list[dict], rel_set: set[str] | None) -> list[dict]:
    """Edges between the nodes shown."""
    shown = {n["id"] for n in nodes}
    return [
        {"source": e.source, "target": e.target, "relationship": e.relationship}
        for e in graph.get_edges()
        if e.source in shown and e.target in shown and (not rel_set or e.relationship in rel_set)
    ]


@router.get("/topology")
async def get_topology(
    namespace: str | None = Query(None),
    kinds: str = Query(""),
    relationships: str = Query(""),
    layout_hint: str = Query(""),
    include_metrics: bool = Query(False),
    group_by: str = Query(""),
    user_token: str | None = Depends(get_user_token),
    _auth=Depends(verify_token),
):
    """Return the dependency graph as nodes + edges for visualization.

    Supports perspective filtering via kinds/relationships/layout_hint params.
    Used by the perspective quick-launch pills for instant view switching.
    """
    # The graph and the metrics below are cluster reads made for the caller;
    # without their token they would be the service account's view.
    require_user_token(user_token)
    from ..view_tools import VALID_LAYOUT_HINTS, VALID_TOPOLOGY_KINDS, VALID_TOPOLOGY_RELATIONSHIPS

    kind_set, invalid = _csv_filter(kinds, VALID_TOPOLOGY_KINDS)
    if invalid:
        return {"error": f"Invalid kinds: {invalid}"}
    rel_set, invalid = _csv_filter(relationships, VALID_TOPOLOGY_RELATIONSHIPS)
    if invalid:
        return {"error": f"Invalid relationships: {invalid}"}
    if layout_hint and layout_hint not in VALID_LAYOUT_HINTS:
        return {"error": f"Invalid layout_hint: {layout_hint}"}

    from ..dependency_graph import get_dependency_graph

    graph = get_dependency_graph()
    nodes = _topology_nodes(
        graph, kind_set, group_by, await _finding_statuses(), *await asyncio.to_thread(_change_marks)
    )
    if namespace:
        # The requested namespace, plus cluster-scoped kinds if explicitly requested
        nodes = [
            n
            for n in nodes
            if n["namespace"] == namespace or (not n["namespace"] and kind_set and n["kind"] in _CLUSTER_SCOPED)
        ]
    if include_metrics:
        await _add_metrics(nodes, namespace or "", user_token)
    if group_by:
        nodes = _cap_groups(nodes)
    edges = _topology_edges(graph, nodes, rel_set)

    kind_counts: dict[str, int] = {}
    for n in nodes:
        kind_counts[n["kind"]] = kind_counts.get(n["kind"], 0) + 1

    return {
        "kind": "topology",
        "title": f"Topology — {namespace}" if namespace else "Topology",
        "description": f"{len(nodes)} resources, {len(edges)} relationships",
        "layout_hint": layout_hint or "top-down",
        "include_metrics": include_metrics,
        "group_by": group_by,
        "nodes": nodes,
        "edges": edges,
        "summary": {
            "nodes": len(nodes),
            "edges": len(edges),
            "kinds": kind_counts,
            "last_refresh": graph._last_refresh,
        },
    }


@router.get("/topology/blast-radius")
async def get_blast_radius(
    node_id: str = Query(..., description="Node ID from topology graph"),
    namespace: str = Query("", description="Filter results to namespace (optional)"),
    user_token: str | None = Depends(get_user_token),
    _auth=Depends(verify_token),
):
    """Compute blast radius tree for a selected node — 'What if this goes down?'"""
    require_user_token(user_token)
    from ..dependency_graph import get_dependency_graph

    graph = get_dependency_graph()
    node = graph.get_node(node_id)
    downstream = graph.downstream_blast_radius(node.kind, node.namespace, node.name) if node else []

    # Build tree structure grouped by impact type
    tree: list[dict] = []
    for dep_id in downstream:
        dep_node = graph.get_node(dep_id)
        if not dep_node:
            continue
        # Namespace filtering
        if namespace and dep_node.namespace != namespace and dep_node.namespace != "":
            continue
        # Find the edge connecting to this node
        edge_label = ""
        for e in graph.get_edges():
            if e.source == node_id and e.target == dep_id:
                edge_label = e.relationship
                break
            if e.target == node_id and e.source == dep_id:
                edge_label = e.relationship
                break
        tree.append(
            {
                "id": dep_id,
                "kind": dep_node.kind,
                "name": dep_node.name,
                "namespace": dep_node.namespace,
                "relationship": edge_label,
            }
        )

    return {
        "source": node_id,
        "affected": len(tree),
        "resources": tree,
    }


# ── Incident Center ──────────────────────────────────────────────────────


def _parse_dep_id(graph, dep_id: str) -> dict:
    """Parse a dependency graph key into a structured resource dict.

    Tries ``graph.get_node()`` first; falls back to splitting the ID string
    (format ``Kind/namespace/name``).
    """
    node = graph.get_node(dep_id)
    if node:
        return {"id": dep_id, "kind": node.kind, "name": node.name, "namespace": node.namespace}
    parts = dep_id.split("/", 2)
    if len(parts) == 3:
        return {"id": dep_id, "kind": parts[0], "name": parts[2], "namespace": parts[1]}
    return {"id": dep_id, "kind": dep_id, "name": "", "namespace": ""}


def _get_finding_from_db(finding_id: str) -> dict | None:
    """Look up a finding by ID from the database.  Returns ``None`` if missing."""
    try:
        from ..repositories import get_monitor_repo

        return get_monitor_repo().fetch_finding_by_id(finding_id)
    except Exception:
        logger.debug("Failed to fetch finding %s", finding_id)
        return None


@router.get("/incidents/{finding_id}/impact")
async def get_finding_impact(
    finding_id: str,
    kind: str = Query("", description="Resource kind (fallback if finding not in DB)"),
    name: str = Query("", description="Resource name"),
    namespace: str = Query("", description="Resource namespace"),
    user_token: str | None = Depends(get_user_token),
    _auth=Depends(verify_token),
):
    """Blast radius and dependency analysis for a single finding."""
    require_user_token(user_token)
    from fastapi.responses import JSONResponse

    from ..dependency_graph import get_dependency_graph

    res_kind, res_ns, res_name = kind, namespace, name

    if not res_kind:
        finding = _get_finding_from_db(finding_id)
        if finding:
            resources_raw = finding.get("resources") or finding.get("resource") or ""
            if isinstance(resources_raw, str):
                try:
                    import json as _json

                    parsed = _json.loads(resources_raw)
                    if isinstance(parsed, list) and parsed:
                        first = parsed[0]
                        res_kind = first.get("kind", "")
                        res_ns = first.get("namespace", "")
                        res_name = first.get("name", "")
                except (ValueError, TypeError):
                    first_str = resources_raw.split(",")[0].strip()
                    if first_str:
                        sep = ":" if ":" in first_str else "/"
                        parts = first_str.split(sep, 2)
                        if len(parts) == 3:
                            res_kind, res_ns, res_name = parts

    if not res_kind:
        return JSONResponse(
            status_code=404,
            content={"error": "Finding has no parseable resource for impact analysis"},
        )

    affected_resource = {"kind": res_kind, "name": res_name, "namespace": res_ns}

    try:
        graph = get_dependency_graph()
        downstream_ids = graph.downstream_blast_radius(res_kind, res_ns, res_name)
        upstream_ids = graph.upstream_dependencies(res_kind, res_ns, res_name)
    except Exception as e:
        # "low risk, 0 pods" from a graph nobody could read is a false all-clear.
        logger.warning("Impact of %s could not be computed: %s", finding_id, e)
        return {
            "finding_id": finding_id,
            "affected_resource": affected_resource,
            "blast_radius": [],
            "upstream_dependencies": [],
            "affected_pods": None,
            "scope": "unknown",
            "risk_level": "unknown",
            "error": "The dependency graph could not be read, so the impact is unknown.",
        }

    blast_radius = [_parse_dep_id(graph, d) for d in downstream_ids]
    upstream_deps = [_parse_dep_id(graph, u) for u in upstream_ids]

    affected_pods = sum(1 for r in blast_radius if r.get("kind") == "Pod")
    namespaces = {r.get("namespace", "") for r in blast_radius if r.get("namespace")}
    scope = "cross-namespace" if len(namespaces) > 1 else "namespace-scoped"
    risk_level = "high" if len(downstream_ids) > 10 else "medium" if len(downstream_ids) > 3 else "low"

    return {
        "finding_id": finding_id,
        "affected_resource": affected_resource,
        "blast_radius": blast_radius,
        "upstream_dependencies": upstream_deps,
        "affected_pods": affected_pods,
        "scope": scope,
        "risk_level": risk_level,
    }


@router.get("/incidents/{finding_id}/learning")
async def get_finding_learning(
    finding_id: str,
    category: str = Query("", description="Finding category (fallback if finding not in DB)"),
    _auth=Depends(verify_token),
):
    """Aggregate all learning artifacts linked to a finding."""
    cat = category
    if not cat:
        finding = _get_finding_from_db(finding_id)
        cat = (finding.get("category") or "") if finding else ""

    from pathlib import Path

    result: dict[str, Any] = {"finding_id": finding_id}
    base_dir = Path(__file__).parent.parent

    # (a) Scaffolded skill
    result["scaffolded_skill"] = None
    if cat:
        try:
            skill_path = base_dir / "skills" / cat / "skill.md"
            if skill_path.exists():
                content = skill_path.read_text(encoding="utf-8")
                if "generated_by:" in content and "auto" in content:
                    result["scaffolded_skill"] = {
                        "name": cat,
                        "path": f"sre_agent/skills/{cat}/skill.md",
                    }
        except OSError:
            logger.debug("Failed to read scaffolded skill at %s", skill_path, exc_info=True)

    # (b) Scaffolded plan template
    result["scaffolded_plan"] = None
    if cat:
        try:
            import yaml

            from ..plan_store import plans_dir

            # Scaffolded plans land in the writable runtime dir now; fall
            # back to the bundled dir for anything written before that.
            plan_path = plans_dir() / f"{cat}.yaml"
            if not plan_path.exists():
                plan_path = base_dir / "plan_templates" / f"{cat}.yaml"
            if plan_path.exists():
                data = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
                if data:
                    result["scaffolded_plan"] = {
                        "name": data.get("name", cat),
                        "incident_type": data.get("incident_type", cat),
                        "phases": len(data.get("phases", [])),
                    }
        except (OSError, ValueError):
            logger.debug("Failed to read scaffolded plan template for %s", cat, exc_info=True)

    # (c) Scaffolded eval
    result["scaffolded_eval"] = None
    if cat:
        try:
            scaffolded_path = base_dir / "evals" / "scenarios_data" / "scaffolded.json"
            if scaffolded_path.exists():
                scenarios = json.loads(scaffolded_path.read_text(encoding="utf-8"))
                for sc in scenarios:
                    if cat in sc.get("scenario_id", ""):
                        result["scaffolded_eval"] = {
                            "scenario_id": sc["scenario_id"],
                            "tool_calls": len(sc.get("tool_calls", sc.get("expected_tools", []))),
                        }
                        break
        except (OSError, ValueError):
            logger.debug("Failed to read scaffolded eval for %s", cat, exc_info=True)

    # (d) Learned runbook + (e) Detected patterns — single store instance
    result["learned_runbook"] = None
    result["detected_patterns"] = None
    if cat:
        try:
            from ..memory.store import IncidentStore

            store = IncidentStore()
            runbooks = store.find_runbooks(cat, limit=1)
            if runbooks:
                rb = runbooks[0]
                tool_seq = rb.get("tool_sequence", "[]")
                if isinstance(tool_seq, str):
                    tool_seq = json.loads(tool_seq)
                result["learned_runbook"] = {
                    "name": rb.get("name", ""),
                    "success_count": rb.get("success_count", 0),
                    "tool_sequence": [t.get("tool", t) if isinstance(t, dict) else t for t in tool_seq][:10],
                }
            patterns = store.search_patterns(cat, limit=5)
            if patterns:
                result["detected_patterns"] = [
                    {
                        "type": p.get("pattern_type", ""),
                        "description": p.get("description", ""),
                        "frequency": p.get("frequency", 0),
                    }
                    for p in patterns
                ]
        except Exception:
            logger.debug("Failed to query memory store for category %s", cat)

    # (f) Confidence delta + (g) Weight impact — batched DB access
    result["confidence_delta"] = None
    result["weight_impact"] = None
    try:
        from ..repositories import get_monitor_repo as _get_learning_repo

        _learning_repo = _get_learning_repo()

        inv_row = _learning_repo.fetch_investigation_confidence(finding_id)
        if inv_row and inv_row.get("confidence") is not None:
            before_conf = float(inv_row["confidence"])
            ver_row = _learning_repo.fetch_verification_status(finding_id)
            if ver_row:
                after_conf = (
                    min(1.0, before_conf + 0.05) if ver_row["verification_status"] == "verified" else before_conf
                )
                result["confidence_delta"] = {
                    "before": round(before_conf, 2),
                    "after": round(after_conf, 2),
                    "delta": round(after_conf - before_conf, 2),
                }

        if cat:
            weight_row = _learning_repo.fetch_latest_weight_snapshot()
            if weight_row and weight_row.get("channel_weights"):
                weights = weight_row["channel_weights"]
                if isinstance(weights, str):
                    weights = json.loads(weights)
                from ..skill_selector import DEFAULT_WEIGHTS

                best_ch = None
                best_delta = 0.0
                for ch, w in weights.items():
                    default = DEFAULT_WEIGHTS.get(ch, 0.0)
                    delta = abs(w - default)
                    if delta > best_delta:
                        best_delta = delta
                        best_ch = ch
                if best_ch and best_delta > 0.001:
                    result["weight_impact"] = {
                        "channel": best_ch,
                        "old_weight": round(DEFAULT_WEIGHTS.get(best_ch, 0.0), 4),
                        "new_weight": round(weights.get(best_ch, 0.0), 4),
                    }
    except Exception:
        logger.debug("Failed to compute confidence/weight data for %s", finding_id)

    return result


class _SimulateRequest(_BaseModel):
    model_config = {"populate_by_name": True}
    tool: str
    tool_input: dict = Field(default={}, alias="input")
    target_resource: dict | None = None


@router.post("/monitor/simulate")
async def simulate_with_blast_radius(
    body: _SimulateRequest, user_token: str | None = Depends(get_user_token), _auth=Depends(verify_token)
):
    """Simulate a tool action and enrich with fix blast radius analysis."""
    require_user_token(user_token)
    from ..monitor.investigations import simulate_action

    sim = simulate_action(body.tool, body.tool_input)

    fix_blast_radius: list[dict] = []
    fix_upstream_deps: list[dict] = []

    if body.target_resource:
        kind = body.target_resource.get("kind", "")
        ns = body.target_resource.get("namespace", "")
        name = body.target_resource.get("name", "")
        if kind and name:
            try:
                from ..dependency_graph import get_dependency_graph

                graph = get_dependency_graph()
                downstream_ids = graph.downstream_blast_radius(kind, ns, name)
                upstream_ids = graph.upstream_dependencies(kind, ns, name)
                fix_blast_radius = [_parse_dep_id(graph, d) for d in downstream_ids]
                fix_upstream_deps = [_parse_dep_id(graph, u) for u in upstream_ids]
            except Exception:
                logger.debug("Failed to compute fix blast radius", exc_info=True)

    sim["fixBlastRadius"] = fix_blast_radius
    sim["fixUpstreamDeps"] = fix_upstream_deps
    return sim
