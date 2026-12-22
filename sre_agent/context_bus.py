"""Shared context bus for cross-agent communication.

Allows the Monitor, SRE Agent, and Security Agent to share recent
findings, investigations, fixes, and diagnoses so each component
can make better-informed decisions.

Storage is database-backed via the Database abstraction, with an
in-memory fallback for the publish path protected by a thread lock.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field

from .request_context import ANONYMOUS

logger = logging.getLogger("pulse_agent.context_bus")


@dataclass
class ContextEntry:
    source: str  # 'monitor', 'sre_agent', 'security_agent'
    category: str  # 'finding', 'investigation', 'fix', 'diagnosis', 'user_resolution', 'verification'
    summary: str
    details: dict
    timestamp: float = field(default_factory=time.time)
    namespace: str = ""
    resources: list = field(default_factory=list)
    parallel_task_id: str = ""
    # The person whose chat this came from. Their tools read the cluster with
    # their permissions, so only they get it back. "" = the monitor's, shared.
    owner: str = ""


class ContextBus:
    """Shared context between Monitor, SRE Agent, and Security Agent."""

    _BUFFER_TTL = 300  # 5 minutes — evict unflushed buffers after this

    def __init__(self, max_entries: int = 100, ttl_seconds: int = 3600):
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._buffers: dict[str, list[ContextEntry]] = {}
        self._buffer_timestamps: dict[str, float] = {}

    def _evict_stale_buffers(self) -> None:
        """Remove buffers older than _BUFFER_TTL. Must be called under self._lock."""
        now = time.time()
        stale = [k for k, ts in self._buffer_timestamps.items() if now - ts > self._BUFFER_TTL]
        for k in stale:
            self._buffers.pop(k, None)
            self._buffer_timestamps.pop(k, None)
        if stale:
            logger.info("Evicted %d stale context bus buffers", len(stale))

    def start_buffering(self, task_id: str) -> None:
        """Begin buffering entries for a parallel task."""
        with self._lock:
            self._evict_stale_buffers()
            self._buffers[task_id] = []
            self._buffer_timestamps[task_id] = time.time()

    def flush_buffer(self, task_id: str) -> None:
        """Flush buffered entries for a parallel task to the database."""
        with self._lock:
            entries = self._buffers.pop(task_id, [])
            self._buffer_timestamps.pop(task_id, None)
        for entry in entries:
            entry.parallel_task_id = ""
            self.publish(entry)

    def publish(self, entry: ContextEntry) -> None:
        """Publish a context entry from any agent."""
        if entry.parallel_task_id:
            with self._lock:
                if entry.parallel_task_id in self._buffers:
                    self._buffers[entry.parallel_task_id].append(entry)
                    return
        try:
            from .repositories import get_context_bus_repo

            repo = get_context_bus_repo()
            repo.ensure_tables()
            timestamp_ms = int(entry.timestamp * 1000)
            repo.insert_entry(
                entry.source,
                entry.category,
                entry.summary,
                json.dumps(entry.details),
                timestamp_ms,
                entry.namespace,
                json.dumps(entry.resources),
                entry.owner,
            )
            repo.prune_old_entries(self._max_entries)
            repo.commit()
        except Exception as e:
            logger.warning("Failed to publish context entry: %s", e)

    def get_context_for(
        self, namespace: str = "", category: str = "", limit: int = 5, viewer: str = ""
    ) -> list[ContextEntry]:
        """Recent entries: the shared ones, plus ``viewer``'s own."""
        try:
            from .repositories import get_context_bus_repo

            repo = get_context_bus_repo()
            repo.ensure_tables()
            now_ms = int(time.time() * 1000)
            cutoff_ms = now_ms - self._ttl * 1000

            where_parts = ["timestamp > ?", "owner IN ('', ?)"]
            params: list = [cutoff_ms, "" if viewer == ANONYMOUS else viewer]

            if namespace:
                where_parts.append("(namespace = ? OR namespace = '')")
                params.append(namespace)
            if category:
                where_parts.append("category = ?")
                params.append(category)

            where = " AND ".join(where_parts)
            rows = repo.fetch_entries(where, tuple(params), limit)

            entries = []
            for r in rows:
                details = r["details"]
                if isinstance(details, str):
                    try:
                        details = json.loads(details)
                    except Exception:
                        details = {}
                resources = r["resources"]
                if isinstance(resources, str):
                    try:
                        resources = json.loads(resources)
                    except Exception:
                        resources = []
                entries.append(
                    ContextEntry(
                        source=r["source"],
                        category=r["category"],
                        summary=r["summary"],
                        details=details,
                        timestamp=r["timestamp"] / 1000.0,
                        namespace=r["namespace"],
                        resources=resources,
                        owner=r["owner"],
                    )
                )
            return entries
        except Exception as e:
            logger.warning("Failed to get context entries: %s", e)
            return []

    def build_context_prompt(self, namespace: str = "", limit: int = 5, viewer: str = "") -> str:
        """Build a context injection string for ``viewer``'s system prompt."""
        entries = self.get_context_for(namespace=namespace, limit=limit, viewer=viewer)
        if not entries:
            return ""
        lines = ["## Recent Agent Activity (shared context)"]
        for e in entries:
            age = int(time.time() - e.timestamp)
            age_str = f"{age}s ago" if age < 60 else f"{age // 60}m ago"
            lines.append(f"- [{e.source}] {e.summary} ({age_str})")
            if e.details.get("suspected_cause"):
                lines.append(f"  Suspected cause: {e.details['suspected_cause']}")
            if e.details.get("fix_applied"):
                lines.append(f"  Fix applied: {e.details['fix_applied']}")
        return "\n".join(lines)


# Singleton
_bus = ContextBus()


def get_context_bus() -> ContextBus:
    return _bus
