"""Memory system REST endpoints."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from .auth import get_owner, require_admin, verify_token

logger = logging.getLogger("pulse_agent.api")

router = APIRouter()


@router.get("/memory/export")
async def export_memory(_auth=Depends(verify_token)):
    """Export learned runbooks and patterns for cross-pod sharing."""
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        return {"runbooks": [], "patterns": []}
    return {
        "runbooks": manager.store.export_runbooks(),
        "patterns": manager.store.export_patterns(),
    }


@router.post("/memory/import")
async def import_memory(body: dict, _admin: str = Depends(require_admin)):
    """Import runbooks and patterns from another pod's export.

    Imported runbooks are injected into later prompts, so this rewrites what
    the agent does — an administrator action, not a shared-token one.
    """
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        # A 200 with zeros read as "imported nothing" rather than "memory is off".
        raise HTTPException(status_code=503, detail="Memory system not enabled")
    runbooks = body.get("runbooks", [])
    patterns = body.get("patterns", [])
    imported_rb = manager.store.import_runbooks(runbooks) if runbooks else 0
    imported_pat = manager.store.import_patterns(patterns) if patterns else 0
    return {"imported_runbooks": imported_rb, "imported_patterns": imported_pat}


@router.get("/memory/stats")
async def memory_stats(_auth=Depends(verify_token)):
    """Memory system stats: incident count, runbook count, pattern count, top metrics."""
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        return {"enabled": False, "incidents": 0, "runbooks": 0, "patterns": 0, "metrics": {}}
    return {
        "enabled": True,
        "incidents": manager.store.get_incident_count(),
        "runbooks": len(manager.store.list_runbooks()),
        "patterns": len(manager.store.list_patterns()),
        "metrics": manager.store.get_metrics_summary(),
    }


@router.get("/memory/runbooks")
async def memory_runbooks(limit: int = Query(20, ge=1, le=100), _auth=Depends(verify_token)):
    """List learned runbooks sorted by success rate."""
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        # "enabled": the UI can say memory is off instead of "nothing learned yet".
        return {"runbooks": [], "enabled": False}
    runbooks = manager.store.list_runbooks()[:limit]
    for rb in runbooks:
        # Normalize trigger_keywords from space-separated string to array
        kw = rb.get("trigger_keywords", "")
        if isinstance(kw, str):
            rb["trigger_keywords"] = kw.split() if kw else []
        # Normalize tool_sequence from JSON string to array of tool name strings
        ts = rb.get("tool_sequence", "[]")
        if isinstance(ts, str):
            try:
                parsed = json.loads(ts)
                rb["tool_sequence"] = [t["name"] if isinstance(t, dict) else str(t) for t in parsed]
            except (json.JSONDecodeError, TypeError):
                rb["tool_sequence"] = []
        elif isinstance(ts, list):
            rb["tool_sequence"] = [t["name"] if isinstance(t, dict) else str(t) for t in ts]
    return {"runbooks": runbooks, "enabled": True}


@router.get("/memory/incidents")
def memory_incidents(
    search: str = Query("", max_length=200),
    limit: int = Query(10, ge=1, le=50),
    viewer: str = Depends(get_owner),
):
    """Past incidents by query similarity: shared ones and the caller's own chats."""
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        # "enabled": the UI can say memory is off instead of "nothing learned yet".
        return {"incidents": [], "enabled": False}
    if search:
        incidents = manager.store.search_incidents(search, limit=limit, viewer=viewer)
    else:
        # No search query -- return most recent incidents
        rows = manager.store.db.fetchall(
            "SELECT * FROM incidents WHERE owner IN ('', ?) ORDER BY timestamp DESC LIMIT ?", (viewer, limit)
        )
        incidents = [dict(r) for r in rows] if rows else []
    return {"incidents": incidents, "enabled": True}


@router.get("/memory/patterns")
async def memory_patterns(_auth=Depends(verify_token)):
    """List detected recurring patterns."""
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        # "enabled": the UI can say memory is off instead of "nothing learned yet".
        return {"patterns": [], "enabled": False}
    patterns = manager.store.list_patterns()
    # Convert keywords from space-separated string to array for frontend
    for p in patterns:
        kw = p.get("keywords", "")
        p["keywords"] = kw.split() if isinstance(kw, str) else kw
    return {"patterns": patterns, "enabled": True}


