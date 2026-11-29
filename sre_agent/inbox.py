"""Ops Inbox — unified SRE worklist with CRUD, lifecycle, priority, and dedup."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from .monitor.layers import L_INFRA, L_PLATFORM, L_SIGNAL, L_WORKLOAD, LAYER_NAMES, layer_of
from .repositories.inbox_repo import NEEDS_ATTENTION_CLAUSE, get_inbox_repo

logger = logging.getLogger("pulse_agent.inbox")
_inbox_logger = logger


def _resource_exists(resource: dict[str, str]) -> bool:
    """Quick K8s API check — returns False if the resource is gone (404)."""
    kind = resource.get("kind", "").lower()
    name = resource.get("name", "")
    ns = resource.get("namespace", "default")
    if not kind or not name:
        return True

    from kubernetes.client.rest import ApiException

    from .k8s_client import get_apps_client, get_core_client

    try:
        if kind == "pod":
            get_core_client().read_namespaced_pod(name, ns)
        elif kind == "deployment":
            get_apps_client().read_namespaced_deployment(name, ns)
        elif kind == "statefulset":
            get_apps_client().read_namespaced_stateful_set(name, ns)
        elif kind == "daemonset":
            get_apps_client().read_namespaced_daemon_set(name, ns)
        elif kind == "service":
            get_core_client().read_namespaced_service(name, ns)
        elif kind == "node":
            get_core_client().read_node(name)
        else:
            return True
        return True
    except ApiException as e:
        return e.status != 404
    except Exception:
        return True


def _publish_event(event_type: str, item_id: str, data: dict[str, Any] | None = None) -> None:
    from .api.view_events import publish_view_event

    publish_view_event(event_type, item_id, "system", data)
    _relay_to_monitor_clients(event_type, item_id, data)


def _relay_to_monitor_clients(event_type: str, item_id: str, data: dict[str, Any] | None) -> None:
    """Send an inbox event to the UI over the monitor WebSocket.

    The UI listens for ``inbox_item_*`` on /ws/monitor, but these events only
    went to the view event bus, which nothing subscribes to — so the inbox
    loaded once and never updated live. Called from worker threads as well as
    the event loop, hence run_coroutine_threadsafe onto the monitor's loop.
    """
    try:
        from .monitor.cluster_monitor import broadcast_threadsafe

        broadcast_threadsafe({"type": event_type, "id": item_id, **(data or {}), "timestamp": int(time.time() * 1000)})
    except Exception:
        logger.debug("Could not relay %s for %s to monitor clients", event_type, item_id, exc_info=True)


def record_interaction(
    *,
    actor: str,
    interaction_type: str,
    item_id: str | None = None,
    action_id: str | None = None,
    decision: str = "",
    metadata: dict | None = None,
) -> None:
    """Fire-and-forget audit record for human-in-the-loop decisions."""
    try:
        repo = get_inbox_repo()
        repo.record_interaction(actor, interaction_type, item_id, action_id, decision, json.dumps(metadata or {}))
    except Exception:
        logger.debug("Failed to record interaction", exc_info=True)


# -- Simplified lifecycle: New → Triaged → Claimed → In Progress → Resolved --
# All item types share the same transition map.

_TRANSITIONS: dict[str, list[str]] = {
    "new": ["agent_reviewing", "triaged", "claimed", "agent_cleared", "agent_review_failed"],
    "agent_reviewing": ["triaged", "agent_cleared", "agent_review_failed"],
    "agent_review_failed": ["new", "triaged", "claimed", "archived"],
    "triaged": ["claimed", "in_progress", "new"],
    "claimed": ["in_progress", "resolved", "archived", "new"],
    "in_progress": ["resolved", "archived", "new"],
    "resolved": ["archived", "new"],
    "agent_cleared": ["new", "triaged", "claimed", "archived"],
}

VALID_TRANSITIONS: dict[str, dict[str, list[str]]] = {
    "task": dict(_TRANSITIONS),
}


def _get_transitions(item_type: str) -> dict[str, list[str]]:
    return VALID_TRANSITIONS.get(item_type, VALID_TRANSITIONS["task"])


_CLAIMABLE_STATES = frozenset(s for s, targets in _TRANSITIONS.items() if "claimed" in targets)

SYSTEM_CREATORS = frozenset(("system:monitor", "system:agent"))

SEVERITY_WEIGHTS = {"critical": 4, "warning": 2, "info": 1}

# How causal a finding is, by the layer its category sits in.
#
# Pulse has had a causal layer model since episodes were built —
# infrastructure explains platform explains workload explains signal — and the
# inbox ranking never used it. Measured on the reference cluster: four
# workload-layer pod crashloops outranked an infrastructure-layer node that had
# gone NotReady, and seven derived `audit_events` rows outranked both. The
# product knew which of those was the cause and sorted it fourth.
#
# A signal is the weakest claim on an operator's attention, not the strongest:
# it is an observation *about* something else. Weighting it below a workload is
# the same judgement episodes already make when they rank a symptom underneath
# its cause.
#
# An unrecognised category lands on `layer_of`'s DEFAULT_LAYER, which is
# workload — weight 1.0, neutral. A category nobody has classified yet is not
# evidence that the finding is unimportant, and silently demoting it is how a
# new scanner's output disappears.
LAYER_WEIGHTS = {L_INFRA: 2.0, L_PLATFORM: 1.4, L_WORKLOAD: 1.0, L_SIGNAL: 0.7}
AGE_BONUS_CAP = 2.0
AGE_BONUS_PER_HOUR = 0.1

# Something that just started matters more than something that has been true for
# a month. Without this, age_bonus alone means a week-old warning (3.12) outranks
# a warning raised ten minutes ago (1.92), so permanent conditions — "1
# cluster-admin binding to review", true on every cluster ever built — drift to
# the top and stay there while fresh problems appear underneath them.
#
# Added rather than replacing age_bonus: the aging escalation exists so nothing
# rots unnoticed, which is a real concern. Novelty decays to zero over the
# window, at which point ranking behaves exactly as it does today.
NOVELTY_BONUS = 1.5
NOVELTY_WINDOW_HOURS = 24.0


def _gen_id() -> str:
    return f"inb-{uuid.uuid4().hex[:12]}"


def _get_cluster_id() -> str | None:
    try:
        from .config import get_settings

        return getattr(get_settings(), "cluster_id", None)
    except Exception:
        return None


def _item_category(source: dict[str, Any]) -> str:
    """The finding category an inbox item came from.

    Items carry it in metadata; findings carry it directly. Both paths reach
    the same ranking, so both have to answer the same question.
    """
    direct = source.get("category")
    if isinstance(direct, str) and direct:
        return direct
    metadata = source.get("metadata") or {}
    value = metadata.get("category") if isinstance(metadata, dict) else None
    return value if isinstance(value, str) else ""


def compute_priority_score(
    severity: str | None,
    confidence: float,
    noise_score: float,
    created_at: int,
    due_date: int | None,
    category: str | None = None,
) -> float:
    """How far up the queue this belongs.

    ``category`` is optional so existing callers keep working, but omitting it
    ranks the item as though every finding were equally causal — which is the
    behaviour this parameter exists to correct.
    """
    return explain_priority(severity, confidence, noise_score, created_at, due_date, category)[0]


def explain_priority(
    severity: str | None,
    confidence: float,
    noise_score: float,
    created_at: int,
    due_date: int | None,
    category: str | None = None,
) -> tuple[float, dict[str, Any]]:
    """The priority score together with the factors that produced it.

    The score alone put items in an order the operator could not interrogate —
    a ranked queue whose line one cannot explain itself does not get trusted.
    The factors are stamped into item metadata so the UI can show the math.
    """
    weight = SEVERITY_WEIGHTS.get(severity or "info", 1)
    layer = layer_of(category) if category else L_WORKLOAD
    layer_weight = LAYER_WEIGHTS[layer]
    base = weight * layer_weight * confidence * (1 - noise_score)

    age_hours = (time.time() - created_at) / 3600
    age_bonus = min(age_hours * AGE_BONUS_PER_HOUR, AGE_BONUS_CAP)

    # Decays linearly to zero across NOVELTY_WINDOW_HOURS.
    novelty_bonus = NOVELTY_BONUS * max(0.0, 1.0 - age_hours / NOVELTY_WINDOW_HOURS)

    due_bonus = 0.0
    if due_date is not None:
        hours_until = (due_date - time.time()) / 3600
        if hours_until <= 24:
            due_bonus = 2.0
        elif hours_until <= 72:
            due_bonus = 1.0

    total = base + age_bonus + novelty_bonus + due_bonus
    factors: dict[str, Any] = {
        "severity": severity or "info",
        "severity_weight": weight,
        "layer": LAYER_NAMES.get(layer, str(layer)),
        "layer_weight": layer_weight,
        "confidence": round(confidence, 3),
        "noise_score": round(noise_score, 3),
        "base": round(base, 3),
        "age_bonus": round(age_bonus, 3),
        "novelty_bonus": round(novelty_bonus, 3),
        "due_bonus": due_bonus,
        "total": round(total, 3),
    }
    return total, factors


# SLO definitions change rarely; re-reading them for every created item would
# hit the database once per finding per scan for data that is stable for hours.
_slo_defs_cache: tuple[float, list[dict]] = (0.0, [])
_SLO_CACHE_TTL = 60.0


def _slo_impact(namespace: str | None, resources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Registered SLOs this item's resources plausibly back.

    Matching is deliberately conservative — a service name equal to the item's
    namespace, or prefixing a resource name. A wrong SLO chip teaches the
    operator to ignore the right ones.
    """
    global _slo_defs_cache
    try:
        now = time.time()
        if now - _slo_defs_cache[0] > _SLO_CACHE_TTL:
            from .slo_registry import list_slo_definitions

            _slo_defs_cache = (now, list_slo_definitions())
        defs = _slo_defs_cache[1]
        if not defs:
            return []
        names = [str(r.get("name", "")) for r in resources or []]
        hits = []
        for d in defs:
            svc = str(d.get("service_name", ""))
            if not svc:
                continue
            if svc == (namespace or "") or any(n == svc or n.startswith(f"{svc}-") for n in names):
                hits.append({"service": svc, "slo_type": d.get("slo_type", ""), "target": d.get("target")})
        return hits
    except Exception:
        _inbox_logger.debug("SLO impact matching failed", exc_info=True)
        return []


