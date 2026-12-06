"""Fix history REST endpoints."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from ..monitor import (
    execute_rollback,
    get_action_detail,
    get_fix_history,
)
from .auth import get_user_token, require_admin, require_user_token, verify_token

logger = logging.getLogger("pulse_agent.api")

router = APIRouter(tags=["fix-history"])


def get_fix_history_summary(days: int = 7) -> dict:
    """Aggregate fix history statistics for the last N days."""
    from ..repositories import get_monitor_repo

    try:
        repo = get_monitor_repo()

        # Get all actions within the time window using SQL interval
        actions = repo.fetch_actions_for_summary(days)

        # Single-pass aggregation
        total_actions = len(actions)
        completed = 0
        failed = 0
        rolled_back = 0
        durations: list[int] = []
        resolved = 0
        still_failing = 0
        unverifiable = 0
        improved = 0
        recurred = 0
        categories: dict[str, dict[str, Any]] = {}

        for action in actions:
            status = action["status"]
            if status == "completed":
                completed += 1
                if action["duration_ms"]:
                    durations.append(action["duration_ms"])
            elif status == "failed":
                failed += 1
            elif status == "rolled_back":
                rolled_back += 1

            cat = action["category"] or "unknown"
            if cat not in categories:
                categories[cat] = {
                    "category": cat,
                    "count": 0,
                    # Fixes verification confirmed held. It used to count
                    # every "completed" action, and completed only means the
                    # write was accepted: one cluster showed 143/143 "fixed"
                    # for pod deletions that could never fix a bad image.
                    "success_count": 0,
                    # Fixes applied (the write went through), held or not.
                    "applied_count": 0,
                    "auto_fixed": 0,
                    "confirmation_required": 0,
                }
            categories[cat]["count"] += 1
            if status == "completed":
                categories[cat]["applied_count"] += 1
                categories[cat]["auto_fixed"] += 1

            vs = action.get("verification_status")
            if vs == "verified":
                resolved += 1
                categories[cat]["success_count"] += 1
            elif vs == "still_failing":
                still_failing += 1
            elif vs == "improved":
                improved += 1
            elif vs == "unverifiable":
                unverifiable += 1
            elif vs == "verified_then_recurred":
                # Verified, then the condition came back inside the
                # recurrence window: it did not hold. It used to fall
                # through to "pending", and the UI's "did not hold" figure
                # read a "recurred" key the summary never sent.
                recurred += 1

        # Success is a fix that verification saw hold, not a write that went
        # through; "applied_rate" keeps the latter for whoever wants it.
        success_rate = resolved / total_actions if total_actions > 0 else 0.0
        applied_rate = completed / total_actions if total_actions > 0 else 0.0
        rollback_rate = rolled_back / total_actions if total_actions > 0 else 0.0
        avg_resolution_ms = int(sum(durations) / len(durations)) if durations else 0
        by_category = sorted(categories.values(), key=lambda x: x["count"], reverse=True)

        verification = {
            "resolved": resolved,
            "still_failing": still_failing,
            "improved": improved,
            # Distinct from pending: the health check ran and could not get a
            # clear reading. Folding these into "pending" would read as "not
            # checked yet" and quietly inflate confidence in the fix record.
            "unverifiable": unverifiable,
            "recurred": recurred,
            "pending": total_actions - resolved - still_failing - improved - unverifiable - recurred,
            "resolution_rate": round(resolved / total_actions, 2) if total_actions > 0 else 0.0,
        }

        # Calculate trend (current week vs previous week) using SQL intervals
        current_week_count_row = repo.fetch_current_week_action_count()
        current_week_count = current_week_count_row["cnt"] if current_week_count_row else 0

        previous_week_count_row = repo.fetch_previous_week_action_count()
        previous_week_count = previous_week_count_row["cnt"] if previous_week_count_row else 0

        trend = {
            "current_week": current_week_count,
            "previous_week": previous_week_count,
            "delta": current_week_count - previous_week_count,
        }

        return {
            "total_actions": total_actions,
            "completed": completed,
            "failed": failed,
            "rolled_back": rolled_back,
            "success_rate": round(success_rate, 2),
            "applied_rate": round(applied_rate, 2),
            "rollback_rate": round(rollback_rate, 2),
            "avg_resolution_ms": avg_resolution_ms,
            "by_category": by_category,
            "trend": trend,
            "verification": verification,
        }
    except Exception as e:
        logger.debug("Failed to get fix history summary: %s", e)
        return {
            "total_actions": 0,
            "completed": 0,
            "failed": 0,
            "rolled_back": 0,
            "success_rate": 0.0,
            "rollback_rate": 0.0,
            "avg_resolution_ms": 0,
            "by_category": [],
            "trend": {"current_week": 0, "previous_week": 0, "delta": 0},
            "verification": {
                "resolved": 0,
                "still_failing": 0,
                "improved": 0,
                "unverifiable": 0,
                "recurred": 0,
                "pending": 0,
                "resolution_rate": 0.0,
            },
        }


@router.get("/fix-history")
async def rest_fix_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    category: str | None = Query(None),
    since: int | None = Query(None),
    search: str | None = Query(None),
    verification: str | None = Query(None, pattern="^(held|not_held)$"),
    finding_id: str | None = Query(None, max_length=256),
    _auth=Depends(verify_token),
):
    """Paginated fix history (Protocol v2). Requires token auth."""
    filters: dict[str, str | int] = {}
    if status:
        filters["status"] = status
    if category:
        filters["category"] = category
    if since:
        filters["since"] = since
    if search:
        filters["search"] = search
    if verification:
        filters["verification"] = verification
    if finding_id:
        filters["finding_id"] = finding_id
    return await asyncio.to_thread(get_fix_history, page=page, page_size=page_size, filters=filters or None)


@router.get("/fix-history/summary")
async def rest_fix_history_summary(
    days: int = Query(7, ge=1, le=90),
    _auth=Depends(verify_token),
):
    """Aggregated fix history statistics for the last N days. Requires token auth."""
    return await asyncio.to_thread(get_fix_history_summary, days)


@router.get("/fix-history/resolutions")
async def rest_fix_history_resolutions(
    days: int = 7,
    limit: int = 50,
    _auth=Depends(verify_token),
):
    """Recent resolution outcomes — what was fixed, how, and whether it worked."""
    try:
        from ..repositories import get_monitor_repo

        rows = get_monitor_repo().fetch_resolutions(days, limit)

        resolutions = []
        for r in rows:
            time_to_verify_ms = None
            if r.get("verification_timestamp") and r.get("timestamp"):
                time_to_verify_ms = int(r["verification_timestamp"]) - int(r["timestamp"])

            resolutions.append(
                {
                    "id": r["id"],
                    "findingId": r.get("finding_id", ""),
                    "category": r.get("category", ""),
                    "tool": r.get("tool", ""),
                    "status": r.get("status", ""),
                    "reasoning": r.get("reasoning", ""),
                    "outcome": r.get("verification_status", ""),
                    "evidence": r.get("verification_evidence", ""),
                    "timestamp": r.get("timestamp"),
                    "verifiedAt": r.get("verification_timestamp"),
                    "durationMs": r.get("duration_ms"),
                    "timeToVerifyMs": time_to_verify_ms,
                }
            )

        return {"resolutions": resolutions, "total": len(resolutions)}
    except Exception as e:
        logger.debug("Failed to get resolutions: %s", e)
        return {"resolutions": [], "total": 0}


@router.get("/fix-history/{action_id}")
async def rest_action_detail(action_id: str, _auth=Depends(verify_token)):
    """Single action detail with before/after state (Protocol v2). Requires token auth."""
    result = await asyncio.to_thread(get_action_detail, action_id)
    if result is None:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=404, content={"error": "Action not found"})
    return result


@router.post("/fix-history/{action_id}/approve")
async def approve_action(action_id: str, approver: str = Depends(require_admin)):
    """Run a fix that was proposed while nobody was connected to approve it.

    Gated on a real authenticated user rather than the shared UI token: this
    changes a live cluster, and "somebody holding the UI credential" is not an
    answer to who authorised it.

    The plan is re-derived from the finding as it stands now rather than
    replayed from the proposal. An image tag, a resource limit or an owning
    Deployment may all have moved since; executing a stale plan against a
    changed cluster is a worse outcome than refusing, so a proposal whose
    condition has cleared is declined rather than run.
    """
    import asyncio

    from ..monitor.approvals import ApprovalError, approve_fix

    try:
        return await asyncio.to_thread(approve_fix, action_id, approver)
    except ApprovalError as e:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=e.status_code, content={"error": e.reason})


@router.post("/fix-history/{action_id}/reject")
async def reject_action(action_id: str, request: Request, rejecter: str = Depends(require_admin)):
    """Decline a proposed fix, with a reason.

    Same authority as approving: answering a proposal either way is a decision
    about a live cluster, recorded against a person. The rejection is filed
    with fix learning, noted on the finding's inbox item (which stays open) and
    announced to every connected UI.
    """
    from fastapi.responses import JSONResponse

    from ..monitor.approvals import ApprovalError, reject_fix

    try:
        body = await request.json()
    except Exception:
        body = None
    reason = body.get("reason") if isinstance(body, dict) else None
    if not isinstance(reason, str) or not reason.strip():
        return JSONResponse(status_code=400, content={"error": "Body must include a non-empty 'reason' string"})

    try:
        return await asyncio.to_thread(reject_fix, action_id, rejecter, reason)
    except ApprovalError as e:
        return JSONResponse(status_code=e.status_code, content={"error": e.reason})


@router.post("/fix-history/{action_id}/rollback")
async def rollback_action(
    action_id: str,
    approver: str = Depends(require_admin),
    user_token: str | None = Depends(get_user_token),
):
    """Rollback as an authenticated administrator using their Kubernetes permissions."""
    from ..k8s_client import user_token_context

    require_user_token(user_token, "User access token required for rollback")

    def run_rollback():
        with user_token_context(user_token):
            return execute_rollback(action_id)

    logger.info("Rollback of action %s requested by %s", action_id, approver)
    result = await asyncio.to_thread(run_rollback)
    if "error" in result:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=400, content=result)
    return result
