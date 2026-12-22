"""ClusterMonitor — singleton that owns the scan loop and broadcasts to all subscribers.

Multiple /ws/monitor WebSocket clients share a single ClusterMonitor instance
instead of each running their own scan loop. This eliminates duplicate K8s API
calls, Claude API calls, and memory usage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from ..config import get_settings
from ..errors import ToolError
from ..k8s_client import get_core_client
from ..repositories.monitor_repo import get_monitor_repo
from . import fix_breaker
from .actions import mark_finding_actions_resolved, save_action
from .approvals import expire_orphaned_proposals
from .autofix import is_autofix_paused
from .confidence import _estimate_auto_fix_confidence, _estimate_finding_confidence, _finding_key
from .findings import _make_action_report, _ts
from .registry import SEVERITY_CRITICAL
from .scanners import get_all_scanner_instances

try:
    from ..observability import (
        ACTIVE_FINDINGS,
        AUTOFIX_TOTAL,
        INVESTIGATION_BUDGET_MAX,
        SCAN_DURATION_SECONDS,
        SCANNER_RUNS_TOTAL,
    )

    _METRICS_AVAILABLE = True
except ImportError:
    _METRICS_AVAILABLE = False
from .scanner_health import get_failure as get_reported_failure
from .scanner_health import reset as reset_reported_failures
from .scanner_health import scanning
from .webhook import _send_webhook, notify_episode_opened, notify_fix_proposed

if TYPE_CHECKING:
    from .session import MonitorClient

logger = logging.getLogger("pulse_agent.monitor")


# After a person rejects a fix for a condition, the same fix is not proposed
# for that condition again for this long.
REJECTION_COOLDOWN_S = 24 * 3600


def _proposal_outcome(timed_out: bool, timeout_s: int) -> tuple[str, str]:
    """Status and error for a proposal no one approved.

    A timeout and a rejection are different facts and must not be recorded as
    the same one: a human who declines a fix is a signal about the proposal;
    nobody answering is a signal about the operator's day. "expired" already
    exists as the status for proposals nobody acted on; filing an unanswered
    proposal under "failed" would count the agent's own idea as having gone
    wrong when it never ran.

    Module-level and pure so the tests exercise the real decision instead of
    a hand-copied mirror of it.
    """
    if timed_out:
        return "expired", f"No response within {timeout_s}s — the fix was never attempted"
    return "failed", "Rejected by user"


def _resolve_finding_inbox(finding_id: str, finding: dict | None = None) -> None:
    """Resolve inbox items linked to a resolved finding."""
    try:
        from ..inbox import resolve_finding_inbox_item

        resolve_finding_inbox_item(finding_id, finding)
    except Exception:
        logger.debug("Failed to resolve inbox item for finding %s", finding_id, exc_info=True)


def _announced_before(findings: list[dict]) -> set[str]:
    """Ids of findings whose condition already has an open inbox item.

    The inbox item outlives the process; the monitor's memory of what it
    announced does not. An open item means someone already got the page.
    """
    announced: set[str] = set()
    try:
        from ..inbox import _finding_corr_key
        from ..repositories.inbox_repo import get_inbox_repo

        repo = get_inbox_repo()
        for f in findings:
            key = _finding_corr_key(f)
            if key and repo.find_active_by_correlation_task(key):
                announced.add(f.get("id", ""))
    except Exception:
        # Unknown is not "already announced": page rather than stay silent.
        logger.debug("Could not check for already-announced findings", exc_info=True)
    return announced


def _close_episode_for(finding: dict) -> None:
    """Close the episode this finding heads, if it heads one."""
    try:
        from ..inbox import _finding_corr_key
        from .episodes import close_for_correlation

        key = _finding_corr_key(finding)
        if key:
            close_for_correlation(key)
    except Exception:
        logger.debug("Could not close episode for finding", exc_info=True)


class ClusterMonitor:
    """Singleton that owns the scan loop and investigation pipeline.

    Subscribers (MonitorClient instances) are notified of all events via broadcast().
    Per-client filtering (e.g. disabled scanners) is handled by each MonitorClient.on_event().
    """

    _MAX_FINDINGS = 500

    # Declared here rather than only in __init__ because _correlate_episodes is
    # defined above it and writes them. mypy resolves an attribute from its
    # first *textual* assignment, so without these it infers the type from
    # inside that method and then rejects __init__'s annotation as a
    # redefinition — 17 errors, none of them about anything real.
    _known_episodes: set[str]
    _episodes_seeded: bool
    _inbox_reconciled: bool

    def _correlate_episodes(self, findings: list[dict]) -> list[tuple[str, dict]]:
        """Open episodes for cause-capable findings and attach what they explain.

        Called with every finding currently standing, so a cause found three
        cycles ago can still absorb a symptom that only appeared this cycle.

        Returns the episodes opened for the first time this cycle, paired with
        their cause, so the caller can notify about them. Newly-opened is
        distinguished from touched-again by the ids seen on previous cycles:
        an episode announces itself once, not on every scan for as long as it
        stays open.
        """
        from ..inbox import _finding_corr_key
        from .episodes import attach_symptoms, open_or_touch, symptom_keys_by_episode
        from .layers import layer_for_finding

        first_seen = {}
        for f in findings:
            key = _finding_corr_key(f)
            if key:
                first_seen[key] = self._first_seen.get(_finding_key(f), int(time.time()))

        # Deepest cause first, and among equals the one that started earliest.
        # Order decides ownership: a symptom belongs to the first episode that
        # claims it, and the answer to "what explains this TargetDown" should
        # be the control plane underneath it, not the operator that is itself
        # a symptom of the same thing.
        def _depth(f: dict) -> tuple[int, int]:
            return (layer_for_finding(f), int(f.get("startedAt") or first_seen.get(_finding_corr_key(f), 0) or 0))

        if not self._episodes_seeded:
            # Whatever is already open was announced by whoever was running
            # before this process. Restarting the agent is not news.
            try:
                from .episodes import list_open

                self._known_episodes.update(e["id"] for e in list_open())
            except Exception:
                logger.debug("Could not seed known episodes", exc_info=True)
            self._episodes_seeded = True

        # Before opening anything, retire what nobody is re-detecting. Doing it
        # here rather than on a timer keeps it on the same clock as the touches
        # it is judging: an episode is stale relative to scans, not to wall time.
        try:
            from .episodes import close_stale

            retired = close_stale()
            if retired:
                logger.info("Closed %d episode(s) whose cause is no longer reported", retired)
        except Exception:
            logger.exception("Stale episode sweep failed")

        claimed = symptom_keys_by_episode()
        opened: list[tuple[str, dict]] = []
        for f in sorted(findings, key=_depth):
            episode_id = open_or_touch(f, claimed)
            if episode_id:
                if episode_id not in self._known_episodes:
                    self._known_episodes.add(episode_id)
                    opened.append((episode_id, f))
                # The finding, not just its category: it carries the declared
                # layer and the condition's own onset, both of which the
                # category alone throws away.
                attach_symptoms(episode_id, f, findings, first_seen, claimed)
        return opened

    def __init__(self) -> None:
        self.running = False
        self._loop_task: asyncio.Task | None = None
        self.scan_interval = get_settings().monitor.scan_interval
        self._subscribers: list[MonitorClient] = []
        # When each condition was first observed. Episodes need it to tell a
        # symptom from something that was already broken before the cause.
        self._first_seen: dict[str, int] = {}
        # Episodes already announced. Seeded from the database on first use so
        # a restart does not re-announce every open episode on the cluster.
        self._known_episodes = set()
        self._episodes_seeded = False
        self._inbox_reconciled = False
        self._subscribers_lock = asyncio.Lock()

        # Scan state — previously owned by MonitorSession
        self._last_findings: dict[str, dict] = {}
        # finding key -> name of the scanner that reported it, so resolution
        # can tell "gone" from "its scanner did not run this cycle".
        self._finding_scanner: dict[str, str] = {}
        self._recent_fixes: dict[str, float] = {}
        self._fix_attempt_counts: dict[str, int] = {}
        self._MAX_FIX_ATTEMPTS = 2
        self._recent_investigations: dict[str, float] = {}
        self._investigation_fingerprints: dict[str, str] = {}
        self._scan_counter = 0
        self._pending_verifications: dict[str, dict[str, Any]] = {}
        # Approval waits run off the scan path (see _await_approval_then_execute).
        # The set stops a still-firing finding from re-proposing every scan while
        # its first proposal is still waiting; the task set keeps strong refs so
        # the event loop cannot garbage-collect an in-flight wait.
        self._proposals_awaiting_approval: set[str] = set()
        self._approval_tasks: set[asyncio.Task] = set()
        self._daily_investigation_count = 0
        self._daily_investigation_reset = time.time()
        # Investigations people ask for: their own daily allowance and a
        # per-person share of it (investigation_runner.admit_requested_investigation).
        self._requested_daily_count = 0
        self._requested_daily_by_user: dict[str, int] = {}
        self._requested_daily_reset = time.time()
        self._scan_lock = asyncio.Lock()
        self._last_security_followup: float = 0.0
        self._recent_fix_ids: set[str] = set()
        self._investigation_tasks: list[asyncio.Task] = []
        self._generator_task: asyncio.Task | None = None
        self._last_daily_run: float = 0.0
        self._last_weekly_run: float = 0.0
        self._transient_counts: dict[str, int] = {}
        # Loaded from the database on the first scan (see noise_store).
        self._noise_loaded = False
        # Per-scanner results of the last completed scan (the briefing reads
        # which scanners are failing). None until a scan completes.
        self._last_scanner_results: list[dict] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # The first scan of a process sees every standing problem as new.
        self._first_scan_announced = False
        self._noise_threshold = get_settings().monitor.noise_threshold
        self._noise_suppressed = 0
        self._noise_suppressed_last_scan = 0
        self._cost_budget_cache: tuple[float, float] | None = None
        self._session_id = f"mon-{uuid.uuid4().hex[:12]}"

        # Shared Anthropic client (async). NOT used by the proactive
        # investigation path in investigation_runner.py — that path wraps
        # each call in asyncio.wait_for() and needs a fresh, disposable client
        # per attempt so a timeout can't corrupt a connection pool that later
        # investigations depend on. This shared instance remains for callers
        # that don't cancel it mid-stream (e.g. handoff/plan execution).
        from ..agent import create_async_client

        self._client = create_async_client()

        # Initialize database schema once
        get_monitor_repo().ensure_scan_runs_table()

    # ── Subscriber management ─────────────────────────────────────────────

    async def subscribe(self, client: MonitorClient) -> None:
        async with self._subscribers_lock:
            if client in self._subscribers:
                return
            self._subscribers.append(client)
            logger.info(
                "ClusterMonitor: client subscribed (total=%d, trust=%d)",
                len(self._subscribers),
                client.trust_level,
            )
            standing = [f for f in self._last_findings.values() if f.get("noiseScore", 0.0) < self._noise_threshold]
        # Findings are broadcast once, when they first appear, and the next
        # findings_snapshot prunes the UI to the ids it lists. A dashboard
        # opened after that first broadcast never saw them, so a standing
        # problem — including "Pulse cannot see X" — was invisible to anyone
        # who reloaded the page.
        for f in standing:
            await client.on_event(f)

    async def unsubscribe(self, client: MonitorClient) -> None:
        async with self._subscribers_lock:
            try:
                self._subscribers.remove(client)
            except ValueError:
                logger.debug("Attempted to unsubscribe client that was not registered")
            logger.info("ClusterMonitor: client unsubscribed (total=%d)", len(self._subscribers))

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def get_investigation_budget(self) -> tuple[int, int]:
        """Return (used_today, max_daily) for the investigation budget."""
        return (self._daily_investigation_count, get_settings().monitor.max_daily_investigations)

    @property
    def effective_trust_level(self) -> int:
        """The server's configured trust level, raised by any subscriber above it.

        It used to be "max among subscribers, or 1 if none" — and subscribers
        are browser tabs. Since ``auto_fix`` is only called at trust >= 2, that
        made remediation depend on somebody having the UI open: no tab meant
        trust 1, ``auto_fix`` was never entered, and the agent quietly did
        nothing about problems it had correctly diagnosed. Measured on the
        reference cluster after days of running: 2,528 investigations, zero
        actions, and not one auto-fix line in the logs.

        This is the same bug as the scan loop only running while a client was
        connected. That half was fixed; this half was left behind.

        A subscriber may still raise the level above the configured one — that
        is a human electing to supervise more closely — but it can no longer
        lower it by being absent.
        """
        configured = get_settings().monitor.max_trust_level
        if not self._subscribers:
            return configured
        return max(configured, max(c.trust_level for c in self._subscribers))

    @property
    def remediation_enabled(self) -> bool:
        """Whether this trust level remediates at all.

        Levels 0 and 1 do not: ``auto_fix`` is never entered, so nothing is
        proposed and nothing runs. That is the whole reason the UI could not
        call level 1 "Confirm" — there is no action to confirm.

        Named rather than inlined because the trust ladder's labels are written
        against this boundary, and a test that restates ``>= 2`` instead of
        asking the monitor would not notice the boundary moving.
        """
        return self.effective_trust_level >= 2

    @property
    def effective_auto_fix_categories(self) -> set[str]:
        """What may be auto-fixed: everything the server can do, plus subscribers'.

        Same reasoning as the trust level. An empty union meant that with no tab
        open the allowed set was empty, so a trust-3 deployment filtered every
        category out and fixed nothing.
        """
        from .autofix import AUTO_FIX_HANDLERS

        result: set[str] = set(AUTO_FIX_HANDLERS)
        for c in self._subscribers:
            result |= c.auto_fix_categories
        return result

    @property
    def effective_disabled_scanners(self) -> set[str]:
        """Intersection of all subscribers' disabled scanners.

        A scanner is only disabled globally if ALL subscribers have disabled it.
        If any subscriber still wants it, we run it and let per-client filtering handle the rest.
        """
        if not self._subscribers:
            return set()
        result = set(self._subscribers[0].disabled_scanners)
        for c in self._subscribers[1:]:
            result &= c.disabled_scanners
        return result

    async def broadcast(self, data: dict) -> None:
        """Send data to all subscribers via their on_event() method."""
        async with self._subscribers_lock:
            subs = list(self._subscribers)
        for client in subs:
            try:
                await client.on_event(data)
            except Exception:
                logger.debug("Failed to send to subscriber", exc_info=True)

    async def _broadcast_raw(self, data: dict) -> None:
        """Send data to all subscribers without per-client filtering (for non-finding events)."""
        async with self._subscribers_lock:
            subs = list(self._subscribers)
        for client in subs:
            try:
                await client.send(data)
            except Exception:
                logger.debug("Failed to send to subscriber", exc_info=True)

    # ── Memory stats ──────────────────────────────────────────────────────

    def schedule_contract_verification(
        self,
        action_id: str,
        *,
        resources: list[dict],
        probe: dict,
        grace_scans: int = 3,
    ) -> None:
        """Register a tool-contract postcondition probe for the next scan.

        Interactive writes join the same verification pipeline auto-fixes use;
        the ``probe`` payload makes the check tool-specific (a scale-to-0
        verifies as 0 ready, not as generic health), and the grace window lets
        a rollout settle before a FAIL is recorded as the verdict.
        """
        self._pending_verifications[action_id] = {
            "action_id": action_id,
            "finding_id": "",
            "category": "chat_action",
            "resources": resources,
            "verify_resources": resources,
            "target_scan": self._scan_counter + 1,
            "probe": probe,
            "grace_scans": grace_scans,
        }

    def memory_stats(self) -> dict:
        return {
            "last_findings": len(self._last_findings),
            "recent_fixes": len(self._recent_fixes),
            "fix_attempt_counts": len(self._fix_attempt_counts),
            "recent_investigations": len(self._recent_investigations),
            "investigation_fingerprints": len(self._investigation_fingerprints),
            "pending_verifications": len(self._pending_verifications),
            "transient_counts": len(self._transient_counts),
            "recent_fix_ids": len(self._recent_fix_ids),
            "investigation_tasks": len(self._investigation_tasks),
            "scan_counter": self._scan_counter,
            "noise_suppressed": self._noise_suppressed,
            "noise_suppressed_last_scan": self._noise_suppressed_last_scan,
            "subscribers": len(self._subscribers),
        }

    # ── Cleanup ───────────────────────────────────────────────────────────

    async def cancel_pending_investigations(self) -> None:
        for task in self._investigation_tasks:
            if not task.done():
                task.cancel()
        self._investigation_tasks.clear()
        try:
            await self._client.close()
        except Exception:
            logger.debug("Failed to close client", exc_info=True)

    # ── Auto-fix ──────────────────────────────────────────────────────────

    async def auto_fix(self, findings: list[dict]) -> None:
        """Attempt to auto-fix findings when trust level permits."""
        # Always call the accessor. It reads the persisted operational_flags row,
        # so the pause is visible across replicas and survives a restart; and
        # reading it through a function rather than a module-level name avoids
        # re-introducing the by-value import bug that made this check see a
        # permanently-False copy while /health reported the pause as active.
        if is_autofix_paused():
            logger.info("Auto-fix paused — skipping")
            return

        if not get_settings().monitor.autofix_enabled:
            logger.info("Auto-fix disabled via PULSE_AGENT_AUTOFIX_ENABLED — skipping")
            return

        from ..inbox import _finding_corr_key

        trust_level = self.effective_trust_level
        auto_fix_categories = self.effective_auto_fix_categories

        fixes_this_cycle = 0
        MAX_FIXES_PER_CYCLE = 3

        fixable = [f for f in findings if f.get("autoFixable")]
        logger.info(
            "Auto-fix: %d/%d findings are auto-fixable, trust=%d, categories=%s",
            len(fixable),
            len(findings),
            trust_level,
            auto_fix_categories,
        )

        for finding in findings:
            if fixes_this_cycle >= MAX_FIXES_PER_CYCLE:
                logger.info(
                    "Auto-fix rate limit reached (%d/%d), skipping remaining findings",
                    fixes_this_cycle,
                    MAX_FIXES_PER_CYCLE,
                )
                break

            if not finding.get("autoFixable"):
                continue

            category = finding.get("category", "")

            if trust_level == 3 and category not in auto_fix_categories:
                logger.info("Auto-fix: skipping %s (category %s not in allowed list)", finding.get("title"), category)
                continue

            logger.info("Auto-fix: attempting fix for %s (category=%s)", finding.get("title"), category)

            resources = finding.get("resources", [])
            resource_key = ""
            if resources:
                r = resources[0]
                name = r.get("name", "")
                kind = r.get("kind", "")
                if kind == "Pod":
                    from .confidence import _strip_pod_hash

                    name = _strip_pod_hash(name)
                resource_key = f"{kind}:{r.get('namespace', '')}:{name}"

            # The hard stop under every other guard (fix_breaker.py): after
            # repeated fixes on this same resource and category did not make
            # the condition go away, stop acting on it and ask a person once.
            target_key = _finding_corr_key(finding)
            breaker = await asyncio.to_thread(fix_breaker.check, target_key)
            if breaker.tripped:
                logger.info("Auto-fix skipped for %s: %s", target_key, breaker.reason)
                if breaker.should_escalate:
                    await asyncio.to_thread(fix_breaker.escalate, target_key, finding, breaker)
                continue

            from .fix_planner import (
                default_fix_plan,
                get_investigation_for_finding,
                plan_fix,
            )

            investigation = get_investigation_for_finding(finding.get("id", ""))
            targeted_plan = None
            if investigation:
                targeted_plan = plan_fix(investigation, finding)
                if targeted_plan:
                    logger.info(
                        "Intelligent fix available: strategy=%s cause=%s confidence=%.2f for %s",
                        targeted_plan.strategy,
                        targeted_plan.cause_category,
                        targeted_plan.confidence,
                        resource_key,
                    )

            if not targeted_plan:
                targeted_plan = default_fix_plan(category, finding)
                if targeted_plan:
                    logger.info(
                        "Fast-path fix: strategy=%s for %s (no investigation needed)",
                        targeted_plan.strategy,
                        resource_key,
                    )

            if not targeted_plan:
                if investigation:
                    logger.info(
                        "Auto-fix skipped: investigation exists but no targeted strategy (confidence=%.2f) for %s",
                        float(investigation.get("confidence", 0)),
                        resource_key,
                    )
                continue
            if resource_key and resource_key in self._recent_fixes:
                cooldown_remaining = 300 - (time.time() - self._recent_fixes[resource_key])
                if cooldown_remaining > 0:
                    logger.info(
                        "Auto-fix cooldown: %s was fixed %.0fs ago, skipping (%.0fs remaining)",
                        resource_key,
                        time.time() - self._recent_fixes[resource_key],
                        cooldown_remaining,
                    )
                    continue

            # The in-memory count dies with the pod, so a restart used to hand
            # every stuck workload a fresh set of attempts. The actions table
            # is the durable record of what actually ran — take the max of the
            # two, over the same one-hour horizon the in-memory eviction uses.
            attempts = self._fix_attempt_counts.get(resource_key, 0) if resource_key else 0
            if resource_key and attempts < self._MAX_FIX_ATTEMPTS:
                try:
                    persisted = get_monitor_repo().count_recent_fix_attempts(
                        _finding_corr_key(finding), _ts() - 3600_000
                    )
                    attempts = max(attempts, persisted)
                except Exception:
                    logger.debug("Durable fix-attempt count unavailable", exc_info=True)
            if resource_key and attempts >= self._MAX_FIX_ATTEMPTS:
                logger.info(
                    "Auto-fix exhausted: %s already attempted %d times — needs manual intervention",
                    resource_key,
                    attempts,
                )
                continue

            # Set when the fixed resource is a pod that something else owns, so
            # verification can check the owner instead of the pod. Deleting a
            # crashlooping pod is a fix whose success shows up in the workload
            # that replaces it — the pod's own name is gone by then.
            verify_resources: list[dict] | None = None

            if category == "crashloop" and resources:
                r = resources[0]
                if r.get("kind") == "Pod":
                    try:
                        core = get_core_client()
                        pod = core.read_namespaced_pod(r["name"], r.get("namespace", "default"))
                        owners = pod.metadata.owner_references or []
                        if owners:
                            verify_resources = [
                                {
                                    "kind": owners[0].kind,
                                    "name": owners[0].name,
                                    "namespace": r.get("namespace", "default"),
                                }
                            ]
                        if not pod.metadata.owner_references:
                            logger.warning(
                                "Auto-fix skipped: Pod %s/%s has no ownerReferences (bare pod, won't be recreated)",
                                r.get("namespace", "default"),
                                r["name"],
                            )
                            continue
                    except Exception as e:
                        from kubernetes.client.rest import ApiException as _ApiEx

                        if isinstance(e, _ApiEx) and e.status == 404:
                            logger.info("Auto-fix: pod gone (404) for %s — resolving", finding["id"])
                            _resolve_finding_inbox(finding.get("id", ""), finding)
                        else:
                            logger.warning(
                                "Auto-fix skipped: could not verify ownerReferences for %s: %s", r.get("name"), e
                            )
                        continue

            confidence = _estimate_auto_fix_confidence(finding, self._recent_fixes)

            # A proposal the agent provably cannot execute is a dead-end
            # Approve button. On an affirmative RBAC denial, downgrade to a
            # human-review item carrying the remediation (enable
            # spec.agent.allowWriteOperations, or fix manually) instead of
            # inviting an approval that will 403.
            if targeted_plan and targeted_plan.strategy != "require_human_review":
                from .rbac_preflight import can_execute

                _fix_ns = (resources[0].get("namespace", "default") if resources else "default") or "default"
                _allowed, _remediation = can_execute(targeted_plan.strategy, _fix_ns)
                if not _allowed:
                    logger.info(
                        "Auto-fix downgraded to human review (RBAC): strategy=%s for %s",
                        targeted_plan.strategy,
                        resource_key,
                    )
                    targeted_plan.strategy = "require_human_review"
                    targeted_plan.description = _remediation

            # A person already said no to this fix for this condition. Asking
            # again on the next scan re-sends the notification and invites a
            # second rejection of the same thing; wait out the cooldown.
            _strategy = targeted_plan.strategy if targeted_plan else ""
            if trust_level == 2 or _strategy == "require_human_review":
                try:
                    if get_monitor_repo().find_recent_rejection(
                        _finding_corr_key(finding), _strategy, _ts() - REJECTION_COOLDOWN_S * 1000
                    ):
                        logger.debug("Not re-proposing %s for %s: rejected recently", _strategy, resource_key)
                        continue
                except Exception:
                    logger.debug("Could not check for a recent rejection", exc_info=True)

            if targeted_plan and targeted_plan.strategy == "require_human_review":
                try:
                    existing = get_monitor_repo().check_existing_human_review(_finding_corr_key(finding))
                    if existing:
                        continue
                except Exception:
                    logger.debug("Failed to check for existing human_review action", exc_info=True)
                action_report = _make_action_report(
                    finding_id=finding["id"],
                    tool="require_human_review",
                    inp={"category": category, "resources": resources},
                    status="proposed",
                    reasoning=f"Manual fix required: {targeted_plan.description}",
                    confidence=confidence,
                )
                action_report["fixStrategy"] = targeted_plan.strategy
                action_report["causeCategory"] = targeted_plan.cause_category
                action_report["fixDescription"] = targeted_plan.description
                await self._broadcast_raw(action_report)
                save_action(action_report, category=category, resources=resources, finding=finding)
                continue

            # Acting without asking needs enough confidence that the fix fits.
            # Below the floor, trust 3+ proposes instead, exactly as trust 2
            # does with nobody connected: recorded, announced, approvable.
            floor = fix_breaker.min_confidence()
            below_floor = trust_level >= 3 and confidence < floor

            action_report = _make_action_report(
                finding_id=finding["id"],
                tool="",
                inp={"category": category, "resources": resources},
                status="proposed" if trust_level == 2 or below_floor else "executing",
                reasoning=f"Auto-fix for {category}: {finding.get('title', '')} (confidence={confidence:.2f})",
                confidence=confidence,
            )
            if targeted_plan:
                action_report["fixStrategy"] = targeted_plan.strategy
                action_report["causeCategory"] = targeted_plan.cause_category
                action_report["fixDescription"] = targeted_plan.description
                # Persisted with the proposal, so an approval later can refuse
                # to run a different fix than the one the person was shown.
                action_report["input"]["fixStrategy"] = targeted_plan.strategy
                # And the cause it was chosen for, so a rejection later can be
                # filed against the right (cause, strategy) in fix learning.
                action_report["input"]["causeCategory"] = targeted_plan.cause_category
                # And what the fix does, in words, for the person deciding later.
                action_report["input"]["fixDescription"] = targeted_plan.description

            # If an open episode already explains this finding, say so on the
            # proposal. Measured on the reference cluster: all four fixes
            # awaiting approval targeted the exact four pods the same screen
            # labelled "Explained by the cause above — not separate problems".
            # Restarting them treats a symptom of control-plane memory
            # pressure, and they crashloop again while the cause persists.
            #
            # Labelled rather than suppressed: restarting a symptom is
            # sometimes a legitimate stopgap, and that is the operator's call
            # to make. It is only wrong to ask them to make it blind. Same
            # reasoning the webhook already applies when it stays silent for
            # findings an episode explains.
            try:
                from ..inbox import _finding_corr_key
                from .episodes import explaining_cause

                cause_title = await asyncio.to_thread(explaining_cause, _finding_corr_key(finding))
                if cause_title:
                    action_report["explainedBy"] = cause_title
            except Exception:
                logger.debug("Could not resolve the explaining cause for a proposal", exc_info=True)

            if below_floor:
                corr_key = _finding_corr_key(finding)
                try:
                    if get_monitor_repo().check_pending_proposal(corr_key):
                        continue
                except Exception:
                    logger.debug("Could not check for a pending proposal", exc_info=True)
                    continue
                action_report["reasoning"] += (
                    f" — confidence {confidence:.2f} is below the {floor:.2f} needed to act without asking; proposed"
                )
                await self._broadcast_raw(action_report)
                save_action(action_report, category=category, resources=resources, finding=finding)
                await notify_fix_proposed(action_report, finding)
                logger.info(
                    "Auto-fix proposed instead of executed (confidence %.2f < %.2f): %s",
                    confidence,
                    floor,
                    resource_key,
                )
                continue

            # Ask-first mode: broadcast proposal and wait for first approval from ANY subscriber
            if trust_level == 2:
                corr_key = _finding_corr_key(finding)
                async with self._subscribers_lock:
                    # Only a client that may answer counts: an observe-mode or
                    # anonymous dashboard being open is still "nobody to ask".
                    nobody_to_ask = not any(getattr(c, "can_approve", True) for c in self._subscribers)
                if nobody_to_ask and get_monitor_repo().check_pending_proposal(corr_key):
                    # Already asked, still unanswered. Asking again every scan
                    # is a flood, not persistence — measured on the reference
                    # cluster, one hour of this produced 701 rows for two
                    # findings and buried the two that mattered.
                    continue

                if nobody_to_ask:
                    # There is no one to answer. Record the proposal and move
                    # on: waiting 120 seconds for an approval that cannot
                    # arrive would stall a 65-second scan loop, and executing
                    # unsupervised because nobody is watching is the opposite
                    # of what trust level 2 means. The proposal persists in fix
                    # history, where an operator can approve it later.
                    action_report["reasoning"] += " — proposed while nobody was connected to approve it"
                    await self._broadcast_raw(action_report)
                    save_action(action_report, category=category, resources=resources, finding=finding)
                    # The one notification that asks for something back. If
                    # nobody was connected to approve it, nobody is going to
                    # find it by looking either.
                    await notify_fix_proposed(action_report, finding)
                    logger.info(
                        "Auto-fix proposed (no subscriber to approve): %s",
                        finding.get("title", "")[:80],
                    )
                    continue

                # An approval for this same finding is already waiting on an
                # operator from an earlier scan; the finding is still firing,
                # so without this guard every scan would broadcast a duplicate
                # proposal on top of the one nobody has answered yet.
                if corr_key in self._proposals_awaiting_approval:
                    continue

                await self._broadcast_raw(action_report)
                loop = asyncio.get_running_loop()
                approval_future = loop.create_future()
                # Register the pending approval on every subscriber that may answer it
                async with self._subscribers_lock:
                    for client in self._subscribers:
                        if getattr(client, "can_approve", True):
                            client._pending_action_approvals[action_report["id"]] = approval_future

                # The wait happens OFF the scan path (see
                # _await_approval_then_execute). A dispatched proposal still
                # occupies one of this cycle's fix slots, so trust 2 cannot
                # fan out more proposals per scan than trust 3 could execute.
                self._proposals_awaiting_approval.add(corr_key)
                fixes_this_cycle += 1
                task = asyncio.create_task(
                    self._await_approval_then_execute(
                        approval_future=approval_future,
                        action_report=action_report,
                        targeted_plan=targeted_plan,
                        category=category,
                        resources=resources,
                        resource_key=resource_key,
                        finding=finding,
                        verify_resources=verify_resources,
                        corr_key=corr_key,
                    )
                )
                self._approval_tasks.add(task)
                task.add_done_callback(self._approval_tasks.discard)
                continue

            logger.warning(
                "Auto-fix executing WITHOUT confirmation gate (trust_level=%d, category=%s, resource=%s). "
                "This is by design for autonomous operation.",
                trust_level,
                category,
                resource_key,
            )

            if await self._execute_fix(
                action_report=action_report,
                targeted_plan=targeted_plan,
                category=category,
                resources=resources,
                resource_key=resource_key,
                finding=finding,
                verify_resources=verify_resources,
            ):
                fixes_this_cycle += 1

    async def _await_approval_then_execute(
        self,
        *,
        approval_future: asyncio.Future,
        action_report: dict,
        targeted_plan,
        category: str,
        resources: list[dict],
        resource_key: str,
        finding: dict,
        verify_resources: list[dict] | None,
        corr_key: str,
    ) -> None:
        """Wait for the operator's answer without holding up the scan loop.

        This wait used to run inline in ``auto_fix``, which stalled the entire
        scan pipeline — scanning, fix verification, inbox bridging — for the
        full approval window whenever a dashboard was connected but nobody was
        looking at it. The fix-history data says that is the common case: 281
        of 368 proposals expired unanswered.
        """
        timeout_s = int(get_settings().monitor.approval_timeout)
        timed_out = False
        try:
            try:
                approved = bool(await asyncio.wait_for(approval_future, timeout=timeout_s))
            except TimeoutError:
                approved = False
                timed_out = True
            finally:
                # Clean up from all subscribers
                approver = ""
                async with self._subscribers_lock:
                    for client in self._subscribers:
                        client._pending_action_approvals.pop(action_report["id"], None)
                        approvers = getattr(client, "_approvers", None)
                        if isinstance(approvers, dict):
                            approver = approvers.pop(action_report["id"], "") or approver
            if approver:
                action_report["approvedBy" if approved else "rejectedBy"] = approver

            if approved:
                # The answer can arrive minutes after the question. Act on it
                # only if it still describes the cluster: the condition is
                # still standing and the server still allows ask-first fixes.
                stale_reason = self._approval_is_stale(finding)
                if stale_reason:
                    approved = False
                    action_report["status"] = "expired"
                    action_report["error"] = stale_reason
                    await self._broadcast_raw(action_report)
                    save_action(action_report, category=category, resources=resources, finding=finding)
                    return

            if not approved:
                status, error = _proposal_outcome(timed_out, timeout_s)
                action_report["status"] = status
                action_report["error"] = error
                if _METRICS_AVAILABLE:
                    # Same split as the status: "expired" says no operator
                    # answered, "rejected" says one did and declined.
                    AUTOFIX_TOTAL.labels(outcome="expired" if timed_out else "rejected").inc()
                await self._broadcast_raw(action_report)
                save_action(action_report, category=category, resources=resources, finding=finding)
                if not timed_out and targeted_plan is not None:
                    # A person said no to this fix for this cause. Fix learning
                    # counts that, once per condition, so a strategy people keep
                    # declining stops being proposed (the REST reject does the same).
                    from ..fix_learning import record_rejection

                    record_rejection(
                        action_report["id"],
                        str(getattr(targeted_plan, "cause_category", "") or ""),
                        str(getattr(targeted_plan, "strategy", "") or ""),
                        corr_key,
                    )
                return

            action_report["status"] = "executing"
            await self._execute_fix(
                action_report=action_report,
                targeted_plan=targeted_plan,
                category=category,
                resources=resources,
                resource_key=resource_key,
                finding=finding,
                verify_resources=verify_resources,
            )
        except Exception:
            # A crashed wait must not vanish silently — and must not leave the
            # corr key stuck in the in-flight set, or the finding could never
            # be proposed again for the life of the process.
            logger.exception("Approval wait for action %s crashed", action_report.get("id", ""))
        finally:
            self._proposals_awaiting_approval.discard(corr_key)

    def _approval_is_stale(self, finding: dict) -> str:
        """Why an approval that just arrived should not be acted on, or ""."""
        from .autofix import remediation_blocked_reason

        blocked = remediation_blocked_reason()
        if blocked:
            return f"Approval arrived but nothing was changed: {blocked}"
        if _finding_key(finding) not in self._last_findings:
            return "The condition cleared before the approval arrived — nothing was changed"
        return ""

    async def _dispatch_durable_fix(
        self,
        *,
        action_report: dict,
        targeted_plan,
        resources: list[dict],
        finding: dict,
        category: str,
    ) -> bool:
        """Start the durable fix workflow. False means "run inline instead".

        Falls back on *any* problem — flag off, Temporal not configured, server
        unreachable, dispatch error. A fix that was approved must still happen;
        losing durability is worse than the inline path, but dropping the fix
        entirely is worse than both.
        """
        from ..config import get_settings

        settings = get_settings()
        if not settings.monitor.durable_autofix or not settings.temporal.host:
            return False

        try:
            from ..temporal.client import start_incident_run

            resource = dict(resources[0]) if resources else {}
            # Fast blocked/no-op workflows may record an outcome immediately.
            # Establish the action row before dispatch, not after awaiting start.
            action_report["status"] = "dispatched"
            save_action(action_report, category=category, resources=resources, finding=finding)
            started = await start_incident_run(
                finding_id=str(finding.get("id", "")),
                action_id=action_report["id"],
                resource=resource,
                fix_plan={
                    "strategy": targeted_plan.strategy,
                    "cause_category": targeted_plan.cause_category,
                    "confidence": targeted_plan.confidence,
                    "description": targeted_plan.description,
                    "params": targeted_plan.params,
                },
                require_approval=False,
                recurrence_window_seconds=int(settings.monitor.recurrence_window),
            )
        except Exception as e:
            if type(e).__name__ == "WorkflowAlreadyStartedError":
                # One fix workflow per finding is the point of the id scheme.
                # Falling back to inline here would apply the same fix a
                # second time beside the run that is already doing it.
                action_report["status"] = "skipped"
                action_report["error"] = "A durable fix for this finding is already running"
                save_action(action_report, category=category, resources=resources, finding=finding)
                logger.info("Durable auto-fix already running for %s; not dispatching again", finding.get("id"))
                return True
            logger.warning(
                "Durable auto-fix dispatch failed for %s; running inline instead",
                finding.get("id"),
                exc_info=True,
            )
            return False

        # Recorded as dispatched, not completed: the verdict arrives from the
        # workflow's record_outcome activity once verification and the
        # recurrence window have actually run.
        action_report["status"] = "dispatched"
        action_report["workflowId"] = started["workflow_id"]
        action_report["fixStrategy"] = targeted_plan.strategy
        await self._broadcast_raw(action_report)
        # The workflow may already have persisted a verdict while start or the
        # broadcast yielded. Re-saving this stale report would erase that verdict.
        self._recent_fix_ids.add(finding["id"])
        logger.info("Auto-fix dispatched durably: %s", started["workflow_id"])
        return True

    def _start_cooldown(self, resource_key: str) -> None:
        if resource_key:
            self._recent_fixes[resource_key] = time.time()

    def _note_fix_attempt(self, resource_key: str) -> None:
        """Start the cooldown and count the attempt, whatever its outcome."""
        if resource_key:
            self._recent_fixes[resource_key] = time.time()
            self._fix_attempt_counts[resource_key] = self._fix_attempt_counts.get(resource_key, 0) + 1

    async def _execute_fix(
        self,
        *,
        action_report: dict,
        targeted_plan,
        category: str,
        resources: list[dict],
        resource_key: str,
        finding: dict,
        verify_resources: list[dict] | None,
    ) -> bool:
        """Execute a planned fix and record the outcome. Returns True on success.

        Shared by the trust>=3 inline path and the trust-2 approval task, so
        the execution semantics cannot drift between "asked first" and "acted
        directly".
        """
        from .fix_planner import execute_fix_with_snapshot as execute_targeted_fix

        # Durable path (opt-in, PULSE_AGENT_DURABLE_AUTOFIX). Hands the
        # post-approval sequence — snapshot, apply, verify, settle, recheck —
        # to a Temporal workflow instead of running it inline. That sequence is
        # exactly what a pod restart loses today: a mutation applied with its
        # verification never recorded. Approval is already settled by the time
        # we get here (trust 2 came through the approval task, trust 3+ acts
        # directly), so the workflow does not re-ask.
        if await self._dispatch_durable_fix(
            action_report=action_report,
            targeted_plan=targeted_plan,
            resources=resources,
            finding=finding,
            category=category,
        ):
            # Same cooldown and attempt accounting as the inline path. Without
            # it every scan re-dispatched for a finding still firing while its
            # workflow ran.
            self._note_fix_attempt(resource_key)
            return True

        succeeded = False
        await self._broadcast_raw(action_report)

        start_ms = _ts()
        try:
            execution = await asyncio.to_thread(execute_targeted_fix, targeted_plan)
            tool, before_state, after_state = execution.result
            _snapshot = execution.snapshot
            if not execution.applied:
                # Nothing changed, so it is not a fix attempt — but without a
                # cooldown it was retried on the very next scan. The failed row
                # saved below still counts for the durable cap and the breaker.
                self._start_cooldown(resource_key)
                action_report.update(
                    tool=tool,
                    status="failed",
                    beforeState=before_state,
                    afterState=after_state,
                    error=after_state,
                    durationMs=_ts() - start_ms,
                    verificationStatus="unverifiable",
                )
                if _METRICS_AVAILABLE:
                    AUTOFIX_TOTAL.labels(outcome="failure").inc()
                await self._broadcast_raw(action_report)
                save_action(action_report, category=category, resources=resources, finding=finding)
                return False
            duration_ms = _ts() - start_ms

            action_report["tool"] = tool
            action_report["status"] = "completed"
            action_report["beforeState"] = before_state
            if _snapshot:
                from ..snapshot import to_json

                action_report["beforeSnapshot"] = to_json(_snapshot)
            action_report["afterState"] = after_state
            action_report["durationMs"] = duration_ms
            if _METRICS_AVAILABLE:
                AUTOFIX_TOTAL.labels(outcome="success").inc()
            succeeded = True
            self._recent_fix_ids.add(finding["id"])

            self._note_fix_attempt(resource_key)
            self._pending_verifications[action_report["id"]] = {
                "action_id": action_report["id"],
                "finding_id": finding["id"],
                "category": category,
                "resources": resources,
                # What the health gate reads. Falls back to the fixed
                # resource when there is no better target.
                "verify_resources": execution.verify_resources or verify_resources or resources,
                "target_scan": self._scan_counter + 1,
                # Which fix this was, so its verdict can teach fix_learning.
                "strategy": targeted_plan.strategy if targeted_plan else "",
                "cause": targeted_plan.cause_category if targeted_plan else "",
            }

            logger.info(
                "Auto-fix completed: category=%s finding=%s tool=%s duration=%dms",
                category,
                finding["id"],
                tool,
                duration_ms,
            )

            from ..context_bus import ContextEntry, get_context_bus

            bus = get_context_bus()
            bus.publish(
                ContextEntry(
                    source="monitor",
                    category="fix",
                    summary=f"Auto-fixed {category}: {finding.get('title', '')}",
                    details={"fix_applied": tool, "before_state": before_state, "after_state": after_state},
                    namespace=resources[0].get("namespace", "") if resources else "",
                    resources=resources,
                )
            )
        except Exception as e:
            duration_ms = _ts() - start_ms
            # Same as a fix that did not apply: cool down, so a fix that fails
            # every time (workloads: 140 of 140) is not retried every scan.
            self._start_cooldown(resource_key)

            from ..errors import classify_exception

            action_report["status"] = "failed"
            action_report["error"] = str(classify_exception(e, category))[:500]
            action_report["durationMs"] = duration_ms
            action_report["verificationStatus"] = "unverifiable"
            action_report["verificationEvidence"] = (
                "Mutation did not complete; resource absence or API failure is not recovery evidence"
            )
            if _METRICS_AVAILABLE:
                AUTOFIX_TOTAL.labels(outcome="failure").inc()
            logger.info("Auto-fix failed: category=%s finding=%s", category, finding["id"], exc_info=True)

        await self._broadcast_raw(action_report)

        save_action(
            action_report,
            category=category,
            resources=resources,
            finding=finding,
        )
        return succeeded

    # ── Plan execution ────────────────────────────────────────────────────

    async def _try_plan_execution(self, finding: dict) -> bool:
        from .plan_executor import try_plan_execution

        return await try_plan_execution(self, finding)

    # ── Investigations ────────────────────────────────────────────────────

    async def run_investigations(self, findings: list[dict]) -> None:
        from .investigation_runner import run_investigations

        await run_investigations(self, findings)

    # ── Verification ──────────────────────────────────────────────────────

    async def process_verifications(self, findings: list[dict]) -> None:
        from .verification_pipeline import process_verifications

        await process_verifications(self, findings)

    # ── Scan ──────────────────────────────────────────────────────────────

    async def run_scan(self) -> None:
        async with self._scan_lock:
            await self._run_scan_locked()

    async def _run_scan_locked(self) -> None:
        logger.info("Running cluster scan...")
        scan_start = time.time()
        self._scan_counter += 1
        self._noise_suppressed_last_scan = 0

        self._investigation_tasks = [t for t in self._investigation_tasks if not t.done()]

        try:
            from ..dependency_graph import get_dependency_graph

            get_dependency_graph().refresh_from_cluster()
        except Exception:
            logger.debug("Dependency graph refresh failed", exc_info=True)

        eviction_cutoff = scan_start - 3600
        self._recent_fixes = {k: v for k, v in self._recent_fixes.items() if v > eviction_cutoff}
        self._fix_attempt_counts = {k: v for k, v in self._fix_attempt_counts.items() if k in self._recent_fixes}
        self._recent_investigations = {k: v for k, v in self._recent_investigations.items() if v > eviction_cutoff}
        all_findings: list[dict] = []
        scanner_results: list[dict] = []

        shared_resources: dict = {}
        try:
            from ..async_k8s import get_async_core_client, safe_async

            async_core = await get_async_core_client()
            shared_pods = await safe_async(async_core.list_pod_for_all_namespaces())
            # A ToolError is not a str. Passing one on made crashloop, oom and
            # image_pull see "no pods" and report clean; leaving it out makes
            # each of them list pods itself, and report the error if it recurs.
            if shared_pods is not None and not isinstance(shared_pods, (str, ToolError)):
                shared_resources["pods"] = shared_pods
        except Exception as e:
            logger.error("Failed to fetch shared pod list: %s", e)

        # Use intersection of all subscribers' disabled scanners for the global filter
        globally_disabled = self.effective_disabled_scanners

        active_scanners = [
            s
            for s in get_all_scanner_instances()
            if s.meta.name not in globally_disabled and self._scan_counter % s.meta.scan_every == 0
        ]

        async def _run_scanner(scanner):
            scanner_start = time.monotonic()
            meta = scanner.meta
            try:
                with scanning(meta.name):
                    if getattr(scanner, "is_async", False):
                        findings = await scanner.async_scan(shared_resources)
                    else:
                        findings = await asyncio.to_thread(scanner.scan, shared_resources)
                elapsed_ms = int((time.monotonic() - scanner_start) * 1000)
                # A scanner that caught its own error still returns a list, and
                # an empty list is what a healthy scan of a healthy cluster
                # returns too. Only the scanner knows which happened, so take
                # its word for it rather than reading "clean" off the shape.
                self_reported = get_reported_failure(meta.name)
                if self_reported:
                    status = "error"
                elif findings:
                    status = "warning"
                else:
                    status = "clean"
                result = {
                    "name": meta.name,
                    "displayName": meta.display_name,
                    "description": meta.description,
                    "duration_ms": elapsed_ms,
                    "findings_count": len(findings) if isinstance(findings, list) else 0,
                    "checks": list(meta.checks),
                    "status": status,
                }
                if self_reported:
                    result["error"] = self_reported
                return {
                    "result": result,
                    "findings": findings if isinstance(findings, list) else [],
                }
            except Exception as e:
                elapsed_ms = int((time.monotonic() - scanner_start) * 1000)
                logger.error("Scanner %s failed: %s", meta.name, e)
                return {
                    "result": {
                        "name": meta.name,
                        "displayName": meta.display_name,
                        "description": meta.description,
                        "duration_ms": elapsed_ms,
                        "findings_count": 0,
                        "status": "error",
                        "error": str(e)[:100],
                        "checks": list(meta.checks),
                    },
                    "findings": [],
                }

        reset_reported_failures()
        parallel_results = await asyncio.gather(*[_run_scanner(s) for s in active_scanners])
        # Only a scanner that ran this cycle and did not fail can say that one
        # of its findings has gone away. One on a slower schedule (scan_every
        # > 1) or one that errored simply has no news — reading its silence as
        # "resolved" closed nodes/operators/cert findings on every skipped
        # cycle, re-raised them on the next run, and after a few flaps the
        # noise score hid them for good.
        scanners_reporting: set[str] = set()
        finding_scanner: dict[int, str] = {}
        for pr in parallel_results:
            scanner_results.append(pr["result"])
            name = pr["result"]["name"]
            if pr["result"].get("status") != "error":
                scanners_reporting.add(name)
            for f in pr["findings"]:
                finding_scanner[id(f)] = name
            all_findings.extend(pr["findings"])
            if _METRICS_AVAILABLE:
                SCANNER_RUNS_TOTAL.labels(scanner=name).inc()
        scheduled = {s.meta.name for s in get_all_scanner_instances()}
        self._last_scanner_results = list(scanner_results)

        if not self._noise_loaded:
            # Restarting is not evidence that a flapping finding stopped
            # flapping. Without this every known-noisy condition paged again
            # until it had flapped three more times.
            from .noise_store import load_counts

            for k, v in (await asyncio.to_thread(load_counts)).items():
                self._transient_counts[k] = max(v, self._transient_counts.get(k, 0))
            self._noise_loaded = True

        # Deduplicate
        current_keys = set()
        new_findings = []
        suppressed_new: list[dict] = []
        unique_findings: list[dict] = []
        for f in all_findings:
            key = _finding_key(f)
            if key in current_keys:
                # Two reports of one condition in one cycle: they would now
                # share an id, and the fix path would act on it twice.
                continue
            current_keys.add(key)
            unique_findings.append(f)
            scanner_name = finding_scanner.get(id(f))
            if scanner_name:
                self._finding_scanner[key] = scanner_name
            existing = self._last_findings.get(key)
            if existing is not None:
                # Same condition as last cycle: keep its identity. The id is
                # what investigations, proposals, auto-fix credit and the UI's
                # findings_snapshot all refer to; minting a fresh one every
                # scan orphaned all of them. Content is refreshed so the
                # stored copy shows the latest numbers and severity.
                f["id"] = existing.get("id", f["id"])
                for carried in ("noiseScore", "confidence"):
                    if carried in existing and carried not in f:
                        f[carried] = existing[carried]
                self._last_findings[key] = f
            else:
                transient_count = self._transient_counts.get(key, 0)
                if transient_count >= 3:
                    noise_score = min(1.0, round(transient_count * 0.2, 2))
                elif transient_count > 0:
                    noise_score = round(transient_count * 0.1, 2)
                else:
                    noise_score = 0.0
                f["noiseScore"] = noise_score

                if noise_score >= self._noise_threshold:
                    logger.debug(
                        "Suppressing noisy finding: %s (noiseScore=%.2f, transient_count=%d)",
                        f.get("title", "")[:40],
                        noise_score,
                        transient_count,
                    )
                    self._noise_suppressed += 1
                    self._noise_suppressed_last_scan += 1
                    self._last_findings[key] = f
                    # Hidden from the feed, not from the recurrence check: a
                    # verified fix coming undone must still retract what was
                    # learned from it, however often the condition has flapped.
                    suppressed_new.append(f)
                    continue

                new_findings.append(f)
                self._last_findings[key] = f
                self._first_seen.setdefault(key, int(time.time()))
        all_findings = unique_findings

        # Bound memory, but never by forgetting something reported this cycle.
        # Evicting the oldest keys regardless made a cluster with more than 500
        # standing problems forget some of them, see them again next scan as
        # "new", announce them again, and evict others -- every scan. Only
        # findings their scanner did not report this cycle (a skipped or failed
        # scanner's standing findings) are eligible, oldest first.
        if len(self._last_findings) > self._MAX_FINDINGS:
            excess = len(self._last_findings) - self._MAX_FINDINGS
            evictable = [k for k in self._last_findings if k not in current_keys][:excess]
            for k in evictable:
                del self._last_findings[k]
                self._finding_scanner.pop(k, None)

        # Episode correlation. Runs on every finding still standing this cycle,
        # not just the new ones: a cause detected three cycles ago must still
        # be able to absorb a symptom that only appeared now.
        try:
            # Not the noise-suppressed ones: a finding hidden from the feed for
            # flapping must not head an episode (and page) or be absorbed as
            # someone's symptom either.
            correlatable = [
                f for f in self._last_findings.values() if float(f.get("noiseScore") or 0) < self._noise_threshold
            ]
            opened = await asyncio.to_thread(self._correlate_episodes, correlatable)
            for episode_id, cause in opened:
                # One message for one event. The symptoms underneath it stay
                # silent — see the suppression in webhook._send_webhook.
                await notify_episode_opened(episode_id, cause)
        except Exception:
            logger.exception("Episode correlation failed")

        # Resolution events
        stale_keys = {
            key
            for key in set(self._last_findings.keys()) - current_keys
            # Unknown owner (finding from before this was tracked), a scanner
            # that reported cleanly, or a scanner that no longer runs at all
            # (disabled or removed — nobody will ever report it again).
            if (owner := self._finding_scanner.get(key)) is None
            or owner in scanners_reporting
            or owner not in scheduled
            or owner in globally_disabled
        }
        # Only a finding that went away on its own is evidence of flapping. One
        # Pulse fixed is the opposite: counting it as transient taught the noise
        # filter to hide exactly the conditions Pulse keeps fixing, so the third
        # recurrence of a fix that does not hold was suppressed instead of shown.
        self_healed_keys: set[str] = set()
        episodes_to_close: list[dict] = []
        for key in stale_keys:
            self._finding_scanner.pop(key, None)
            resolved_finding = self._last_findings.pop(key)
            resolved_by = "self-healed"
            finding_id = resolved_finding.get("id", "")
            if finding_id in self._recent_fix_ids:
                resolved_by = "auto-fix"
                self._recent_fix_ids.discard(finding_id)
            else:
                self_healed_keys.add(key)
            await self._broadcast_raw(
                {
                    "type": "resolution",
                    "findingId": finding_id,
                    "category": resolved_finding.get("category", ""),
                    "title": f"{resolved_finding.get('title', 'Issue')} resolved",
                    "resolvedBy": resolved_by,
                    "timestamp": _ts(),
                }
            )
            # A resolved finding is the outcome the learning gate has been waiting
            # for. Until now the gate was only consulted by the verification
            # pipeline, which needs a pending auto-fix verification — so on a
            # cluster where actions are proposed and never approved, a candidate
            # could sit pending until it expired no matter what happened to the
            # finding it came from.
            #
            # auto-fix and self-healed are NOT the same evidence. The agent's fix
            # working says its diagnosis was right and actionable. A finding going
            # away on its own says the diagnosis was never needed, and may well
            # have been wrong — so that discards the candidate rather than
            # promoting it.
            try:
                from ..trajectory import candidate_key, get_learner

                learner = get_learner()
                ckey = candidate_key(
                    str(resolved_finding.get("category", "")),
                    resolved_finding.get("resources", []),
                )
                verifying = any(p.get("finding_id") == finding_id for p in self._pending_verifications.values())
                if resolved_by == "auto-fix" and verifying:
                    # The verification pipeline decides, with its health gate: a
                    # finding can vanish because the scanner went blind or the
                    # workload was deleted, which is not a fix holding.
                    pass
                elif resolved_by == "auto-fix":
                    # A fix with no queued verification (dispatched durably).
                    # Promote only if the resources are affirmatively healthy.
                    from . import health_gate

                    gate, _evidence = await asyncio.to_thread(
                        health_gate.check_resources, resolved_finding.get("resources", [])
                    )
                    if gate == health_gate.PASS:
                        from .verification_pipeline import learn_when_held

                        await asyncio.to_thread(learn_when_held, ckey)
                else:
                    learner.discard(ckey, "finding self-healed — the diagnosis was not what fixed it")
            except Exception:
                logger.debug("Learning gate on resolution failed", exc_info=True)

            self._first_seen.pop(key, None)
            episodes_to_close.append(resolved_finding)
            if finding_id:
                asyncio.get_running_loop().run_in_executor(None, mark_finding_actions_resolved, finding_id)
                pending = [p for p in self._pending_verifications.values() if p.get("finding_id") == finding_id]
                if resolved_by == "auto-fix" and pending:
                    # The finding vanished because the fix deleted its pod, not
                    # because the problem went away. Resolving the inbox item
                    # here closed it every time; the replacement pod crashed
                    # again under a new item, and the condition never stayed
                    # open long enough for anyone to see it recur. Leave it to
                    # verification: it resolves the item only when the owner
                    # (Deployment/StatefulSet) is affirmatively healthy.
                    for p in pending:
                        p["deferred_inbox_finding"] = resolved_finding
                else:
                    asyncio.get_running_loop().run_in_executor(
                        None, _resolve_finding_inbox, finding_id, resolved_finding
                    )

        # An episode is keyed on its cause's resource, and one resource can
        # carry several conditions (a node with MemoryPressure and NotReady).
        # Closing it when any one of them resolved, while another still stood,
        # closed and re-opened the episode -- and re-announced it -- on every
        # flap. Close only when nothing standing still heads it.
        if episodes_to_close:
            from ..inbox import _finding_corr_key

            standing_keys = {_finding_corr_key(f) for f in self._last_findings.values()}
            for resolved_finding in episodes_to_close:
                if _finding_corr_key(resolved_finding) not in standing_keys:
                    asyncio.get_running_loop().run_in_executor(None, _close_episode_for, resolved_finding)

        # One reconciliation per process, after the first scan has settled.
        #
        # The resolution events above only fire for findings *this process*
        # saw, because _last_findings starts empty on every start. Anything
        # that recovered while the agent was restarting is invisible to them —
        # it was never in _last_findings, so it can never become stale. The
        # item stays open, critical, and wrong until it is archived 48 hours
        # later. Same reasoning as seeding _known_episodes above: restarting
        # the agent is not news, and it is not amnesia either.
        #
        # Only on a scan every enabled scanner ran and reported: a scanner that
        # failed, or was not scheduled this cycle, reported nothing, and its
        # items must not be read as "no longer reported" (only the owning
        # scanner resolves a finding). Until such a scan, reconciling waits.
        scan_complete = all(name in scanners_reporting for name in scheduled if name not in globally_disabled)
        if not self._inbox_reconciled and scan_complete:
            self._inbox_reconciled = True
            try:
                from ..inbox import _finding_corr_key, reconcile_open_items

                live_keys = {_finding_corr_key(f) for f in all_findings}
                reconciled = await asyncio.to_thread(reconcile_open_items, live_keys)
                if reconciled:
                    logger.info(
                        "Inbox reconcile: resolved %d item(s) whose condition is no longer reported",
                        reconciled,
                    )
            except Exception:
                logger.exception("Inbox reconciliation failed")

        # Answer proposals whose condition cleared on its own -- including
        # ones from before this finding's own resolution event, e.g. after an
        # agent restart wiped _last_findings out from under a still-pending
        # proposal. Once per scan, after _last_findings has settled for the
        # cycle, so this sees exactly what approve_fix would see right now.
        try:
            expired = await asyncio.to_thread(expire_orphaned_proposals)
            if expired:
                logger.info("Expired %d stale fix proposal(s) whose condition cleared on its own", expired)
        except Exception:
            logger.exception("Failed to expire orphaned fix proposals")

        # A verification verdict has a time horizon. A finding that is new this
        # scan but matches an action verified minutes ago is the same condition
        # coming back — downgrade that verdict and retract what was learned
        # from it, before this cycle's auto-fix spends another attempt on it.
        try:
            from .recurrence import process_recurrences

            await process_recurrences(self, new_findings + suppressed_new)
        except Exception:
            logger.exception("Recurrence processing failed")

        # Fixes that have now lasted the whole recurrence window become lessons.
        try:
            from .verification_pipeline import mature_verified

            await asyncio.to_thread(mature_verified)
        except Exception:
            logger.exception("Promoting matured learning candidates failed")

        # Track transient findings
        changed_noise: dict[str, int] = {}
        for key in stale_keys:
            if key in self_healed_keys:
                self._transient_counts[key] = self._transient_counts.get(key, 0) + 1
                changed_noise[key] = self._transient_counts[key]
            self._investigation_fingerprints.pop(key, None)
        if changed_noise:
            from .noise_store import save_counts

            asyncio.get_running_loop().run_in_executor(None, save_counts, changed_noise)

        if len(self._recent_fix_ids) > 500:
            self._recent_fix_ids = set(list(self._recent_fix_ids)[-500:])
        if len(self._transient_counts) > 1000:
            sorted_keys = sorted(self._transient_counts, key=lambda k: self._transient_counts[k], reverse=True)
            self._transient_counts = {k: self._transient_counts[k] for k in sorted_keys[:500]}
        if len(self._investigation_fingerprints) > 1000:
            self._investigation_fingerprints = {
                k: v for k, v in self._investigation_fingerprints.items() if k in self._last_findings
            }

        for f in new_findings:
            if "confidence" not in f:
                f["confidence"] = _estimate_finding_confidence(f)

        from ..context_bus import ContextEntry, get_context_bus

        bus = get_context_bus()
        for f in new_findings:
            if f.get("severity") == SEVERITY_CRITICAL:
                bus.publish(
                    ContextEntry(
                        source="monitor",
                        category="finding",
                        summary=f"Critical finding: {f.get('title', '')}",
                        details={"severity": f.get("severity"), "category": f.get("category")},
                        namespace=f.get("resources", [{}])[0].get("namespace", ""),
                        resources=f.get("resources", []),
                    )
                )

        # A restart empties _last_findings, so the first scan reports every
        # standing problem as new. Its UI broadcast is right (a fresh process
        # has to tell clients what stands); paging again is not. A critical
        # condition whose inbox item is still open was announced by the
        # process that opened it.
        already_announced: set[str] = set()
        if not self._first_scan_announced:
            self._first_scan_announced = True
            critical = [f for f in new_findings if f.get("severity") == SEVERITY_CRITICAL]
            if critical:
                already_announced = await asyncio.to_thread(_announced_before, critical)

        # Push new findings via broadcast (per-client scanner filtering applies)
        for f in new_findings:
            await self.broadcast(f)
            if f.get("severity") == SEVERITY_CRITICAL and f.get("id") not in already_announced:
                await _send_webhook(f)

        # Every finding still standing, including those whose scanner skipped
        # this cycle — a snapshot of only this cycle's output made the UI drop
        # standing findings from slower scanners between their runs.
        active_ids = [f["id"] for f in self._last_findings.values() if f.get("id")][:500]
        await self._broadcast_raw(
            {
                "type": "findings_snapshot",
                "activeIds": active_ids,
                "timestamp": _ts(),
            }
        )

        scan_duration = time.time() - scan_start
        scan_duration_ms = int(scan_duration * 1000)
        if _METRICS_AVAILABLE:
            SCAN_DURATION_SECONDS.set(scan_duration)
            ACTIVE_FINDINGS.set(len(self._last_findings))
            INVESTIGATION_BUDGET_MAX.set(get_settings().monitor.max_daily_investigations)
        await self._broadcast_raw(
            {
                "type": "monitor_status",
                # Every scanner that runs, not the eleven original ones.
                "activeWatches": [
                    s.meta.name for s in get_all_scanner_instances() if s.meta.name not in globally_disabled
                ],
                "lastScan": _ts(),
                "findingsCount": len(self._last_findings),
                "nextScan": _ts() + self.scan_interval * 1000,
            }
        )

        try:
            await get_monitor_repo().async_save_scan_run(
                scan_duration_ms, len(all_findings), json.dumps(scanner_results), self._session_id
            )
        except Exception:
            try:
                get_monitor_repo().save_scan_run(
                    scan_duration_ms, len(all_findings), json.dumps(scanner_results), self._session_id
                )
            except Exception as e:
                logger.debug("Failed to save scan run: %s", e, exc_info=True)

        await self._broadcast_raw(
            {
                "type": "scan_report",
                "scanId": self._scan_counter,
                "duration_ms": scan_duration_ms,
                "total_findings": len(all_findings),
                "scanners": scanner_results,
            }
        )

        logger.info(
            "Scan complete: %d total findings (%d new) in %.1fs",
            len(self._last_findings),
            len(new_findings),
            scan_duration,
        )

        await self.run_investigations(all_findings)

        # The last fix's verdict before the next fix: a fix that did not hold
        # is escalated (and the breaker holds) before auto-fix looks at the
        # same target again. With auto-fix first, a scan interval longer than
        # the fix cooldown let it repeat the fix the verdict was about to
        # reject.
        await self.process_verifications(all_findings)

        if self.remediation_enabled:
            await self.auto_fix(all_findings)

        # Escalations for fixes that did not hold resolve once their condition
        # has stayed gone for the recurrence window. _last_findings keeps the
        # standing findings of scanners that skipped or failed this scan, so a
        # key missing from it was resolved by its own scanner.
        try:
            from ..inbox import _finding_corr_key
            from .fix_escalation import resolve_held

            live_keys = {_finding_corr_key(f) for f in self._last_findings.values()}
            held = await asyncio.to_thread(resolve_held, live_keys)
            if held:
                logger.info("Resolved %d fix escalation(s) whose condition stayed gone", held)
        except Exception:
            logger.exception("Resolving held fix escalations failed")

        await self.process_handoffs()

        try:
            from ..inbox import bridge_finding_to_inbox

            for finding in new_findings:
                bridge_finding_to_inbox(finding)
        except Exception:
            logger.exception("Failed to bridge findings to inbox")

        try:
            from ..inbox import run_generator_cycle

            if self._generator_task is None or self._generator_task.done():
                self._generator_task = asyncio.create_task(asyncio.to_thread(run_generator_cycle))

                def _on_generator_done(t: asyncio.Task) -> None:
                    if t.cancelled():
                        return
                    exc = t.exception()
                    if exc:
                        logger.warning("Inbox generator cycle failed: %s", exc)

                self._generator_task.add_done_callback(_on_generator_done)
        except Exception:
            logger.exception("Failed to start inbox generator cycle")

        await self._run_flywheel()

    # ── Flywheel ──────────────────────────────────────────────────────────

    async def _run_flywheel(self) -> None:
        from .flywheel import run_flywheel

        await run_flywheel(self)

    # ── Handoffs ──────────────────────────────────────────────────────────

    async def process_handoffs(self) -> None:
        from .handoff_processor import process_handoffs

        await process_handoffs(self)

    # ── Main loop ─────────────────────────────────────────────────────────

    def ensure_running(self) -> None:
        """Start the scan loop if none is running. Safe to call from every client."""
        if self.running:
            return
        self.running = True  # before the task starts, so a second caller does not start another
        self._loop_task = asyncio.create_task(self.run_loop())

    async def run_loop(self) -> None:
        """Main monitor loop — scan periodically until stopped."""
        self.running = True
        # Lets code on worker threads (the inbox) broadcast to subscribers.
        self._loop = asyncio.get_running_loop()
        first = True

        while self.running:
            try:
                # The first scan is inside the try too: an error in it ended
                # the loop with ``running`` still True, so nothing restarted it.
                if not first:
                    await asyncio.sleep(self.scan_interval)
                first = False
                if self.running:
                    await self.run_scan()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Monitor loop error: %s", e)
                await asyncio.sleep(30)


# ── Module-level singleton ────────────────────────────────────────────────

_cluster_monitor: ClusterMonitor | None = None
_cluster_monitor_lock = asyncio.Lock()


async def get_cluster_monitor() -> ClusterMonitor:
    """Get or create the singleton ClusterMonitor instance."""
    global _cluster_monitor
    if _cluster_monitor is None:
        async with _cluster_monitor_lock:
            if _cluster_monitor is None:
                _cluster_monitor = ClusterMonitor()
    return _cluster_monitor


def get_cluster_monitor_sync() -> ClusterMonitor | None:
    """Get the singleton ClusterMonitor if it exists (non-async, no creation)."""
    return _cluster_monitor


def broadcast_threadsafe(message: dict) -> bool:
    """Send a message to every monitor subscriber, from any thread.

    REST handlers and worker threads change state the UI shows (inbox items,
    approved fixes) without being on the monitor's event loop. Returns False
    when no monitor loop is running, which is not an error: nobody is listening.
    """
    monitor = _cluster_monitor
    loop = getattr(monitor, "_loop", None) if monitor is not None else None
    if monitor is None or loop is None or loop.is_closed():
        return False
    asyncio.run_coroutine_threadsafe(monitor._broadcast_raw(message), loop)
    return True


def reset_cluster_monitor() -> None:
    """Reset the singleton (for testing)."""
    global _cluster_monitor
    _cluster_monitor = None
