"""REST endpoints for the Ops Inbox."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request

logger = logging.getLogger("pulse_agent.api")

from ..inbox import (
    VALID_TRANSITIONS,
    async_get_inbox_stats,
    async_list_inbox_items,
    claim_item,
    create_inbox_item,
    dismiss_item,
    escalate_assessment,
    get_inbox_item,
    pin_item,
    record_interaction,
    snooze_item,
    unclaim_item,
    update_item_status,
)
from .auth import get_owner, get_user_token, require_admin, require_user_token, verify_token

router = APIRouter(tags=["inbox"], dependencies=[Depends(verify_token)])


@router.get("/inbox")
async def rest_list_inbox(
    type: str | None = Query(None),
    status: str | None = Query(None),
    namespace: str | None = Query(None),
    claimed_by: str | None = Query(None),
    created_by: str | None = Query(None),
    severity: str | None = Query(None),
    group_by: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    owner: str = Depends(get_owner),
):
    resolved_claimed = claimed_by
    if claimed_by == "__current_user__":
        resolved_claimed = owner
    elif claimed_by == "__unclaimed__":
        resolved_claimed = "__null__"

    resolved_created = created_by
    if created_by == "__user__":
        resolved_created = "__not_system__"

    result = await async_list_inbox_items(
        item_type=type,
        status=status,
        namespace=namespace,
        claimed_by=resolved_claimed,
        created_by=resolved_created,
        severity=severity,
        group_by=group_by,
        limit=limit,
        offset=offset,
    )
    result["current_user"] = owner
    return result


@router.get("/inbox/stats")
async def rest_inbox_stats():
    return await async_get_inbox_stats()


# Declared before /inbox/{item_id}: FastAPI matches in definition order, so a
# literal path registered after the parameterised one is unreachable — item_id
# would simply capture "mutes". /inbox/stats above is placed the same way.
@router.get("/inbox/mutes")
async def list_muted_conditions(_auth=Depends(verify_token)):
    from ..repositories.inbox_repo import get_inbox_repo

    return {"mutes": [dict(r) for r in get_inbox_repo().list_mutes()]}


# Declared before /inbox/{item_id} for the same reason as /inbox/mutes above.
@router.get("/inbox/reset/preview")
async def rest_reset_preview(actor: str = Depends(require_admin)):
    """How many items, pinned and claimed among them, and open episodes a reset would take."""
    import asyncio

    from ..inbox import reset_preview

    return await asyncio.to_thread(reset_preview)


# Declared before /inbox/{item_id} for the same reason as /inbox/mutes above.
@router.post("/inbox/reset")
async def rest_reset_inbox(actor: str = Depends(require_admin)):
    """Re-baseline the inbox: archive what is open, then rescan from now.

    Gated on a real authenticated user rather than the shared UI token. This
    clears a queue several people may be working from, and "somebody with the
    UI credential did it" is not an answer to who.

    The rescan is awaited rather than left to the next cycle. A reset that
    empties the inbox and hands back a blank page looks like data loss for
    however long the scan interval is; coming back already refilled with what
    is true now is the whole point of the button.
    """
    import asyncio

    from ..inbox import reset_inbox

    result = await asyncio.to_thread(reset_inbox, actor)

    try:
        from ..monitor import get_cluster_monitor

        monitor = await get_cluster_monitor()
        await monitor.run_scan()
        result["rescanned"] = True
    except Exception as e:
        # The reset itself succeeded and is already durable. Say the rescan
        # did not happen rather than failing the whole call and leaving the
        # caller unsure which half took effect.
        logger.error("Post-reset scan failed: %s", e)
        result["rescanned"] = False
        result["rescan_error"] = str(e)[:200]
    return result


# Declared before /inbox/{item_id} for the same reason as /inbox/mutes above.
@router.get("/inbox/by-alert")
async def rest_inbox_by_alert(request: Request, user_token: str | None = Depends(get_user_token)):
    """The Inbox item, related items and episode for one firing alert.

    Every query parameter is an alert label (``alertname`` required), e.g.
    ``/inbox/by-alert?alertname=KubePodCrashLooping&namespace=payments&pod=api-1``.
    """
    from ..alert_triage import AlertLabelsError, triage_for_alert, validate_labels

    require_user_token(user_token)
    try:
        labels = validate_labels(dict(request.query_params))
    except AlertLabelsError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    try:
        return await asyncio.to_thread(triage_for_alert, labels)
    except Exception:
        logger.exception("Inbox lookup for alert %s failed", labels.get("alertname"))
        raise HTTPException(status_code=503, detail="The Inbox could not be read") from None


@router.post("/inbox/by-alert")
async def rest_inbox_by_alerts(body: dict, user_token: str | None = Depends(get_user_token)):
    """Batch form of GET /inbox/by-alert: ``{"alerts": [{"labels": {...}}]}`` -> ``{"results": [...]}``, same order."""
    from ..alert_triage import MAX_BATCH, AlertLabelsError, triage_for_alerts, validate_labels

    require_user_token(user_token)
    alerts = body.get("alerts") if isinstance(body, dict) else None
    if not isinstance(alerts, list):
        raise HTTPException(status_code=400, detail='Body must be {"alerts": [{"labels": {...}}]}')
    if len(alerts) > MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"At most {MAX_BATCH} alerts per request")
    try:
        label_sets = [validate_labels((a or {}).get("labels") if isinstance(a, dict) else None) for a in alerts]
    except AlertLabelsError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    try:
        results = await asyncio.to_thread(triage_for_alerts, label_sets)
    except Exception:
        logger.exception("Inbox lookup for %d alerts failed", len(label_sets))
        raise HTTPException(status_code=503, detail="The Inbox could not be read") from None
    return {"results": results}


@router.get("/inbox/{item_id}")
async def rest_get_inbox_item(item_id: str):
    item = get_inbox_item(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


def _client_metadata(raw: object) -> dict:
    """Metadata a client may set on an item: not the investigation run record, which only the agent writes."""
    from ..inbox_investigation import RUN_KEY

    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k != RUN_KEY}


@router.post("/inbox", status_code=201)
async def rest_create_inbox_item(
    request: Request,
    owner: str = Depends(get_owner),
):
    body = await request.json()
    title = body.get("title")
    if not title:
        raise HTTPException(status_code=422, detail="title is required")

    item = {
        "item_type": body.get("item_type", "task"),
        "title": title,
        "summary": body.get("summary", ""),
        "severity": body.get("severity"),
        "namespace": body.get("namespace"),
        "due_date": body.get("due_date"),
        "created_by": owner,
        "resources": body.get("resources", []),
        "metadata": _client_metadata(body.get("metadata")),
    }
    item_id = create_inbox_item(item)
    return {"id": item_id, "item_type": item["item_type"], "status": "new"}


@router.patch("/inbox/{item_id}")
async def rest_update_inbox_item(item_id: str, request: Request):
    body = await request.json()
    new_status = body.get("status")
    if new_status:
        ok = update_item_status(item_id, new_status)
        if not ok:
            raise HTTPException(status_code=400, detail="Invalid status transition")
    return {"ok": True}


@router.post("/inbox/{item_id}/claim")
async def rest_claim_item(
    item_id: str,
    owner: str = Depends(get_owner),
    user_token: str | None = Depends(get_user_token),
):
    # Claiming builds the item's view by running its view-plan tools as the
    # claimant; without their token those reads would run as the service account.
    require_user_token(user_token)
    # claim_item may run tools and an LLM call to build the view; keep it off the event loop.
    ok = await asyncio.to_thread(claim_item, item_id, owner, user_token)
    if not ok:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True}


@router.delete("/inbox/{item_id}/claim")
async def rest_unclaim_item(item_id: str, owner: str = Depends(get_owner)):
    unclaim_item(item_id, actor=owner)
    return {"ok": True}


@router.post("/inbox/{item_id}/acknowledge")
async def rest_acknowledge_item(item_id: str, owner: str = Depends(get_owner)):
    ok = update_item_status(item_id, "triaged", actor=owner)
    if not ok:
        raise HTTPException(status_code=400, detail="Invalid status transition")
    return {"ok": True}


@router.post("/inbox/{item_id}/snooze")
async def rest_snooze_item(item_id: str, request: Request, owner: str = Depends(get_owner)):
    body = await request.json()
    hours = body.get("hours", 24)
    if hours not in (4, 24, 72, 168):
        raise HTTPException(status_code=400, detail="hours must be 4, 24, 72, or 168")
    ok = snooze_item(item_id, hours, actor=owner)
    if not ok:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True}


@router.post("/inbox/{item_id}/dismiss")
async def rest_dismiss_item(item_id: str, owner: str = Depends(get_owner)):
    ok = dismiss_item(item_id, actor=owner)
    if not ok:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True}


@router.post("/inbox/{item_id}/investigate", status_code=202)
async def rest_investigate_item(
    item_id: str,
    owner: str = Depends(get_owner),
    user_token: str | None = Depends(get_user_token),
):
    """Start a read-only investigation of the item, or return the one in progress.

    202 with the run's status (``queued``/``running``); 401 without a forwarded
    user token while token forwarding is on; 404 for an unknown
    item; 409 for a resolved/archived item; 429 when the budget, cost budget,
    circuit breaker, cooldown or concurrency limit refuses it, with
    ``detail.reason``/``detail.message`` and ``Retry-After`` when known.
    """
    from ..inbox_investigation import InvestigationRefusedError, ItemNotFoundError, request_investigation

    # The run reads the cluster as the requester (their forwarded token); with
    # forwarding on and no token those reads would run as the service account.
    require_user_token(user_token)
    try:
        run = await request_investigation(item_id, owner, user_token)
    except ItemNotFoundError:
        raise HTTPException(status_code=404, detail="Item not found") from None
    except InvestigationRefusedError as e:
        headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
        raise HTTPException(status_code=e.status_code, detail=e.detail(), headers=headers) from None
    # "ok"/"item_id" kept for callers of the old claim-only response.
    return {"ok": True, **run, "status": run["state"]}


@router.post("/inbox/{item_id}/resolve")
async def rest_resolve_item(item_id: str, owner: str = Depends(get_owner)):
    item = get_inbox_item(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")

    ok = update_item_status(item_id, "resolved", actor=owner)
    if not ok:
        valid_next = VALID_TRANSITIONS.get(item["item_type"], {}).get(item["status"], [])
        raise HTTPException(
            status_code=400,
            detail=f"Cannot resolve from status '{item['status']}'. Valid next: {valid_next}",
        )
    return {"ok": True}


@router.post("/inbox/{item_id}/escalate")
async def rest_escalate_item(item_id: str):
    finding_id = escalate_assessment(item_id)
    if finding_id is None:
        raise HTTPException(status_code=400, detail="Item is not an assessment or not found")
    return {"ok": True, "finding_id": finding_id}


@router.post("/inbox/{item_id}/restore")
async def rest_restore_item(item_id: str, owner: str = Depends(get_owner)):
    from ..inbox import restore_item

    ok = restore_item(item_id, actor=owner)
    if not ok:
        raise HTTPException(status_code=400, detail="Item is not agent_cleared or not found")
    return {"ok": True}


@router.post("/inbox/{item_id}/step")
async def rest_record_step(item_id: str, request: Request, owner: str = Depends(get_owner)):
    body = await request.json()
    action = body.get("action", "")
    if action not in ("execute", "skip"):
        raise HTTPException(status_code=400, detail="action must be 'execute' or 'skip'")
    await asyncio.to_thread(
        record_interaction,
        actor=owner,
        interaction_type=f"{action}_step",
        item_id=item_id,
        metadata={"step_index": body.get("step_index", 0), "step_title": body.get("step_title", "")},
    )
    return {"ok": True}


@router.get("/inbox/{item_id}/investigation")
def rest_get_investigation(item_id: str):
    """The item's investigation report and the state of its latest run.

    ``state`` is ``queued``/``running``/``done``/``failed``; ``run`` is the
    latest run (``error`` says why it failed) or null for a report no run
    record covers. Before a run has a report the body is ``{item_id, state,
    run, error}``. The report fields are unchanged from before, so a reader
    that only knows the report still works; 404 only when there is neither a
    report nor a run.
    """
    from ..inbox_investigation import run_status

    item = get_inbox_item(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    run = run_status(item)
    # The report linked to the item, else the failed report of the latest run.
    # A finished run's report is linked as investigation_id; a done run whose
    # report is not linked is not this occurrence's, so it is not shown.
    inv_id = (item.get("metadata") or {}).get("investigation_id")
    if not inv_id and run is not None and run.get("state") == "failed":
        inv_id = run.get("report_id")
    if not inv_id:
        if run is None:
            raise HTTPException(status_code=404, detail="No investigation linked")
        return {"item_id": item_id, "state": run["state"], "run": run, "error": run.get("error")}
    from ..db import get_database as _get_db

    db = _get_db()
    row = db.fetchone("SELECT * FROM investigations WHERE id = ?", (inv_id,))
    if row is None:
        if run is None:
            raise HTTPException(status_code=404, detail="Investigation not found")
        return {"item_id": item_id, "state": run["state"], "run": run, "error": run.get("error")}
    result = dict(row)
    if run is not None:
        result["state"] = run["state"]
    else:
        result["state"] = "done" if result.get("status") == "completed" else "failed"
    result["run"] = run
    for field in ("resources", "evidence", "alternatives_considered", "evidence_detail"):
        if field in result and isinstance(result[field], str):
            import json as _json

            try:
                result[field] = _json.loads(result[field])
            except (ValueError, TypeError):
                logger.debug("Failed to parse JSON field '%s' in investigation result", field)
    # Kept on the item, not the investigations row: suspected prompt injection
    # seen in cluster data. Returned with the report so it is shown beside it.
    notes = (item.get("metadata") or {}).get("security_notes")
    result["security_notes"] = [str(n) for n in notes] if isinstance(notes, list) else []
    return result


@router.post("/inbox/{item_id}/pin")
async def rest_pin_item(item_id: str, owner: str = Depends(get_owner)):
    ok = pin_item(item_id, owner)
    if not ok:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True}


@router.post("/inbox/mute")
async def mute_condition(body: dict, owner: str = Depends(get_owner)):
    """Silence a correlation key so its items stop being raised.

    Takes a correlation_key rather than an item id on purpose: muting one item
    would be pointless, because the next scan simply raises another for the same
    condition. The key is what recurs.
    """
    from ..inbox import mute_correlation_key

    key = (body.get("correlation_key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="correlation_key is required")
    reason = (body.get("reason") or "").strip()
    if not reason:
        raise HTTPException(
            status_code=400, detail="reason is required — a mute with no reason becomes permanent by accident"
        )

    hours = body.get("hours")
    mute_correlation_key(key, muted_by=owner, reason=reason, hours=float(hours) if hours else None)
    return {"correlation_key": key, "muted": True, "hours": hours, "muted_by": owner}


@router.delete("/inbox/mute/{correlation_key:path}")
async def unmute_condition(correlation_key: str, _owner: str = Depends(get_owner)):
    from ..inbox import unmute_correlation_key

    unmute_correlation_key(correlation_key)
    return {"correlation_key": correlation_key, "muted": False}


@router.post("/inbox/{item_id}/runbook")
async def create_runbook_from_item(item_id: str, actor: str = Depends(require_admin)):
    """Turn an investigated item into a draft runbook skill.

    The closure path for chronic work: recurrence badges say "this keeps
    happening", and this is the act that follows — the item's investigation
    (cause, evidence, plan tools) is folded into the skill lifecycle, where
    the first case for a category creates a skill and later cases refine it.
    The draft lands unreviewed, so it enters the same human approval gate as
    every other agent-authored skill; it changes nothing until a person reads
    it in Toolbox → Skills and approves it. Admin-gated for the same reason
    skill mutation is: this authors agent behaviour.
    """
    from ..inbox import _item_category, get_inbox_item
    from ..skill_lifecycle import learn_from_verified
    from ..trajectory import LearningCandidate

    item = get_inbox_item(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")

    md = item.get("metadata") or {}
    summary = str(md.get("investigation_summary") or "")
    cause = str(md.get("suspected_cause") or "")
    if not summary and not cause:
        raise HTTPException(
            status_code=409,
            detail="Nothing to generalise yet — this item has no investigation. Run Investigate first.",
        )

    plan = md.get("action_plan") or []
    tools = [str(s.get("tool")) for s in plan if isinstance(s, dict) and s.get("tool")]

    candidate = LearningCandidate(
        key=f"manual:{item_id}",
        category=_item_category(item) or item.get("item_type", "task"),
        title=str(item.get("title", "")),
        root_cause=cause or str(item.get("title", "")),
        summary=summary,
        confidence=float(md.get("investigation_confidence") or 0.7),
        evidence=[e if isinstance(e, dict) else {"observation": str(e)} for e in (md.get("evidence") or [])],
        tools_called=tools,
    )
    path = learn_from_verified(candidate)
    if not path:
        raise HTTPException(status_code=500, detail="Runbook draft could not be written")

    skill_name = path.rsplit("/", 2)[-2] if "/" in path else path
    logger.info("Runbook skill '%s' drafted from inbox item %s by '%s'", skill_name, item_id, actor)
    return {"skill": skill_name, "path": path, "reviewed": False}


# -- Incident log and postmortem (sre_agent/incident.py) ---------------------


async def _incident_call(fn, *args):
    from ..incident import IncidentError

    try:
        return await asyncio.to_thread(fn, *args)
    except IncidentError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from None


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="Body must be JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Body must be a JSON object")
    return body


@router.get("/inbox/{item_id}/activity")
async def rest_item_activity(item_id: str):
    """The item's log: opened, status changes, notes, outside actions, assignment, postmortem."""
    from ..incident import activity

    return {"entries": await _incident_call(activity, item_id)}