def create_inbox_item(item: dict[str, Any]) -> str:
    item_id = _gen_id()
    now = int(time.time())
    priority, factors = explain_priority(
        severity=item.get("severity"),
        confidence=item.get("confidence", 0),
        noise_score=item.get("noise_score", 0),
        created_at=now,
        due_date=item.get("due_date"),
        category=_item_category(item),
    )

    metadata = item.setdefault("metadata", {})
    if isinstance(metadata, dict):
        # Why this rank — the factors behind the score, for the UI to show.
        metadata["priority_factors"] = factors

        # Which registered SLOs this item plausibly burns.
        slo_hits = _slo_impact(item.get("namespace"), item.get("resources") or [])
        if slo_hits:
            metadata["slo_impact"] = slo_hits

        # Which visit this is. Episodes already count recurrence for causes;
        # an ordinary item that came back looked new every time, so a chronic
        # offender read as a fresh incident on each return.
        corr_key = item.get("correlation_key")
        if corr_key:
            try:
                prior = get_inbox_repo().count_correlation_history(corr_key, now - 30 * 86400)
                metadata["recurrence_30d"] = prior + 1
            except Exception:
                _inbox_logger.debug("Recurrence count failed for %s", corr_key, exc_info=True)

    cluster_id = item.get("cluster_id") or _get_cluster_id()
    get_inbox_repo().insert_item(item_id, item, priority, cluster_id, now)
    _publish_event(
        "inbox_item_created",
        item_id,
        {"title": item["title"], "severity": item.get("severity"), "item_type": item["item_type"]},
    )
    return item_id


def get_inbox_item(item_id: str) -> dict[str, Any] | None:
    row = get_inbox_repo().fetch_item(item_id)
    if row is None:
        return None
    return _deserialize_row(row)