@router.get("/memory/summary")
def memory_summary(_auth=Depends(verify_token)):
    """Get summary stats for the agent intelligence page."""
    from ..memory import get_manager

    manager = get_manager()
    if not manager:
        return {"incidents_count": 0, "runbooks_count": 0, "patterns_count": 0, "avg_score": 0, "top_namespaces": []}

    db = manager.store.db
    incidents_row = db.fetchone("SELECT COUNT(*) as cnt, COALESCE(AVG(score), 0) as avg FROM incidents")
    runbooks_row = db.fetchone("SELECT COUNT(*) as cnt FROM runbooks")
    patterns_row = db.fetchone("SELECT COUNT(*) as cnt FROM patterns")
    ns_rows = db.fetchall(
        "SELECT namespace, COUNT(*) as cnt FROM incidents WHERE namespace != '' GROUP BY namespace ORDER BY cnt DESC LIMIT 5"
    )

    # Get eval accuracy if available
    eval_accuracy = 0.0
    try:
        from ..harness import score_eval_prompts

        # Only import eval prompts if available (won't be in production)
        try:
            from tests.eval_prompts import EVAL_PROMPTS

            result = score_eval_prompts(EVAL_PROMPTS)
            eval_accuracy = result["accuracy"]
        except ImportError:
            logger.debug("Eval prompts not available (expected in production)")
    except Exception:
        logger.debug("Failed to compute memory stats", exc_info=True)

    return {
        "incidents_count": incidents_row["cnt"] if incidents_row else 0,
        "avg_score": round(float(incidents_row["avg"] if incidents_row else 0), 1),
        "runbooks_count": runbooks_row["cnt"] if runbooks_row else 0,
        "patterns_count": patterns_row["cnt"] if patterns_row else 0,
        "eval_accuracy": round(eval_accuracy, 3),
        "top_namespaces": [r["namespace"] for r in (ns_rows or [])],
    }


@router.get("/memory/environment")
async def list_environment_facts(scope: str = Query(default=""), _auth=Depends(verify_token)):
    """Facts Pulse holds about this cluster — ownership, retention, conventions."""
    from ..memory.environment import get_cluster_memory

    facts = get_cluster_memory().get_facts(scope)
    return {
        "facts": [
            {
                "scope": f.scope,
                "key": f.key,
                "value": f.value,
                "source": f.source,
                "confidence": f.confidence,
                "updatedAt": f.updated_at,
            }
            for f in facts
        ]
    }


@router.post("/memory/environment")
async def record_environment_fact(payload: dict, admin: str = Depends(require_admin)):
    """Record or correct a fact. Operators can fix what the agent believes."""
    from ..memory.environment import CLUSTER_SCOPE, get_cluster_memory

    key = str(payload.get("key", "")).strip()
    value = str(payload.get("value", "")).strip()
    if not key or not value:
        raise HTTPException(status_code=400, detail="key and value are required")

    ok = get_cluster_memory().remember_fact(
        key,
        value,
        scope=str(payload.get("scope") or CLUSTER_SCOPE),
        # Attribute the fact to the person who stated it, not to a label the
        # caller chose.
        source=f"operator:{admin}",
        confidence=float(payload.get("confidence") or 0.9),
    )
    if not ok:
        # It was a 200 {"ok": false}, which the UI showed as saved.
        raise HTTPException(status_code=500, detail="The fact could not be saved")
    return {"ok": True}


@router.delete("/memory/environment/{scope}/{key}")
async def forget_environment_fact(scope: str, key: str, _admin: str = Depends(require_admin)):
    """Drop a fact that has stopped being true."""
    from ..memory.environment import get_cluster_memory

    if not get_cluster_memory().forget_fact(key, scope):
        raise HTTPException(status_code=404, detail=f"No fact '{key}' in scope '{scope}'")
    return {"ok": True}


@router.get("/memory/baselines")
async def list_baselines(
    namespace: str = Query(default=""),
    workload: str = Query(default=""),
    _auth=Depends(verify_token),
):
    """Learned norms per workload, with whether each is backed by enough samples."""
    from ..memory.environment import get_cluster_memory

    if not namespace:
        return {"baselines": []}

    rows = get_cluster_memory().list_baselines(namespace, workload)
    return {
        "baselines": [
            {
                "namespace": b.namespace,
                "workload": b.workload,
                "metric": b.metric,
                "p50": b.p50,
                "p95": b.p95,
                "sampleCount": b.sample_count,
                "windowHours": b.window_hours,
                "reliable": b.is_reliable,
                "updatedAt": b.updated_at,
            }
            for b in rows
        ]
    }


@router.get("/memory/learning")
async def learning_gate_stats(_auth=Depends(verify_token)):
    """How the verified-trajectory gate is behaving.

    `pending` are diagnoses waiting on a fix outcome; `promoted` became skills
    because the fix was confirmed; `discarded` were dropped because it was not.
    """
    from ..trajectory import get_learner

    return get_learner().stats()


_FORGET_KINDS = {"runbooks": "runbooks", "patterns": "patterns", "incidents": "incidents"}


@router.delete("/memory/{kind}/{row_id}")
async def forget_memory_row(kind: str, row_id: int, _admin: str = Depends(require_admin)):
    """Forget one learned runbook, pattern or incident that taught the wrong lesson."""
    from ..memory import get_manager

    table = _FORGET_KINDS.get(kind)
    if table is None:
        raise HTTPException(status_code=404, detail=f"Unknown memory kind: {kind}")
    manager = get_manager()
    if not manager:
        raise HTTPException(status_code=503, detail="Memory system not enabled")
    if not manager.store.forget(table, row_id):
        raise HTTPException(status_code=404, detail=f"No {kind[:-1]} with id {row_id}")
    logger.info("Forgot memory %s id=%s", table, row_id)
    return {"ok": True}