@router.post("/inbox/{item_id}/notes", status_code=201)
async def rest_add_note(item_id: str, request: Request, owner: str = Depends(get_owner)):
    """Add a note, or record a command run outside Pulse (``kind: external_action``)."""
    from ..incident import add_note

    body = await _json_body(request)
    return await _incident_call(add_note, item_id, owner, body.get("text"), body.get("kind", "note"))


@router.post("/inbox/{item_id}/assign")
async def rest_assign_item(item_id: str, request: Request, owner: str = Depends(get_owner)):
    """Make a user or ``group:<name>`` the owner. Records who did it; notifies nobody."""
    from ..incident import assign

    body = await _json_body(request)
    return await _incident_call(assign, item_id, owner, body.get("assignee"))


@router.get("/inbox/{item_id}/postmortem")
async def rest_get_postmortem(item_id: str):
    """A draft assembled from the item, its investigation and its log, and the published postmortem if any."""
    from ..incident import get_postmortem

    return await _incident_call(get_postmortem, item_id)


@router.post("/inbox/{item_id}/postmortem")
async def rest_publish_postmortem(item_id: str, request: Request, owner: str = Depends(get_owner)):
    """Publish (or republish) the postmortem, create its follow-ups as linked tasks, optionally resolve."""
    from ..incident import publish_postmortem

    body = await _json_body(request)
    return await _incident_call(
        publish_postmortem, item_id, owner, body.get("text"), body.get("follow_ups"), bool(body.get("resolve"))
    )