def _collapse_episode_symptoms(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Take out the items an open episode already explains.

    They are not dropped from the product — the episode panel lists them under
    their cause, which is the whole point of having a cause. Leaving them in
    the queue as well would make an episode *add* rows rather than remove them,
    and the complaint episodes exist to answer was volume.

    The count comes back with them so the caller can say how many were folded
    away. Items disappearing from a work queue with no explanation is its own
    way of losing someone's trust.
    """
    try:
        from .monitor.episodes import symptom_keys_by_episode

        index = symptom_keys_by_episode()
    except Exception:
        _inbox_logger.exception("Could not read episode symptoms — showing every item")
        return items, 0

    if not index:
        return items, 0

    kept: list[dict[str, Any]] = []
    collapsed = 0
    for item in items:
        episode_id = index.get(item.get("correlation_key") or "")
        if episode_id:
            collapsed += 1
            continue
        kept.append(item)
    return kept, collapsed


def _escalated_targets() -> set[str]:
    """Correlation keys of findings with an open "Auto-fix stopped" item.

    The escalation (``monitor/fix_escalation``) is keyed ``fix-breaker:<key>``
    and carries everything the finding's own item says, plus what was tried
    and who owns it.
    """
    try:
        from .monitor.fix_breaker import ESCALATION_CREATOR, ESCALATION_PREFIX

        rows = get_inbox_repo().fetch_open_by_creator(ESCALATION_CREATOR)
    except Exception:
        _inbox_logger.exception("Could not read open fix escalations — showing every item")
        return set()
    return {
        key[len(ESCALATION_PREFIX) :]
        for key in (str(r.get("correlation_key") or "") for r in rows)
        if key.startswith(ESCALATION_PREFIX)
    }


def _fold_escalated_findings(
    items: list[dict[str, Any]], targets: set[str] | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Take out a finding's own item while its "Auto-fix stopped" item is open.

    Both were listed, one under the other, for the same condition: the
    finding, and the escalation that explains why auto-fix gave up on it.
    The escalation is the one a person acts on, and it names the finding.
    The finding's item comes back when the escalation resolves.
    """
    targets = _escalated_targets() if targets is None else targets
    if not targets:
        return items, 0
    kept = [i for i in items if (i.get("correlation_key") or "") not in targets]
    return kept, len(items) - len(kept)


def _fold_everywhere(
    ungrouped: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    fold: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Apply ``fold`` to the loose items *and* to any groups.

    Folding only the loose list meant the feature quietly stopped working
    whenever "group by correlation" was on: items that happened to be grouped
    stayed in the queue while the rest disappeared, which is worse than
    either behaviour on its own.

    A group left with one item is no longer a group, so it is unwrapped back
    into the loose list rather than rendered as a group of one.
    """
    kept, folded = fold(ungrouped)

    remaining_groups: list[dict[str, Any]] = []
    for group in groups:
        group_kept, group_folded = fold(group.get("items") or [])
        folded += group_folded
        if not group_kept:
            continue
        if len(group_kept) == 1:
            kept.extend(group_kept)
            continue
        remaining_groups.append({**group, "items": group_kept, "count": len(group_kept)})

    return kept, remaining_groups, folded


def _collapse_episode_symptoms_everywhere(
    ungrouped: list[dict[str, Any]], groups: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Collapse episode symptoms out of the loose items and out of any groups."""
    return _fold_everywhere(ungrouped, groups, _collapse_episode_symptoms)


def _fold_escalated_everywhere(
    ungrouped: list[dict[str, Any]], groups: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Fold escalated findings out of the loose items and out of any groups."""
    targets = _escalated_targets()
    return _fold_everywhere(ungrouped, groups, lambda items: _fold_escalated_findings(items, targets))


def list_inbox_items(
    item_type: str | None = None,
    status: str | None = None,
    namespace: str | None = None,
    claimed_by: str | None = None,
    severity: str | None = None,
    group_by: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    exclude_clause = None
    if status == "archived":
        exclude_clause = None
    elif status == "agent_cleared":
        exclude_clause = "status NOT IN ('archived')"
    elif status == "__needs_attention__":
        # Only fully-closed states are excluded here. Freshly bridged monitor
        # findings start in 'new' and pass through 'agent_reviewing'/
        # 'agent_review_failed' while the async triage pipeline runs — those
        # are still open issues the UI renders (spinner/badges in InboxItem),
        # so hiding them made active critical findings invisible by default.
        exclude_clause = NEEDS_ATTENTION_CLAUSE
        status = None
    else:
        exclude_clause = "status NOT IN ('archived', 'agent_cleared')"
    where_parts = [
        "(snoozed_until IS NULL OR snoozed_until <= ?)",
    ]
    if exclude_clause:
        where_parts.append(exclude_clause)
    params: list[Any] = [int(time.time())]

    if item_type:
        where_parts.append("item_type = ?")
        params.append(item_type)
    if status:
        where_parts.append("status = ?")
        params.append(status)
    if namespace:
        where_parts.append("namespace = ?")
        params.append(namespace)
    if claimed_by == "__null__":
        where_parts.append("claimed_by IS NULL")
    elif claimed_by:
        where_parts.append("claimed_by = ?")
        params.append(claimed_by)
    if severity:
        where_parts.append("severity = ?")
        params.append(severity)

    where = " AND ".join(where_parts)
    params.extend([limit, offset])
    rows = get_inbox_repo().query_items(where, tuple(params))
    items = [_deserialize_row(r) for r in rows]

    groups: list[dict[str, Any]] = []
    ungrouped: list[dict[str, Any]] = []

    if group_by == "correlation":
        corr_map: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            key = item.get("correlation_key")
            if key:
                corr_map.setdefault(key, []).append(item)
            else:
                ungrouped.append(item)

        for key, group_items in corr_map.items():
            if len(group_items) >= 2:
                severities = [i.get("severity") for i in group_items if i.get("severity")]
                top = "critical" if "critical" in severities else ("warning" if "warning" in severities else "info")
                groups.append(
                    {
                        "correlation_key": key,
                        "items": group_items,
                        "count": len(group_items),
                        "top_severity": top,
                    }
                )
            else:
                ungrouped.extend(group_items)
    else:
        ungrouped = items

    ungrouped, groups, collapsed = _collapse_episode_symptoms_everywhere(ungrouped, groups)
    ungrouped, groups, escalated = _fold_escalated_everywhere(ungrouped, groups)
    all_for_stats = ungrouped + [i for g in groups for i in g["items"]]
    return {
        "items": ungrouped,
        "groups": groups,
        "stats": _compute_stats(all_for_stats),
        "total": len(all_for_stats),
        "collapsedIntoEpisodes": collapsed,
        "collapsedIntoEscalations": escalated,
    }


def _compute_stats(items: list[dict[str, Any]]) -> dict[str, int]:
    stats: dict[str, int] = {}
    for item in items:
        s = item.get("status", "new")
        stats[s] = stats.get(s, 0) + 1
    stats["total"] = len(items)
    return stats


def get_inbox_stats() -> dict[str, int]:
    now = int(time.time())
    repo = get_inbox_repo()
    return _stats_from_rows(repo.get_stats_rows(now), repo.fetch_needs_attention_rows(now))


def _needs_attention_counts(rows: list[Any]) -> dict[str, int]:
    """The needs-attention figures, from the same rows the Needs Attention list shows.

    One definition, served here and used by every UI surface (bell, sidebar,
    agent dock, Inbox filter pill): open items a person still has to look at
    (``NEEDS_ATTENTION_CLAUSE``: not resolved, archived or agent-cleared, not
    informational, not snoozed), minus the symptoms an open episode already
    explains, which the list folds under their cause, and minus findings whose
    "Auto-fix stopped" item is open, which the list folds under that item.

    The count used to be a per-status sum of everything not closed. It counted
    informational items and episode symptoms the list hides, so on the live
    cluster the bell said 45 while the list showed 12.
    """
    items = [{"correlation_key": r["correlation_key"], "severity": r["severity"]} for r in rows]
    kept, collapsed = _collapse_episode_symptoms(items)
    kept, escalated = _fold_escalated_findings(kept)
    keys = {i["correlation_key"] for i in kept if i["correlation_key"]}
    unkeyed = sum(1 for i in kept if not i["correlation_key"])
    return {
        "needs_attention": len(kept),
        # Severity of the items counted above, so "N need attention (M critical)"
        # is about the same N. These keys never existed before; the UI read
        # them and always got 0.
        "critical": sum(1 for i in kept if i["severity"] == "critical"),
        "warning": sum(1 for i in kept if i["severity"] == "warning"),
        # Everything else counted above: "low", or no severity at all.
        # Without it the severity badges summed to less than the count
        # beside them and those items had no badge.
        "low": sum(1 for i in kept if i["severity"] not in ("critical", "warning")),
        # Distinct conditions among them: items without a key are each their own.
        "unique_issues": len(keys) + unkeyed,
        "collapsed_into_episodes": collapsed,
        "collapsed_into_escalations": escalated,
    }


def _stats_from_rows(rows: list[Any], attention_rows: list[Any] | None = None) -> dict[str, int]:
    """Compute inbox stats from status aggregation rows and the needs-attention rows."""
    stats: dict[str, int] = {}
    total = 0
    cleared = 0
    archived = 0
    for row in rows:
        stats[row["status"]] = row["cnt"]
        if row["status"] == "agent_cleared":
            cleared += row["cnt"]
        elif row["status"] == "archived":
            archived += row["cnt"]
        else:
            total += row["cnt"]
    stats["total"] = total
    stats["agent_cleared"] = cleared
    stats["archived"] = archived
    stats.update(_needs_attention_counts(attention_rows or []))
    return stats


async def async_list_inbox_items(
    item_type: str | None = None,
    status: str | None = None,
    namespace: str | None = None,
    claimed_by: str | None = None,
    created_by: str | None = None,
    severity: str | None = None,
    group_by: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Async version of list_inbox_items — uses asyncpg instead of psycopg2."""
    exclude_clause = None
    if status == "archived":
        exclude_clause = None
    elif status == "agent_cleared":
        exclude_clause = "status NOT IN ('archived')"
    elif status == "__needs_attention__":
        # See list_inbox_items() for why 'new'/'agent_reviewing'/
        # 'agent_review_failed' must stay visible in Needs Attention.
        exclude_clause = NEEDS_ATTENTION_CLAUSE
        status = None
    else:
        exclude_clause = "status NOT IN ('archived', 'agent_cleared')"
    where_parts = [
        "(snoozed_until IS NULL OR snoozed_until <= ?)",
    ]
    if exclude_clause:
        where_parts.append(exclude_clause)
    params: list[Any] = [int(time.time())]

    if item_type:
        where_parts.append("item_type = ?")
        params.append(item_type)
    if status:
        where_parts.append("status = ?")
        params.append(status)
    if namespace:
        where_parts.append("namespace = ?")
        params.append(namespace)
    if claimed_by == "__null__":
        where_parts.append("claimed_by IS NULL")
    elif claimed_by:
        where_parts.append("claimed_by = ?")
        params.append(claimed_by)
    if created_by == "__not_system__":
        placeholders = ", ".join("?" for _ in SYSTEM_CREATORS)
        where_parts.append(f"created_by NOT IN ({placeholders})")
        params.extend(SYSTEM_CREATORS)
    elif created_by:
        where_parts.append("created_by = ?")
        params.append(created_by)
    if severity:
        where_parts.append("severity = ?")
        params.append(severity)

    where = " AND ".join(where_parts)
    params.extend([limit, offset])
    rows = await get_inbox_repo().async_query_items(where, tuple(params))
    items = [_deserialize_row(r) for r in rows]

    groups: list[dict[str, Any]] = []
    ungrouped: list[dict[str, Any]] = []

    if group_by == "correlation":
        corr_map: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            key = item.get("correlation_key")
            if key:
                corr_map.setdefault(key, []).append(item)
            else:
                ungrouped.append(item)

        for key, group_items in corr_map.items():
            if len(group_items) >= 2:
                severities = [i.get("severity") for i in group_items if i.get("severity")]
                top = "critical" if "critical" in severities else ("warning" if "warning" in severities else "info")
                groups.append(
                    {
                        "correlation_key": key,
                        "items": group_items,
                        "count": len(group_items),
                        "top_severity": top,
                    }
                )
            else:
                ungrouped.extend(group_items)
    else:
        ungrouped = items

    ungrouped, groups, collapsed = _collapse_episode_symptoms_everywhere(ungrouped, groups)
    ungrouped, groups, escalated = _fold_escalated_everywhere(ungrouped, groups)
    all_for_stats = ungrouped + [i for g in groups for i in g["items"]]
    return {
        "items": ungrouped,
        "groups": groups,
        "stats": _compute_stats(all_for_stats),
        "total": len(all_for_stats),
        "collapsedIntoEpisodes": collapsed,
        "collapsedIntoEscalations": escalated,
    }


async def async_get_inbox_stats() -> dict[str, int]:
    """Async version of get_inbox_stats — uses asyncpg."""
    now = int(time.time())
    repo = get_inbox_repo()
    rows = await repo.async_get_stats_rows(now)
    attention_rows = await repo.async_fetch_needs_attention_rows(now)
    # The episode index is a synchronous database read.
    return await asyncio.to_thread(_stats_from_rows, rows, attention_rows)


_STALE_THRESHOLD = 300  # 5 minutes


def sweep_stale_items() -> int:
    """Return items stuck in agent_reviewing to the queue.

    Called from the scan cycle as well as at startup. It used to run only at
    startup, so an item the agent picked up and never finished sat in
    agent_reviewing until the next restart — three were found stuck for 73
    minutes on a live cluster, with a five-minute threshold that could not fire.
    A guard that only runs when the process boots does not guard anything while
    it is running.
    """
    repo = get_inbox_repo()
    now = int(time.time())
    stale_cutoff = now - _STALE_THRESHOLD
    rows = repo.fetch_stale_agent_reviewing(stale_cutoff)
    swept = 0
    for row in rows:
        item = _deserialize_row(row)
        metadata = item.get("metadata", {})
        metadata.pop("triaged", None)
        repo.update_triage_result(row["id"], "new", metadata, item.get("summary", ""), now)
        swept += 1
    if swept:
        _inbox_logger.info("Startup sweep: reset %d stale agent_reviewing items to new", swept)
    return swept


# An item nobody has looked at in this long is not work anybody is going to do.
# On a live cluster 40 of 76 open items were more than 40 hours old, which is
# how an inbox stops being a queue and becomes a wall people scroll past.
_UNTOUCHED_EXPIRY_HOURS = 48


def expire_untouched_items() -> int:
    """Archive open items nobody has claimed, snoozed or acted on in 48 hours.

    Deliberately narrow. Anything claimed by a person, pinned, or created by a
    human is left alone regardless of age — the point is to clear machine-raised
    noise nobody engaged with, not to tidy away somebody's work.
    """
    repo = get_inbox_repo()
    cutoff = int(time.time()) - _UNTOUCHED_EXPIRY_HOURS * 3600
    try:
        rows = repo.fetch_untouched_open_items(cutoff)
    except Exception:
        _inbox_logger.exception("Could not look for untouched items — expiring nothing")
        return 0

    now = int(time.time())
    expired = 0
    for row in rows:
        item = _deserialize_row(row)
        if item.get("claimed_by") or item.get("pinned_by"):
            continue
        if item.get("created_by") not in SYSTEM_CREATORS:
            continue
        repo.archive_with_reason(
            item["id"],
            f"No activity for {_UNTOUCHED_EXPIRY_HOURS}h",
            item.get("metadata") or {},
            now,
        )
        _publish_event("inbox_item_updated", item["id"], {"status": "archived", "reason": "untouched"})
        expired += 1
    if expired:
        repo.commit()
    return expired


def _current_restart_counts() -> list[dict]:
    """Every container's restart count right now, for the reset snapshot.

    Failure here is not fatal to the reset. Without a snapshot the inbox still
    clears and the watermark still applies; restart findings simply report
    lifetime counts, which is what they did before resets existed.
    """
    from .errors import ToolError
    from .k8s_client import get_core_client, safe

    pods = safe(lambda: get_core_client().list_pod_for_all_namespaces())
    if isinstance(pods, ToolError):
        _inbox_logger.warning("Reset could not snapshot restart counts: %s", pods)
        return []
    counts = []
    for pod in pods.items:
        for cs in pod.status.container_statuses or []:
            counts.append(
                {
                    "namespace": pod.metadata.namespace,
                    "pod": pod.metadata.name,
                    "container": cs.name,
                    "restart_count": cs.restart_count,
                }
            )
    return counts


def reset_preview() -> dict:
    """What a reset would archive right now, for the confirmation to name.

    Counted from the same rows ``reset_inbox`` archives, so the number in the
    dialog is the number that goes. The needs-attention count it used to show
    leaves out informational, snoozed and agent-cleared items, which a reset
    archives too.
    """
    from .monitor.episodes import list_open as list_open_episodes

    items = pinned = claimed = 0
    for row in get_inbox_repo().fetch_all_open_items():
        item = _deserialize_row(row)
        items += 1
        if item.get("pinned_by"):
            pinned += 1
        if item.get("claimed_by"):
            claimed += 1
    try:
        episodes = len(list_open_episodes())
    except Exception:
        _inbox_logger.exception("Reset preview: open episodes could not be read")
        episodes = None
    return {"items": items, "pinned": pinned, "claimed": claimed, "episodes": episodes}


def reset_inbox(actor: str) -> dict:
    """Archive everything open, mark a new baseline, and let the next scan refill.

    Nothing is deleted. Every item keeps its row and its history; they move to
    ``archived`` with a reason naming who reset and when, so the record of what
    the cluster looked like survives even though the queue no longer shows it.

    Pinned and claimed items are archived along with everything else. That is
    the instruction — a reset that leaves things behind is not a reset — but
    the counts come back in the response so a caller can say out loud what it
    is about to take, rather than quietly dropping somebody's marked work.

    What returns after this is what is *true now*: current-state findings
    reappear on the next scan if they still hold, and counting findings start
    from zero. That is the whole point. An inbox that says a pod restarted 122
    times, when 118 of those were yesterday, is reporting history as though it
    were news.
    """
    from .monitor import baseline
    from .monitor.episodes import dismiss as dismiss_episode
    from .monitor.episodes import list_open as list_open_episodes
    from .repositories.reset_repo import get_reset_repo

    repo = get_inbox_repo()
    reset_repo = get_reset_repo()
    now = int(time.time())

    reset_id = reset_repo.record(reset_at=now, reset_by=actor or "unknown")

    # Snapshot before archiving. If the snapshot fails the reset still stands;
    # doing it first only means a crash leaves a baseline nobody reads.
    try:
        snapshot = _current_restart_counts()
        saved = reset_repo.save_restart_baseline(reset_id, snapshot)
        reset_repo.prune_baselines_before(reset_id)
    except Exception:
        _inbox_logger.exception("Reset baseline snapshot failed — restart counts stay cumulative")
        saved = 0

    rows = repo.fetch_all_open_items()
    archived = pinned = claimed = 0
    for row in rows:
        item = _deserialize_row(row)
        if item.get("pinned_by"):
            pinned += 1
        if item.get("claimed_by"):
            claimed += 1
        repo.archive_with_reason(item["id"], f"Inbox reset by {actor}", item.get("metadata") or {}, now)
        _publish_event("inbox_item_updated", item["id"], {"status": "archived", "reason": "reset"})
        archived += 1
    if archived:
        repo.commit()

    # Episodes outlive their symptoms, so clearing the inbox without closing
    # them would leave a banner pointing at symptoms that are no longer there.
    episodes_closed = 0
    for episode in list_open_episodes():
        if dismiss_episode(episode["id"], f"reset:{actor}"):
            episodes_closed += 1

    reset_repo.record_outcome(reset_id=reset_id, items_archived=archived, episodes_closed=episodes_closed)
    baseline.invalidate()

    _inbox_logger.info(
        "Inbox reset by %s — archived %d items (%d pinned, %d claimed), closed %d episodes, baselined %d containers",
        actor,
        archived,
        pinned,
        claimed,
        episodes_closed,
        saved,
    )
    return {
        "reset_id": reset_id,
        "reset_at": now,
        "reset_by": actor,
        "items_archived": archived,
        "pinned_archived": pinned,
        "claimed_archived": claimed,
        "episodes_closed": episodes_closed,
        "containers_baselined": saved,
    }


def update_item_status(item_id: str, new_status: str, actor: str = "") -> bool:
    item = get_inbox_item(item_id)
    if item is None:
        return False

    item_type = item["item_type"]
    current_status = item["status"]
    transitions = _get_transitions(item_type)
    valid_next = transitions.get(current_status, [])

    if new_status not in valid_next:
        return False

    now = int(time.time())
    resolved_at = now if new_status == "resolved" else item.get("resolved_at")
    get_inbox_repo().update_status(item_id, new_status, now, resolved_at)
    event_type = "inbox_item_resolved" if new_status == "resolved" else "inbox_item_updated"
    _publish_event(event_type, item_id, {"status": new_status})
    if actor:
        record_interaction(actor=actor, interaction_type=new_status, item_id=item_id, decision=new_status)
    return True


def claim_item(item_id: str, username: str, user_token: str | None = None) -> bool:
    """Claim an item and generate its investigation view.

    ``user_token`` is the claimant's forwarded OAuth token; view-plan tools run
    with it so the generated view shows only what that person may read.
    Synchronous (DB + possibly an LLM call) — async callers use a thread.
    """
    item = get_inbox_item(item_id)
    if item is None:
        return False

    now = int(time.time())
    current = item["status"]
    if current not in _CLAIMABLE_STATES and current != "claimed":
        return False
    target_status = "claimed" if current in _CLAIMABLE_STATES else current

    get_inbox_repo().update_claim_and_status(item_id, username, target_status, now)

    updated = get_inbox_item(item_id)
    if not updated or updated["claimed_by"] != username:
        return False

    _publish_event("inbox_item_claimed", item_id, {"claimed_by": username, "claimed_at": now})
    if target_status != current:
        _publish_event("inbox_item_updated", item_id, {"status": target_status})

    _generate_view_for_item(item_id, item, username, user_token=user_token)

    return True


_COMPONENT_KINDS = [
    "topology",
    "metric_card",
    "stat_card",
    "chart",
    "data_table",
    "info_card_grid",
    "status_list",
    "log_viewer",
    "yaml_viewer",
    "timeline",
    "blast_radius",
    "resource_counts",
    "key_value",
    "badge_list",
    "progress_list",
]

_VIEW_LAYOUT_PROMPT = """You are designing a dashboard for an SRE investigating this issue:
Title: {title}
Summary: {summary}
Investigation: {investigation}
Suspected cause: {cause}
Recommended fix: {fix}
Namespace: {namespace}
Resources: {resources}

Available component kinds: {kinds}

Design 3-5 dashboard components. For topology, use props like {{"kinds": ["Pod","Service","NetworkPolicy"], "namespace": "X", "perspective": "network"}}.
For yaml_viewer, include the recommended YAML (e.g. a NetworkPolicy). For metric_card/stat_card, include a PromQL query.
Reply ONLY with valid JSON, no markdown:
{{"components": [{{"kind": "...", "title": "...", "props": {{...}}}}]}}"""


def _generate_view_for_item(
    item_id: str, item: dict[str, Any], owner: str = "system", *, user_token: str | None = None
) -> None:
    """Generate an investigation view when a user claims an item."""
    metadata = item.get("metadata", {})
    if not metadata.get("investigation_summary") and not metadata.get("action_plan") and not metadata.get("view_plan"):
        return

    if item.get("view_id"):
        return

    repo = get_inbox_repo()
    try:
        metadata["view_status"] = "generating"
        now = int(time.time())
        repo.update_metadata(item_id, metadata, now)

        view_plan = metadata.get("view_plan", [])
        if view_plan:
            from .view_executor import execute_view_plan

            layout = execute_view_plan(view_plan, item, user_token=user_token)
            if not layout:
                layout = _fallback_layout(item, metadata)
        else:
            layout = _generate_smart_layout(item, metadata)

        from .db import save_view

        view_id = f"cv-{uuid.uuid4().hex[:12]}"
        # Titles are unique per owner (idx_views_owner_title). Two incidents
        # with the same title used to resolve to the same view, so claiming the
        # second overwrote the first one's evidence; the item id keeps them apart.
        title = f"Investigation: {item['title'][:60]} · {item_id[-6:]}"
        view_type = "incident" if item.get("severity") in ("critical", "warning") else "plan"

        saved_id = save_view(
            owner=owner,
            view_id=view_id,
            title=title,
            description=item.get("summary", ""),
            layout=layout,
            view_type=view_type,
            status="active",
            trigger_source="agent",
            finding_id=item.get("finding_id") or item_id,
            visibility="team",
            reuse_by_title=False,
        )
        if not saved_id:
            raise RuntimeError(f"view for inbox item {item_id} was not saved")
        view_id = saved_id

        metadata["view_status"] = "ready"
        now = int(time.time())
        repo.update_metadata_and_view(item_id, view_id, metadata, now)
        _publish_event("inbox_item_updated", item_id, {"view_id": view_id})
        _inbox_logger.info("Generated view %s for inbox item %s", view_id, item_id)
    except Exception:
        _inbox_logger.exception("View generation failed for %s", item_id)
        metadata["view_status"] = "failed"
        try:
            now = int(time.time())
            repo.update_metadata(item_id, metadata, now)
        except Exception:
            _inbox_logger.exception("Failed to update view_status for %s", item_id)


def _generate_smart_layout(item: dict[str, Any], metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Ask Claude to design the investigation dashboard layout."""
    resources_str = ", ".join(f"{r['kind']}/{r['name']}" for r in item.get("resources", []))
    prompt = _VIEW_LAYOUT_PROMPT.format(
        title=item.get("title", ""),
        summary=item.get("summary", ""),
        investigation=metadata.get("investigation_summary", ""),
        cause=metadata.get("suspected_cause", ""),
        fix=metadata.get("recommended_fix", ""),
        namespace=item.get("namespace") or "cluster-wide",
        resources=resources_str or "none",
        kinds=", ".join(_COMPONENT_KINDS),
    )

    try:
        from .agent import borrow_client
        from .config import get_settings

        with borrow_client() as client:
            response = client.messages.create(
                model=get_settings().agent.model,
                max_tokens=1500,
                messages=[{"role": "user", "content": prompt}],
            )
            text = response.content[0].text.strip()

            match = _re.search(r"\{.*\}", text, _re.DOTALL)
            if match:
                try:
                    data = json.loads(match.group())
                    components = data.get("components", [])
                    if components:
                        valid = [c for c in components if c.get("kind") in _COMPONENT_KINDS]
                        if valid:
                            _inbox_logger.info("Agent designed %d-component view layout", len(valid))
                            return valid
                except json.JSONDecodeError:
                    _inbox_logger.warning("View layout JSON parse failed, using fallback")
    except Exception:
        _inbox_logger.exception("Smart layout generation failed, using fallback")

    return _fallback_layout(item, metadata)


def _fallback_layout(item: dict[str, Any], metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Simple fallback layout when agent layout generation fails."""
    layout: list[dict[str, Any]] = []
    if metadata.get("investigation_summary"):
        layout.append(
            {
                "kind": "info_card_grid",
                "title": "Investigation",
                "props": {
                    "cards": [
                        {"label": "Summary", "value": str(metadata["investigation_summary"])},
                        {"label": "Suspected Cause", "value": str(metadata.get("suspected_cause", "Unknown"))},
                        {"label": "Recommended Fix", "value": str(metadata.get("recommended_fix", "N/A"))},
                    ],
                },
            }
        )
    # No resource_counts card here: without measured counts it rendered as an
    # empty widget. Downstream dependents are shown by name with an unknown
    # status, because the graph knows who depends on the resource, not their health.
    dependents = _blast_radius_items(metadata.get("blast_radius"))
    if dependents:
        layout.append({"kind": "status_list", "title": "Downstream Dependents", "props": {"items": dependents}})
    return layout


def _blast_radius_items(blast: Any) -> list[dict[str, Any]]:
    """status_list items from stored blast-radius metadata (``Kind/namespace/name`` keys)."""
    if not isinstance(blast, dict):
        return []
    items: list[dict[str, Any]] = []
    for key in blast.get("affected_resources") or []:
        kind, _, rest = str(key).partition("/")
        namespace, _, name = rest.partition("/")
        label = f"{kind}/{name}" if name else str(key)
        items.append(
            {
                "name": label,
                "status": "unknown",
                "detail": f"depends on this resource · namespace {namespace or 'cluster'}",
            }
        )
    total = blast.get("affected_count")
    if isinstance(total, int) and total > len(items) and items:
        items.append({"name": f"{total - len(items)} more not shown", "status": "unknown", "detail": ""})
    return items


def claim_allowed(item: dict[str, Any]) -> bool:
    """Whether claim_and_investigate's status change is a transition the lifecycle allows."""
    status = item.get("status", "")
    target = "in_progress" if status in ("triaged", "claimed") else "claimed"
    return target in _TRANSITIONS.get(status, [])


def claim_and_investigate(item_id: str, username: str) -> bool:
    """Atomically claim an item and transition to in_progress.

    Claims only. ``inbox_investigation.request_investigation`` starts the
    investigation that ``POST /inbox/{id}/investigate`` promises.
    """
    item = get_inbox_item(item_id)
    if item is None:
        return False

    now = int(time.time())
    target_status = "in_progress" if item["status"] in ("triaged", "claimed") else "claimed"

    get_inbox_repo().update_claim_and_status(item_id, username, target_status, now)

    updated = get_inbox_item(item_id)
    if updated and updated["claimed_by"] == username:
        _publish_event("inbox_item_claimed", item_id, {"claimed_by": username, "claimed_at": now})
        _publish_event("inbox_item_updated", item_id, {"status": target_status})
        return True
    return False


def unclaim_item(item_id: str, actor: str = "") -> bool:
    now = int(time.time())
    get_inbox_repo().clear_claim(item_id, now)
    _publish_event("inbox_item_updated", item_id, {"claimed_by": None})
    if actor:
        record_interaction(actor=actor, interaction_type="unclaim", item_id=item_id)
    return True


def snooze_item(item_id: str, hours: float, actor: str = "") -> bool:
    item = get_inbox_item(item_id)
    if item is None:
        return False

    now = int(time.time())
    snoozed_until = now + int(hours * 3600)

    metadata = item.get("metadata", {})
    metadata["pre_snooze_status"] = item["status"]

    get_inbox_repo().set_snooze(item_id, snoozed_until, metadata, now)
    if actor:
        record_interaction(actor=actor, interaction_type="snooze", item_id=item_id, metadata={"hours": hours})
    return True


def unsnooze_expired() -> int:
    now = int(time.time())
    repo = get_inbox_repo()
    rows = repo.fetch_expired_snoozed(now)
    count = 0
    for row in rows:
        raw = row["metadata"]
        metadata = json.loads(raw) if isinstance(raw, str) else (raw or {})
        pre_status = metadata.pop("pre_snooze_status", "new")
        repo.clear_snooze(row["id"], pre_status, metadata, now)
        count += 1
    if count:
        repo.commit()
    return count


def mute_correlation_key(correlation_key: str, muted_by: str, reason: str, hours: float | None = None) -> None:
    """Silence a condition the operator has judged uninteresting.

    Without this there is no way to say "yes, I know, stop telling me". A
    monitoring tool that cannot be told to be quiet gets ignored wholesale,
    which costs far more signal than the muted item ever did.
    """
    now = int(time.time())
    until = int(now + hours * 3600) if hours else None
    get_inbox_repo().set_mute(correlation_key, until, muted_by, reason, now)
    _inbox_logger.info(
        "Muted %s by %s%s (%s)", correlation_key, muted_by, f" for {hours}h" if hours else " indefinitely", reason
    )


def unmute_correlation_key(correlation_key: str) -> None:
    get_inbox_repo().clear_mute(correlation_key)
    _inbox_logger.info("Unmuted %s", correlation_key)


def upsert_inbox_item(item: dict[str, Any]) -> str:
    repo = get_inbox_repo()
    corr_key = item.get("correlation_key")
    # Drop muted conditions here rather than filtering on read: an item that is
    # never created cannot resurface, be counted in needs-attention, or trigger
    # an investigation that costs a model call to produce something nobody
    # asked for.
    if corr_key and get_inbox_repo().is_muted(corr_key, int(time.time())):
        return ""
    item_type = item["item_type"]

    existing = None
    if corr_key:
        row = repo.find_active_by_correlation(corr_key, item_type)
        if row:
            existing = _deserialize_row(row)
        else:
            recently_resolved = repo.find_recently_resolved(corr_key, item_type, int(time.time()) - 86400)
            if recently_resolved:
                return recently_resolved["id"]

    if existing is None:
        return create_inbox_item(item)

    merged_resources = _merge_resources(existing.get("resources", []), item.get("resources", []))

    now = int(time.time())
    priority, factors = explain_priority(
        severity=item.get("severity", existing.get("severity")),
        confidence=item.get("confidence", existing.get("confidence", 0)),
        noise_score=item.get("noise_score", existing.get("noise_score", 0)),
        created_at=existing["created_at"],
        due_date=item.get("due_date", existing.get("due_date")),
        category=_item_category(item) or _item_category(existing),
    )

    # The score just moved; the math shown for it must move with it, or the
    # explainer disproves itself on the first re-scan.
    existing_md = existing.get("metadata") or {}
    if isinstance(existing_md, dict):
        existing_md["priority_factors"] = factors
        # A UI link added after the item was created (or one that moved) is
        # carried over; otherwise items opened earlier never get the deep link.
        new_link = (item.get("metadata") or {}).get("ui_link")
        if new_link:
            existing_md["ui_link"] = new_link
        try:
            repo.update_metadata(existing["id"], existing_md, now)
        except Exception:
            _inbox_logger.debug("Failed to refresh priority factors for %s", existing["id"], exc_info=True)

    # Pass the freshly generated wording through. Without this the item keeps
    # its original title forever: the prune path re-points `resources` at
    # whichever pod is currently unhealthy, but the title still names the pod
    # that was unhealthy when the item was first raised. Operators then see a
    # pod name that no longer exists and reasonably conclude the whole item is
    # stale, when the underlying condition is live.
    repo.update_resources_and_priority(
        existing["id"],
        merged_resources,
        priority,
        now,
        title=item.get("title"),
        summary=item.get("summary"),
    )
    return existing["id"]


def escalate_assessment(item_id: str) -> str | None:
    item = get_inbox_item(item_id)
    if item is None or item["item_type"] != "task":
        return None

    repo = get_inbox_repo()
    now = int(time.time())
    repo.resolve_item(item_id, now)

    finding_item = {
        "item_type": "task",
        "title": item["title"],
        "summary": item.get("summary", ""),
        "severity": item.get("severity", "warning"),
        "confidence": item.get("confidence", 0),
        "noise_score": 0,
        "namespace": item.get("namespace"),
        "resources": item.get("resources", []),
        "correlation_key": item.get("correlation_key"),
        "created_by": "system:monitor",
        "metadata": {"escalated_from": item_id},
    }
    finding_id = create_inbox_item(finding_item)

    metadata = item.get("metadata", {})
    metadata["escalated_to"] = finding_id
    repo.update_metadata(item_id, metadata, now)

    return finding_id


def pin_item(item_id: str, username: str) -> bool:
    item = get_inbox_item(item_id)
    if item is None:
        return False

    pinned = item.get("pinned_by", [])
    if username in pinned:
        pinned.remove(username)
    else:
        pinned.append(username)

    now = int(time.time())
    get_inbox_repo().update_pinned_by(item_id, pinned, now)
    return True


def restore_item(item_id: str, actor: str = "") -> bool:
    """Restore an agent-cleared item back to new status (user override)."""
    ok = update_item_status(item_id, "new")
    if ok and actor:
        record_interaction(actor=actor, interaction_type="restore", item_id=item_id, decision="new")
    return ok


def dismiss_item(item_id: str, actor: str = "") -> bool:
    item = get_inbox_item(item_id)
    if item is None:
        return False
    now = int(time.time())
    get_inbox_repo().archive_item(item_id, now)
    _publish_event("inbox_item_updated", item_id, {"status": "archived"})
    if actor:
        record_interaction(actor=actor, interaction_type="dismiss", item_id=item_id, decision="archived")
    return True


_last_prune_time: float = 0
_PRUNE_INTERVAL = 86400


def prune_old_items(max_age_days: int = 30) -> int:
    global _last_prune_time
    now = time.time()
    if now - _last_prune_time < _PRUNE_INTERVAL:
        return 0
    _last_prune_time = now

    cutoff = int(now) - max_age_days * 86400
    count = get_inbox_repo().delete_old_resolved(cutoff)

    global _last_investigate_time
    _last_investigate_time = {k: v for k, v in _last_investigate_time.items() if v > cutoff}

    return count


_MAX_RESOURCES = 10


def _merge_resources(existing: list[dict], new: list[dict]) -> list[dict]:
    seen: set[tuple[str, str, str]] = set()
    merged: list[dict] = []
    for r in new:
        key = (r.get("kind", ""), r.get("name", ""), r.get("namespace", ""))
        if key not in seen:
            seen.add(key)
            merged.append(r)
    for r in existing:
        key = (r.get("kind", ""), r.get("name", ""), r.get("namespace", ""))
        if key not in seen:
            seen.add(key)
            merged.append(r)
    return merged[:_MAX_RESOURCES]


def _deserialize_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    for json_field in ("resources", "pinned_by", "metadata"):
        if json_field in d and isinstance(d[json_field], str):
            d[json_field] = json.loads(d[json_field])
    return d


# -- Monitor integration --


def _primary_namespace(finding: dict[str, Any]) -> str | None:
    """The namespace of the finding's primary resource, if it has one.

    Cluster-scoped findings (a node, an alert with no namespace label) have
    none, and None is the right answer for those — an inbox row should not
    invent a location for something that does not have one.
    """
    resources = finding.get("resources") or []
    if not resources:
        return None
    return resources[0].get("namespace") or None


def _finding_corr_key(finding: dict[str, Any]) -> str:
    """Build a correlation key scoped to category + namespace + primary resource."""
    category = finding.get("category", "unknown")
    resources = finding.get("resources", [])
    # _make_finding never sets a top-level "namespace" — scanners put it inside
    # resources[0] — so this was always "" and every key came out as
    # "crashloop::Pod/name". Two workloads sharing a name in different
    # namespaces therefore collided onto one inbox item, which on a cluster
    # full of operators means names like "controller-manager" are guaranteed
    # to clash. Fall back to the primary resource's namespace.
    namespace = finding.get("namespace") or (resources[0].get("namespace", "") if resources else "")
    if resources:
        r = resources[0]
        name = r.get("name", "")
        kind = r.get("kind", "")
        if kind == "Pod":
            from .monitor.confidence import _strip_pod_hash

            name = _strip_pod_hash(name)
        return f"{category}:{namespace}:{kind}/{name}"
    title = finding.get("title", "")
    if title:
        from .monitor.confidence import _stable_title

        return f"{category}:{namespace}:{_stable_title(title)}"
    return f"{category}:{namespace}"


def investigation_metadata(result: dict[str, Any], investigation_id: str) -> dict[str, Any]:
    """The inbox metadata an investigation contributes: summary, evidence, view plan.

    Shared by the inbox's own investigations and the monitor's, so an evidence
    view can be built at claim time whichever path diagnosed the finding.
    """
    meta: dict[str, Any] = {
        "investigation_id": investigation_id,
        "investigation_summary": result.get("summary", ""),
        "suspected_cause": result.get("suspected_cause", ""),
        "recommended_fix": result.get("recommended_fix", ""),
        "investigation_confidence": result.get("confidence", 0),
        "evidence": list(result.get("evidence", []) or []),
        "evidence_detail": list(result.get("evidence_detail", []) or []),
        "alternatives_considered": list(result.get("alternatives_considered", []) or []),
        # Suspected prompt injection seen in cluster data, kept out of the cause.
        "security_notes": list(result.get("security_notes", []) or []),
    }
    # "view_plan", not "viewPlan": _run_proactive_investigation reads the
    # model's camelCase viewPlan but normalises it to snake_case on the way out.
    raw_view_plan = result.get("view_plan", [])
    if isinstance(raw_view_plan, list) and raw_view_plan:
        from .view_executor import validate_view_plan

        meta["view_plan"] = validate_view_plan(raw_view_plan)
        if meta["view_plan"]:
            meta["view_plan_at"] = int(time.time())
    return meta


def attach_investigation_to_finding(finding: dict[str, Any], result: dict[str, Any], investigation_id: str) -> bool:
    """Put a monitor investigation's evidence on the finding's open inbox item.

    The monitor diagnosed findings and kept the result to itself: the inbox
    item a person claims had no evidence and no view plan, so the "view that
    shows the data behind the diagnosis" was never built for monitor-found
    problems. Returns True when an item was updated.
    """
    try:
        repo = get_inbox_repo()
        # The same lookup bridge_finding_to_inbox uses to find the item.
        row = repo.find_active_by_finding_id(finding.get("id", ""))
        corr_key = _finding_corr_key(finding)
        if row is None and corr_key:
            row = repo.find_active_by_correlation_task(corr_key)
        if not row:
            return False
        item = _deserialize_row(row)
        metadata = item.get("metadata") or {}
        metadata.update(investigation_metadata(result, investigation_id))
        repo.update_metadata(item["id"], metadata, int(time.time()))
        return True
    except Exception:
        _inbox_logger.debug("Attaching investigation to inbox item failed", exc_info=True)
        return False


def bridge_finding_to_inbox(finding: dict[str, Any]) -> str:
    """Create or update an inbox item from a monitor finding."""
    finding_id = finding.get("id", "")
    repo = get_inbox_repo()
    corr_key = _finding_corr_key(finding)

    existing = repo.find_active_by_finding_id(finding_id)

    if existing is None and corr_key:
        existing = repo.find_active_by_correlation_task(corr_key)

    if existing:
        existing_item = _deserialize_row(existing)
        merged_resources = _merge_resources(existing_item.get("resources", []), finding.get("resources", []))

        now = int(time.time())
        priority = compute_priority_score(
            severity=finding.get("severity"),
            confidence=finding.get("confidence", 0),
            noise_score=finding.get("noiseScore", 0),
            created_at=existing_item["created_at"],
            due_date=None,
            category=_item_category(finding),
        )
        # The current wording: a recurring pod condition is re-reported under
        # the replacement pod's name and restart count. Without this the item
        # kept naming the pod a fix deleted long ago.
        repo.update_resources_and_priority(
            existing_item["id"],
            merged_resources,
            priority,
            now,
            title=finding.get("title"),
            summary=finding.get("summary"),
        )
        return existing_item["id"]

    # Check for recently-resolved item with same correlation key — reopen instead of creating duplicate
    if corr_key:
        recent = repo.find_recently_resolved(corr_key)
        if recent:
            recent_item = _deserialize_row(recent)
            now = int(time.time())
            metadata = recent_item.get("metadata", {})
            metadata.pop("triaged", None)
            metadata.pop("investigation_id", None)
            # The run record belongs to the occurrence that was resolved;
            # left in place, GET /inbox/{id}/investigation would show its
            # report as this occurrence's.
            metadata.pop("investigation_run", None)
            metadata.pop("action_plan", None)
            if isinstance(finding.get("checklist"), list):
                metadata["checklist"] = [str(step) for step in finding["checklist"]]
            repo.update_triage_result(recent_item["id"], "new", metadata, finding.get("summary", ""), now)
            repo.update_resources_and_priority(
                recent_item["id"],
                _merge_resources(recent_item.get("resources", []), finding.get("resources", [])),
                compute_priority_score(
                    severity=finding.get("severity"),
                    confidence=finding.get("confidence", 0),
                    noise_score=finding.get("noiseScore", 0),
                    created_at=recent_item["created_at"],
                    due_date=None,
                    category=_item_category(finding),
                ),
                now,
                title=finding.get("title"),
            )
            return recent_item["id"]

    item = {
        "item_type": "task",
        "title": finding.get("title", "Unknown finding"),
        "summary": finding.get("summary", ""),
        "severity": finding.get("severity", "warning"),
        "confidence": finding.get("confidence", 0),
        "noise_score": finding.get("noiseScore", 0),
        # Fall back to the primary resource, exactly as _finding_corr_key does
        # and for the same reason: _make_finding never sets a top-level
        # "namespace" — every scanner puts it inside resources[0]. So this was
        # always None. Measured on the reference cluster: 0 of 31 open items
        # carried a namespace while the resource underneath plainly did, which
        # is why the inbox row's namespace badge has never once rendered and
        # four identical "TargetDown" rows sat there with nothing to tell them
        # apart.
        "namespace": finding.get("namespace") or _primary_namespace(finding),
        "resources": finding.get("resources", []),
        "correlation_key": corr_key,
        "created_by": "system:monitor",
        "finding_id": finding_id,
        # The finding's own category: investigating the item later is keyed
        # (cooldown) like the monitor's investigation of the finding.
        "metadata": {"finding_category": finding.get("category", "")},
    }
    if isinstance(finding.get("checklist"), list):
        # The fix as separate steps (cloud credentials), so the item can show
        # a checklist rather than one paragraph.
        item["metadata"]["checklist"] = [str(step) for step in finding["checklist"]]
    return create_inbox_item(item)


_last_investigate_time: dict[str, float] = {}
_INVESTIGATE_COOLDOWN = 120

import logging as _logging
import re as _re

_inbox_logger = _logging.getLogger("pulse_agent.inbox")


def agent_process_inbox() -> None:
    """Three-phase agent pipeline: triage → investigate → plan."""
    _phase_a_triage()
    _phase_b_investigate()
    _phase_c_plan()


def _phase_a_triage() -> int:
    """Triage new items: classify as investigate/dismiss/monitor and act."""
    repo = get_inbox_repo()
    rows = repo.fetch_new_for_triage()
    if not rows:
        return 0

    try:
        from .config import get_settings

        model = get_settings().agent.model
    except Exception:
        _inbox_logger.exception("Failed to get settings for triage")
        return 0

    from .agent import borrow_client

    triaged = 0
    with borrow_client() as client:
        for row in rows:
            item = _deserialize_row(row)
            if item.get("metadata", {}).get("triaged"):
                continue

            is_user_created = item["created_by"] not in ("system:monitor", "system:agent")
            resources_str = ", ".join(f"{r['kind']}/{r['name']}" for r in item.get("resources", []))
            prompt = (
                f"Triage this {item['item_type']}: {item['title']}. "
                f"{item.get('summary', '')} "
                f"Resources: {resources_str or 'none'}. "
                f"Namespace: {item.get('namespace') or 'cluster-wide'}. "
                f"Severity: {item.get('severity', 'unknown')}. "
                f"{'This was manually created by a user — default to investigate, do not dismiss.' if is_user_created else ''}"
                f"Provide: (1) a one-sentence assessment, (2) recommended action (investigate/dismiss/monitor), "
                f"(3) urgency (immediate/soon/can-wait), (4) confidence 0-1. Reply in JSON: "
                f'{{"assessment": "...", "action": "investigate|dismiss|monitor", "urgency": "immediate|soon|can-wait", "confidence": 0.8}}'
            )

            try:
                response = client.messages.create(
                    model=model, max_tokens=200, messages=[{"role": "user", "content": prompt}]
                )
                text = response.content[0].text.strip()

                match = _re.search(r"\{.*\}", text, _re.DOTALL)
                if not match:
                    continue

                triage = json.loads(match.group())
                metadata = item.get("metadata", {})
                metadata["triaged"] = True
                metadata["triage_assessment"] = triage.get("assessment", "")
                metadata["triage_action"] = triage.get("action", "monitor")
                metadata["triage_urgency"] = triage.get("urgency", "can-wait")
                metadata["triage_confidence"] = triage.get("confidence", 0.5)

                action = triage.get("action", "monitor")
                confidence = float(triage.get("confidence", 0.5))

                if action == "dismiss" and confidence >= 0.7 and not is_user_created:
                    new_status = "agent_cleared"
                    metadata["dismiss_reason"] = triage.get("assessment", "")
                else:
                    new_status = "agent_reviewing"

                now = int(time.time())
                repo.update_triage_result(
                    item["id"],
                    new_status,
                    metadata,
                    triage.get("assessment", item.get("summary", "")),
                    now,
                )
                _publish_event("inbox_item_updated", item["id"], {"status": new_status})
                triaged += 1
                _inbox_logger.info("Triaged %s → %s (%s)", item["id"], new_status, action)
            except Exception:
                _inbox_logger.exception("Triage failed for %s", item["id"])
                update_item_status(item["id"], "agent_review_failed")

    return triaged


_FINDING_SEVERITIES = frozenset(("critical", "warning", "info"))


def finding_for_item(item: dict[str, Any], monitor: Any = None) -> dict[str, Any]:
    """The finding an inbox item is investigated as (triage and requested runs alike).

    An item the monitor raised (``finding_id``) is investigated as that
    finding: its category, title and resources, from the monitor's current
    findings when it still has it, else from what the bridge recorded. That
    keeps the cooldown key the same as the monitor's own investigation of the
    finding (``_finding_key``); keyed by the item's type ("task:...") the
    shared cooldown never matched. Any other item is investigated under its
    valid ``metadata.category_hint`` (``inbox_investigation.category_hint``),
    else its generator or type. Severity is one of the known values; the rest
    is sanitized where the prompt is built.
    """
    md = item.get("metadata") or {}
    original: dict[str, Any] | None = None
    finding_id = item.get("finding_id")
    if finding_id and monitor is not None:
        for f in list(getattr(monitor, "_last_findings", {}).values()):
            if isinstance(f, dict) and f.get("id") == finding_id:
                original = f
                break
    if original is not None:
        category = original.get("category", "")
    elif finding_id:
        corr = item.get("correlation_key") or ""
        category = md.get("finding_category") or (corr.split(":", 1)[0] if ":" in corr else "") or "unknown"
    else:
        # A client's category hint (page Diagnose) counts only when it is one
        # of the known plan categories; anything else is ignored.
        from .inbox_investigation import category_hint

        category = category_hint(item) or md.get("generator", item.get("item_type", "unknown"))
    severity = item.get("severity") if item.get("severity") in _FINDING_SEVERITIES else "warning"
    return {
        "id": finding_id or item["id"],
        "title": (original or {}).get("title") or item["title"],
        "summary": item.get("summary", ""),
        "severity": severity,
        "category": str(category),
        "resources": (original or {}).get("resources") or item.get("resources", []),
        "namespace": item.get("namespace", ""),
        "confidence": item.get("confidence", 0.5),
    }


def _phase_b_investigate() -> int:
    """Investigate items the triage flagged for review using the SRE agent."""
    repo = get_inbox_repo()
    rows = repo.fetch_agent_reviewing()
    if not rows:
        return 0

    investigated = 0
    now = time.time()

    for row in rows:
        item = _deserialize_row(row)

        if now - _last_investigate_time.get(item["id"], 0) < _INVESTIGATE_COOLDOWN:
            continue

        resources = item.get("resources", [])
        if resources:
            alive = [r for r in resources if _resource_exists(r)]
            if not alive:
                _inbox_logger.info("All resources gone (404) for %s — auto-resolving", item["id"])
                ts = int(time.time())
                metadata = item.get("metadata", {})
                metadata["dismiss_reason"] = "Resource no longer exists"
                repo.resolve_item(item["id"], ts, metadata=metadata)
                _publish_event("inbox_item_resolved", item["id"], {"resolved_at": ts})
                continue
            if len(alive) < len(resources):
                _inbox_logger.info("Pruned %d dead resources from %s", len(resources) - len(alive), item["id"])
                repo.update_resources(item["id"], alive, int(time.time()))
                item["resources"] = alive

        # One run per item: skip an item a person's request is investigating
        # (POST /inbox/{id}/investigate), and let such a request see this run.
        from .inbox_investigation import persist as _persist_run
        from .inbox_investigation import release as _release_run
        from .inbox_investigation import reserve as _reserve_run

        run, created = _reserve_run(item["id"], "system:agent", "triage")
        if not created:
            continue
        run.state = "running"
        run.started_at = int(now)

        _last_investigate_time[item["id"]] = now

        finding_dict = finding_for_item(item)

        try:
            import asyncio as _asyncio

            from .monitor.investigation_pipeline import investigate

            # The investigation pipeline, as the monitor runs it: one timeout,
            # a saved report with a real id, memory and the learning gate. It
            # used to call the freeform run directly with no timeout and save
            # the raw result itself. The item is updated below, so the
            # pipeline does not attach to it as well.
            outcome = _asyncio.run(investigate(None, finding_dict, attach_to_inbox=False))
            if not outcome.completed:
                raise RuntimeError(outcome.error or "investigation failed")
            result = outcome.to_inbox_result()
            tools_offered: list[str] = []
            try:
                from .agent import TOOL_MAP as SRE_TOOL_MAP
                from .agent import WRITE_TOOLS as SRE_WRITE_TOOLS
                from .skill_loader import select_tools

                readonly_map = {n: t for n, t in SRE_TOOL_MAP.items() if n not in SRE_WRITE_TOOLS}
                inv_prompt = f"Investigate: {item['title']} in {item.get('namespace', 'cluster')}"
                _, _, tools_offered = select_tools(inv_prompt, list(readonly_map.values()), readonly_map)
            except Exception:
                logger.debug("Failed to select tools for inbox investigation", exc_info=True)

            if not result.get("summary"):
                # Finished with nothing to attach: still record the run as
                # done, or it would read as in progress until it timed out.
                run.state, run.finished_at, run.report_id = "done", int(time.time()), outcome.report_id
                _persist_run(run)
            else:
                investigation_id = outcome.report_id
                metadata = item.get("metadata", {})
                metadata.update(investigation_metadata(result, investigation_id))
                metadata["skill_used"] = "sre"
                metadata["tools_offered"] = tools_offered[:20]

                try:
                    from .dependency_graph import get_dependency_graph

                    resources = item.get("resources", [])
                    graph = get_dependency_graph()
                    if resources and graph:
                        r = resources[0]
                        affected = graph.downstream_blast_radius(
                            r.get("kind", ""), r.get("namespace", ""), r.get("name", "")
                        )
                        if affected:
                            metadata["blast_radius"] = {
                                "affected_count": len(affected),
                                "affected_resources": affected[:10],
                            }
                except Exception:
                    _inbox_logger.debug("Blast radius enrichment failed for %s", item["id"], exc_info=True)

                inv_confidence = float(result.get("confidence", 0))
                recommended_fix = result.get("recommended_fix", "")
                no_action = any(
                    phrase in recommended_fix.lower()
                    for phrase in ["no action", "no issue", "expected behavior", "working as intended", "by design"]
                )

                if inv_confidence >= 0.85 and no_action:
                    new_status = "agent_cleared"
                    metadata["dismiss_reason"] = f"Investigation found no issue: {result.get('summary', '')}"
                else:
                    new_status = "triaged"

                ts = int(time.time())
                run.state, run.finished_at, run.report_id = "done", ts, investigation_id
                metadata["investigation_run"] = run.public()
                repo.update_investigation_result(item["id"], new_status, metadata, ts)
                _publish_event("inbox_item_updated", item["id"], {"status": new_status})
                investigated += 1
                _inbox_logger.info("Investigated %s → %s (confidence: %.2f)", item["id"], new_status, inv_confidence)
        except Exception as e:
            _inbox_logger.exception("Investigation failed for %s", item["id"])
            run.state, run.finished_at, run.error = "failed", int(time.time()), str(e) or type(e).__name__
            try:
                _persist_run(run)
            except Exception:
                _inbox_logger.debug("Recording failed run for %s failed", item["id"], exc_info=True)
            update_item_status(item["id"], "agent_review_failed")
        finally:
            _release_run(item["id"])

    return investigated


def _phase_c_plan() -> int:
    """Generate step-by-step action plans for investigated items."""
    repo = get_inbox_repo()
    rows = repo.fetch_triaged_without_plan()
    if not rows:
        return 0

    try:
        from .config import get_settings

        model = get_settings().agent.model
    except Exception:
        _inbox_logger.exception("Failed to get settings for plan generation")
        return 0

    from .agent import borrow_client

    planned = 0
    with borrow_client() as client:
        for row in rows:
            item = _deserialize_row(row)
            if item.get("metadata", {}).get("action_plan"):
                continue

            investigation = item.get("metadata", {}).get("investigation_summary", "")
            cause = item.get("metadata", {}).get("suspected_cause", "")
            fix = item.get("metadata", {}).get("recommended_fix", "")
            resources_str = ", ".join(f"{r['kind']}/{r['name']}" for r in item.get("resources", []))

            if not investigation and not fix:
                continue

            prompt = (
                f"Based on this investigation of '{item['title']}':\n"
                f"- Summary: {investigation}\n"
                f"- Cause: {cause}\n"
                f"- Fix: {fix}\n"
                f"- Resources: {resources_str or 'none'}\n"
                f"- Namespace: {item.get('namespace') or 'cluster-wide'}\n\n"
                f"Generate 2-4 action steps. Reply ONLY with valid JSON, no markdown:\n"
                f'{{"steps": [{{"title": "short title", "description": "what to do", '
                f'"tool": null, "risk": "low"}}]}}'
            )

            try:
                response = client.messages.create(
                    model=model, max_tokens=1000, messages=[{"role": "user", "content": prompt}]
                )
                text = response.content[0].text.strip()

                match = _re.search(r"\{.*\}", text, _re.DOTALL)
                if not match:
                    continue

                try:
                    plan_data = json.loads(match.group())
                except json.JSONDecodeError:
                    _inbox_logger.warning("Plan JSON parse failed for %s, skipping", item["id"])
                    continue
                steps = plan_data.get("steps", [])
                if not steps:
                    continue

                for step in steps:
                    step["status"] = "pending"

                metadata = item.get("metadata", {})
                metadata["action_plan"] = steps

                now = int(time.time())
                repo.update_plan_metadata(item["id"], metadata, now)
                _publish_event("inbox_item_updated", item["id"], {"has_plan": True})
                planned += 1
                _inbox_logger.info("Generated %d-step plan for %s", len(steps), item["id"])
            except Exception:
                _inbox_logger.exception("Plan generation failed for %s", item["id"])

    return planned


def resolve_finding_inbox_item(finding_id: str, finding: dict[str, Any] | None = None) -> bool:
    """Resolve an inbox item when its linked finding resolves.

    Matches by finding_id first, then falls back to correlation_key so
    items claimed during a previous scan cycle still get resolved.
    """
    repo = get_inbox_repo()
    corr_key = _finding_corr_key(finding) if finding else ""
    # Every open item for the condition, not the first one found. An item
    # bridged under an earlier finding id and a duplicate raised for the same
    # key (a reopen racing a new bridge) both stayed open when only one row was
    # resolved, and kept counting in Needs Attention after the finding cleared.
    rows = repo.find_all_active_for_finding(finding_id, corr_key)
    if not rows:
        return False

    now = int(time.time())
    for row in rows:
        repo.resolve_item(row["id"], now)
        _publish_event("inbox_item_resolved", row["id"], {"resolved_at": now})
    return True


def reconcile_open_items(live_keys: set[str]) -> int:
    """Resolve open items whose condition the cluster is no longer reporting.

    Resolution normally rides on ``ClusterMonitor._last_findings``: a finding
    that was there last scan and is gone this scan raises a resolution event.
    But ``_last_findings`` is in-memory and starts empty in every process, so a
    condition that cleared while the agent was restarting — or at any point
    before this process existed — produces no resolution event at all. Nothing
    else ever revisits the item, and it sits in Needs Attention until
    ``expire_untouched_items`` archives it 48 hours later.

    Measured on the reference cluster: of the open items that could be checked
    against live state, **seven of seven were already resolved**. A node listed
    critical/NotReady had been Ready for six and a half hours; four Deployments
    listed "degraded (0/1)" were all 1/1. Two thirds of the queue had not been
    re-examined in over six hours. An SRE working that queue top-down
    investigates healthy infrastructure.

    The agent already seeds ``_known_episodes`` from the database on startup for
    exactly this reason — "restarting the agent is not news". Findings never got
    the same treatment.

    An empty ``live_keys`` resolves nothing. A scan that reports no findings at
    all is far more likely to be broken than a cluster that is suddenly perfect,
    and mass-resolving a queue on a bad scan is the worse failure by a distance.
    """
    if not live_keys:
        _inbox_logger.warning("Inbox reconcile skipped: the scan reported no findings at all")
        return 0

    repo = get_inbox_repo()
    now = int(time.time())
    resolved = 0
    for row in repo.fetch_open_machine_items():
        if row["correlation_key"] in live_keys:
            continue
        repo.resolve_item(row["id"], now, {"resolved_reason": "condition no longer reported"})
        _publish_event("inbox_item_resolved", row["id"], {"resolved_at": now})
        resolved += 1
        _inbox_logger.info(
            "Inbox reconcile: resolved %s (%s) — no longer reported",
            row["title"][:60],
            row["severity"],
        )
    return resolved


_PRUNABLE_KINDS = {"Pod", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"}
_prune_counter = 0


def _prune_stale_resources() -> None:
    """Remove dead Pod/Deployment resources from open inbox items (every 5th call)."""
    global _prune_counter
    _prune_counter += 1
    if _prune_counter % 5 != 0:
        return

    repo = get_inbox_repo()
    rows = repo.fetch_open_items_with_resources()
    pruned_count = 0
    resolved_count = 0
    for row in rows:
        item_resources = json.loads(row["resources"] or "[]")
        prunable = [r for r in item_resources if r.get("kind") in _PRUNABLE_KINDS]
        if not prunable:
            continue
        alive = [r for r in item_resources if r.get("kind") not in _PRUNABLE_KINDS or _resource_exists(r)]
        if len(alive) < len(item_resources):
            if not alive and prunable:
                now = int(time.time())
                repo.resolve_item(row["id"], now)
                _publish_event("inbox_item_resolved", row["id"], {"resolved_at": now, "reason": "resources_gone"})
                resolved_count += 1
            else:
                repo.update_item_resources_raw(row["id"], json.dumps(alive))
            pruned_count += len(item_resources) - len(alive)
    if pruned_count or resolved_count:
        repo.commit()
        _inbox_logger.info("Pruned %d stale resources, auto-resolved %d items", pruned_count, resolved_count)


def run_generator_cycle() -> None:
    """Run all generators, upsert items, auto-resolve cleared conditions."""
    from .inbox_generators import run_all_generators

    failed_generators: set[str] = set()
    generated = run_all_generators(failed_generators)

    generated_keys: set[str] = set()
    for item in generated:
        corr_key = item.get("correlation_key", "")
        if corr_key:
            generated_keys.add(corr_key)
        upsert_inbox_item(item)

    repo = get_inbox_repo()
    rows = repo.fetch_generator_items()
    generator_rows = [r for r in rows if _deserialize_row(r).get("metadata", {}).get("generator")]
    now = int(time.time())
    resolved_ids: list[str] = []
    for row in generator_rows:
        generator = _deserialize_row(row).get("metadata", {}).get("generator")
        if generator in failed_generators:
            # It could not look this cycle. Resolving on silence turned one
            # 403 or timeout into "condition cleared" and hid the item for 24h.
            continue
        if row["correlation_key"] and row["correlation_key"] not in generated_keys:
            # The generator ran and no longer reports the condition: resolve it,
            # whatever open status it is in (see fetch_generator_items).
            repo.auto_resolve_generator_item(row["id"], now)
            resolved_ids.append(row["id"])
    repo.commit()
    for item_id in resolved_ids:
        _publish_event("inbox_item_resolved", item_id, {"resolved_at": now, "reason": "condition cleared"})

    _prune_stale_resources()

    swept = sweep_stale_items()
    if swept:
        _inbox_logger.info("Returned %d items stuck in agent_reviewing to the queue", swept)

    expired = expire_untouched_items()
    if expired:
        _inbox_logger.info("Expired %d items nobody had touched in %dh", expired, _UNTOUCHED_EXPIRY_HOURS)

    unsnooze_expired()
    prune_old_items()

    try:
        agent_process_inbox()
    except Exception:
        _inbox_logger.exception("agent_process_inbox failed")


# -- Agent tool --

from .decorators import beta_tool
from .tool_registry import register_tool

URGENCY_MAP = {"today": 8, "this_week": 168, "this_month": 720}


@beta_tool
def create_inbox_task(
    title: str,
    detail: str = "",
    urgency: str = "this_week",
    namespace: str = "",
    resource_name: str = "",
    resource_kind: str = "",
) -> str:
    """Add a task to the ops inbox.

    Use when the user asks to track, remind, or follow up on something.
    Examples: "remind me to rotate certs", "add task: review HPA config",
    "track the CoreDNS upgrade".

    Args:
        title: Short description
        detail: Actionable guidance on what to do
        urgency: today (8h), this_week (168h), this_month (720h)
        namespace: Optional K8s namespace
        resource_name: Optional resource name
        resource_kind: Optional resource kind (Deployment, Node, etc.)
    """
    if urgency not in URGENCY_MAP:
        return f"Error: invalid urgency '{urgency}'. Use: today, this_week, this_month"

    hours = URGENCY_MAP[urgency]
    now = int(time.time())

    resources = []
    if resource_name and resource_kind:
        resources.append({"kind": resource_kind, "name": resource_name, "namespace": namespace or "default"})

    item = {
        "item_type": "task",
        "title": title,
        "summary": detail,
        "severity": "warning" if hours <= 8 else "info",
        "confidence": 1.0,
        "noise_score": 0,
        "namespace": namespace or None,
        "resources": resources,
        "created_by": "system:agent",
        "due_date": now + hours * 3600,
        "metadata": {"urgency_hours": hours, "generator": "agent"},
    }
    item_id = create_inbox_item(item)
    return f"Created inbox task: {title} (id: {item_id}, due: {urgency})"


register_tool(create_inbox_task, is_write=False)
