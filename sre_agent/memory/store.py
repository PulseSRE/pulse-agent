"""Database-backed persistence for the self-improving agent."""

from __future__ import annotations

import functools
import json
import logging
from datetime import UTC, datetime
from typing import ClassVar

from .. import db_schema
from ..db import Database

logger = logging.getLogger("pulse_agent")


def db_safe(default=None):
    """Decorator that catches database errors and returns a default value."""

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            try:
                return fn(self, *args, **kwargs)
            except Exception as e:
                logger.error("Database error in %s: %s", fn.__name__, type(e).__name__)
                try:
                    from ..error_tracker import get_tracker
                    from ..errors import ToolError

                    get_tracker().record(
                        ToolError(
                            message=f"Memory system error: {type(e).__name__}",
                            category="server",
                            operation=f"memory.{fn.__name__}",
                        )
                    )
                except Exception:
                    logger.debug("Suppressed exception", exc_info=True)
                return default

        return wrapper

    return decorator


_STORE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_incidents_keywords ON incidents(query_keywords);
CREATE INDEX IF NOT EXISTS idx_incidents_error_type ON incidents(error_type);
CREATE INDEX IF NOT EXISTS idx_runbooks_keywords ON runbooks(trigger_keywords);
CREATE INDEX IF NOT EXISTS idx_patterns_keywords ON patterns(keywords);
"""

SCHEMA = (
    db_schema.INCIDENTS_SCHEMA
    + db_schema.RUNBOOKS_SCHEMA
    + db_schema.PATTERNS_SCHEMA
    + db_schema.METRICS_SCHEMA
    + _STORE_INDEXES
)

_STOP_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "from",
        "it",
        "this",
        "that",
        "what",
        "why",
        "how",
        "can",
        "do",
        "does",
        "my",
        "me",
        "i",
        "all",
        "and",
        "or",
        "not",
        "no",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
    }
)


def extract_keywords(text: str) -> str:
    """Extract searchable keywords from text.

    Filters out JSON/markdown artifacts, tool IDs, and non-word tokens.
    """
    import re

    # Strip JSON-like content (tool_result blocks, UUIDs)
    cleaned = re.sub(r"\{[^}]*\}", "", text)
    cleaned = re.sub(r"toolu_[a-zA-Z0-9_]+", "", cleaned)
    cleaned = re.sub(r"[*#`_\[\]|]+", " ", cleaned)  # strip markdown

    words = cleaned.lower().split()
    keywords = []
    for w in words:
        w = w.strip("?.,!\"'()[]{}:;/\\")
        if not w or len(w) < 2 or len(w) > 40:
            continue
        if w in _STOP_WORDS:
            continue
        if not re.match(r"^[a-z0-9-]+$", w):
            continue
        keywords.append(w)
    return " ".join(keywords[:20])


def _viewer(viewer: str | None) -> str:
    from ..request_context import get_current_user

    return viewer or get_current_user() or ""


class IncidentStore:
    """Database-backed persistence for incidents, runbooks, patterns, and metrics."""

    def __init__(self, db_path: str | None = None, db: Database | None = None):
        if db is not None:
            self.db = db
        else:
            from ..db import get_database

            if db_path:
                self.db = Database(db_path)
            else:
                self.db = get_database()
        self.db.executescript(SCHEMA)

    @db_safe(default=-1)
    def record_incident(
        self,
        query: str,
        tool_sequence: list[dict],
        resolution: str,
        outcome: str = "unknown",
        namespace: str = "",
        resource_type: str = "",
        error_type: str = "",
        tool_count: int = 0,
        rejected_tools: int = 0,
        duration_seconds: float = 0,
        score: float = 0,
        owner: str = "",
    ) -> int:
        """``owner`` is the person whose chat this was; "" shares it with everyone."""
        keywords = extract_keywords(query)
        cur = self.db.execute(
            """INSERT INTO incidents (timestamp, query, query_keywords, tool_sequence,
               resolution, outcome, namespace, resource_type, error_type,
               tool_count, rejected_tools, duration_seconds, score, owner)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               RETURNING id""",
            (
                datetime.now(UTC).isoformat(),
                query,
                keywords,
                json.dumps(tool_sequence),
                resolution[:2000],
                outcome,
                namespace,
                resource_type,
                error_type,
                tool_count,
                rejected_tools,
                duration_seconds,
                score,
                owner,
            ),
        )
        row = cur.fetchone()
        self.db.commit()
        return row[0] if row else -1

    @db_safe(default=None)
    def update_incident_outcome(self, incident_id: int, outcome: str, score: float) -> None:
        self.db.execute("UPDATE incidents SET outcome = ?, score = ? WHERE id = ?", (outcome, score, incident_id))
        self.db.commit()

    @db_safe(default=None)
    def mark_recent_autofix_regressed(self, error_type: str, namespace: str = "") -> int | None:
        """Demote the auto-learned incident whose verified fix did not hold.

        The verification pipeline stores auto-fix incidents as confirmed
        ("resolved", score 0.8) the moment the health gate passes. When the
        same condition recurs, that record is teaching the wrong lesson:
        retrieval ranks by score, so a fix that only held for eight minutes
        keeps being recommended as the thing that worked. Flip the most recent
        matching record to "regressed" with a score low enough that
        search_low_score_incidents surfaces it as an anti-pattern instead.

        Returns the demoted incident id, or None when nothing matched.
        """
        row = self.db.fetchone(
            "SELECT id FROM incidents WHERE query LIKE 'Auto-fix for %' AND error_type = ? "
            "AND (namespace = ? OR ? = '') AND outcome = 'resolved' ORDER BY id DESC LIMIT 1",
            (error_type, namespace, namespace),
        )
        if not row:
            return None
        self.db.execute(
            "UPDATE incidents SET outcome = 'regressed', score = 0.3 WHERE id = ?",
            (row["id"],),
        )
        self.db.commit()
        return row["id"]

    @db_safe(default=0)
    def record_runbook_failure(self, source_incident_id: int) -> int:
        """Count a failure against the runbook a now-regressed incident produced."""
        cur = self.db.execute(
            "UPDATE runbooks SET failure_count = failure_count + 1 WHERE source_incident_id = ?",
            (source_incident_id,),
        )
        self.db.commit()
        return getattr(cur, "rowcount", 0)

    @db_safe(default=[])
    def search_incidents(self, query: str, limit: int = 5, viewer: str | None = None) -> list[dict]:
        """Similar incidents ``viewer`` may see: shared ones and their own chats.

        Defaults to the person this chat turn is for.
        """
        from .retrieval import _tfidf_similarity

        incidents = self.db.fetchall(
            "SELECT * FROM incidents WHERE owner IN ('', ?) ORDER BY timestamp DESC LIMIT 200", (_viewer(viewer),)
        )
        if not incidents:
            return []
        documents = [f"{inc['query']} {inc['resolution']}" for inc in incidents]
        scores = _tfidf_similarity(query, documents)

        ranked = sorted(
            zip(scores, incidents),
            key=lambda x: (-x[0], -x[1].get("score", 0)),
        )
        return [inc for sim, inc in ranked if sim > 0.1][:limit]

    @db_safe(default=[])
    def search_low_score_incidents(
        self, query: str, threshold: float = 0.4, limit: int = 2, viewer: str | None = None
    ) -> list[dict]:
        """Find similar incidents with low scores to surface anti-patterns."""
        from .retrieval import _tfidf_similarity

        incidents = self.db.fetchall(
            "SELECT * FROM incidents WHERE score < ? AND score > 0 AND owner IN ('', ?) "
            "ORDER BY timestamp DESC LIMIT 200",
            (threshold, _viewer(viewer)),
        )
        if not incidents:
            return []
        documents = [f"{inc['query']} {inc['resolution']}" for inc in incidents]
        scores = _tfidf_similarity(query, documents)

        ranked = sorted(
            zip(scores, incidents),
            key=lambda x: (-x[0],),
        )
        return [inc for sim, inc in ranked if sim > 0.1][:limit]

    def save_runbook(
        self,
        name: str,
        description: str,
        trigger_keywords: str,
        tool_sequence: list[dict],
        source_incident_id: int | None = None,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        # Check for existing runbook with same name — update instead of duplicating
        existing = self.db.fetchone("SELECT id, success_count FROM runbooks WHERE name = ?", (name,))
        if existing:
            self.db.execute(
                "UPDATE runbooks SET tool_sequence = ?, updated_at = ?, success_count = success_count + 1 WHERE id = ?",
                (json.dumps(tool_sequence), now, existing["id"]),
            )
            self.db.commit()
            return existing["id"]
        cur = self.db.execute(
            """INSERT INTO runbooks (name, description, trigger_keywords, tool_sequence,
               created_at, updated_at, source_incident_id)
               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (name, description, trigger_keywords, json.dumps(tool_sequence), now, now, source_incident_id),
        )
        row = cur.fetchone()
        self.db.commit()
        return row[0] if row else -1

    @db_safe(default=[])
    def find_runbooks(self, query: str, limit: int = 3) -> list[dict]:
        keywords = extract_keywords(query).split()
        if not keywords:
            return []
        conditions = " OR ".join(["trigger_keywords LIKE ?"] * len(keywords))
        params = [f"%{kw}%" for kw in keywords]
        # Net score, not gross: a runbook whose fix keeps recurring must sink
        # below one that has actually held, however many times it "succeeded"
        # before each recurrence was detected.
        return self.db.fetchall(
            f"""SELECT * FROM runbooks WHERE ({conditions})
                ORDER BY success_count - failure_count DESC LIMIT ?""",
            tuple(params + [limit]),
        )

    def list_runbooks(self, limit: int = 10) -> list[dict]:
        return self.db.fetchall("SELECT * FROM runbooks ORDER BY success_count DESC LIMIT ?", (limit,))

    def record_pattern(
        self, pattern_type: str, description: str, keywords: str, incident_ids: list[int], metadata: dict | None = None
    ) -> int:
        now = datetime.now(UTC).isoformat()
        cur = self.db.execute(
            """INSERT INTO patterns (pattern_type, description, keywords,
               incident_ids, last_seen, first_seen, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (pattern_type, description, keywords, json.dumps(incident_ids), now, now, json.dumps(metadata or {})),
        )
        row = cur.fetchone()
        self.db.commit()
        return row[0] if row else -1

    def list_patterns(self, limit: int = 10) -> list[dict]:
        return self.db.fetchall("SELECT * FROM patterns ORDER BY frequency DESC, last_seen DESC LIMIT ?", (limit,))

    def search_patterns(self, query: str, limit: int = 3) -> list[dict]:
        keywords = extract_keywords(query).split()
        if not keywords:
            return []
        conditions = " OR ".join(["keywords LIKE ?"] * len(keywords))
        params = [f"%{kw}%" for kw in keywords]
        return self.db.fetchall(
            f"SELECT * FROM patterns WHERE ({conditions}) ORDER BY frequency DESC LIMIT ?", tuple(params + [limit])
        )

    _FORGETTABLE: ClassVar[frozenset[str]] = frozenset({"runbooks", "patterns", "incidents"})

    def forget(self, table: str, row_id: int) -> bool:
        """Delete one learned row an operator has judged wrong.

        Memory that can only accumulate cannot be corrected: a runbook learned
        from a bad turn keeps being injected into every matching prompt until
        it ages out, which for runbooks is never.
        """
        if table not in self._FORGETTABLE:
            raise ValueError(f"not a memory table: {table}")
        cur = self.db.execute(f"DELETE FROM {table} WHERE id = ?", (int(row_id),))
        self.db.commit()
        return bool(getattr(cur, "rowcount", 0))

    @db_safe(default=None)
    def record_metric(self, metric_name: str, value: float, window: str = "session") -> None:
        self.db.execute(
            "INSERT INTO metrics (timestamp, metric_name, value, time_window) VALUES (?, ?, ?, ?)",
            (datetime.now(UTC).isoformat(), metric_name, value, window),
        )
        self.db.commit()

    def get_metrics_summary(self) -> dict:
        rows = self.db.fetchall(
            "SELECT metric_name, AVG(value) as avg, COUNT(*) as count FROM metrics GROUP BY metric_name"
        )
        return {r["metric_name"]: {"avg": r["avg"], "count": r["count"]} for r in rows}

    def get_incident_count(self) -> int:
        row = self.db.fetchone("SELECT COUNT(*) as c FROM incidents")
        return row["c"] if row else 0

    @db_safe(default=[])
    def export_runbooks(self) -> list[dict]:
        """Export all learned runbooks as JSON-serialisable dicts."""
        rows = self.db.fetchall(
            "SELECT name, description, trigger_keywords, tool_sequence, "
            "success_count, failure_count, created_at, updated_at FROM runbooks"
        )
        return [
            {
                "name": r["name"],
                "description": r["description"],
                "trigger_keywords": r["trigger_keywords"],
                "tool_sequence": json.loads(r["tool_sequence"]),
                "success_count": r["success_count"],
                "failure_count": r["failure_count"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    @db_safe(default=0)
    def import_runbooks(self, runbooks: list[dict]) -> int:
        """Import runbooks from JSON. Skips duplicates by name. Returns count imported."""
        existing_names = {r["name"] for r in self.db.fetchall("SELECT name FROM runbooks")}
        imported = 0
        now = datetime.now(UTC).isoformat()
        for rb in runbooks:
            name = rb.get("name", "")
            if not name or name in existing_names:
                continue
            tool_seq = rb.get("tool_sequence", [])
            self.db.execute(
                """INSERT INTO runbooks (name, description, trigger_keywords, tool_sequence,
                   success_count, failure_count, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    name,
                    rb.get("description", ""),
                    rb.get("trigger_keywords", ""),
                    json.dumps(tool_seq),
                    rb.get("success_count", 1),
                    rb.get("failure_count", 0),
                    rb.get("created_at", now),
                    now,
                ),
            )
            existing_names.add(name)
            imported += 1
        self.db.commit()
        return imported

    @db_safe(default=[])
    def export_patterns(self) -> list[dict]:
        """Export all detected patterns as JSON-serialisable dicts."""
        rows = self.db.fetchall(
            "SELECT pattern_type, description, keywords, incident_ids, "
            "frequency, first_seen, last_seen, metadata FROM patterns"
        )
        return [
            {
                "pattern_type": r["pattern_type"],
                "description": r["description"],
                "keywords": r["keywords"],
                "incident_ids": json.loads(r["incident_ids"]),
                "frequency": r["frequency"],
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
                "metadata": json.loads(r["metadata"]),
            }
            for r in rows
        ]

    @db_safe(default=0)
    def import_patterns(self, patterns: list[dict]) -> int:
        """Import patterns from JSON. Skips duplicates by description. Returns count imported."""
        existing_descs = {r["description"] for r in self.db.fetchall("SELECT description FROM patterns")}
        imported = 0
        now = datetime.now(UTC).isoformat()
        for pat in patterns:
            desc = pat.get("description", "")
            if not desc or desc in existing_descs:
                continue
            self.db.execute(
                """INSERT INTO patterns (pattern_type, description, keywords,
                   incident_ids, frequency, first_seen, last_seen, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    pat.get("pattern_type", "imported"),
                    desc,
                    pat.get("keywords", ""),
                    json.dumps(pat.get("incident_ids", [])),
                    pat.get("frequency", 1),
                    pat.get("first_seen", now),
                    now,
                    json.dumps(pat.get("metadata", {})),
                ),
            )
            existing_descs.add(desc)
            imported += 1
        self.db.commit()
        return imported

    def cleanup(self, max_age_days: int = 90) -> int:
        """Delete incidents older than max_age_days. Returns number of deleted rows."""
        cutoff = datetime.now(UTC)
        # SQLite datetime comparison: timestamps stored as ISO strings
        from datetime import timedelta

        cutoff_str = (cutoff - timedelta(days=max_age_days)).isoformat()
        cur = self.db.execute("DELETE FROM incidents WHERE timestamp < ?", (cutoff_str,))
        # Clean up orphaned metrics too
        self.db.execute("DELETE FROM metrics WHERE timestamp < ?", (cutoff_str,))
        self.db.commit()
        return cur.rowcount

    @db_safe(default={})
    def get_accuracy_stats(self, days: int = 30) -> dict:
        """Get accuracy statistics from incidents and runbooks.

        Args:
            days: Number of days to look back (1-365)

        Returns:
            dict with avg_quality_score, quality_trend, anti_patterns, learning stats
        """
        from datetime import timedelta

        # Calculate cutoff timestamps (SQLite datetime comparison)
        now = datetime.now(UTC)
        cutoff = (now - timedelta(days=days)).isoformat()
        prev_period_cutoff = (now - timedelta(days=days * 2)).isoformat()
        month_ago = (now - timedelta(days=30)).isoformat()

        # Get average quality score for current period
        current_row = self.db.fetchone(
            "SELECT AVG(score) as avg_score FROM incidents WHERE score > 0 AND timestamp >= ?",
            (cutoff,),
        )
        avg_quality_score = round(current_row["avg_score"], 2) if current_row and current_row["avg_score"] else 0.0

        # Get average quality score for previous period (for trend)
        prev_row = self.db.fetchone(
            "SELECT AVG(score) as avg_score FROM incidents WHERE score > 0 AND timestamp >= ? AND timestamp < ?",
            (prev_period_cutoff, cutoff),
        )
        prev_avg = prev_row["avg_score"] if prev_row and prev_row["avg_score"] else 0.0

        prev_avg = round(prev_avg, 2) if prev_avg else 0.0
        quality_trend = {
            "current": avg_quality_score,
            "previous": prev_avg,
            "delta": round(avg_quality_score - prev_avg, 3),
        }

        # Get anti-patterns: low-score incidents grouped by error_type and namespace
        anti_patterns = []
        anti_pattern_rows = self.db.fetchall(
            """SELECT error_type, namespace, COUNT(*) as count
               FROM incidents
               WHERE score < 0.4 AND score > 0 AND timestamp >= ?
               GROUP BY error_type, namespace
               HAVING COUNT(*) >= 2
               ORDER BY count DESC
               LIMIT 10""",
            (cutoff,),
        )

        for row in anti_pattern_rows:
            anti_patterns.append(
                {
                    "error_type": row["error_type"] or "unknown",
                    "namespace": row["namespace"] or "cluster-wide",
                    "count": row["count"],
                }
            )

        # Get learning stats
        runbook_count_row = self.db.fetchone("SELECT COUNT(*) as cnt FROM runbooks")
        runbook_count = runbook_count_row["cnt"] if runbook_count_row else 0

        # Calculate runbook success rate
        success_row = self.db.fetchone(
            "SELECT SUM(success_count) as success, SUM(failure_count) as failure FROM runbooks"
        )
        total_success = success_row["success"] if success_row and success_row["success"] else 0
        total_failure = success_row["failure"] if success_row and success_row["failure"] else 0
        total_runs = total_success + total_failure
        success_rate = round(total_success / total_runs, 2) if total_runs > 0 else 0.0

        # Get pattern stats
        pattern_count_row = self.db.fetchone("SELECT COUNT(*) as cnt FROM patterns")
        pattern_count = pattern_count_row["cnt"] if pattern_count_row else 0

        pattern_types_rows = self.db.fetchall(
            "SELECT pattern_type, COUNT(*) as cnt FROM patterns GROUP BY pattern_type ORDER BY cnt DESC LIMIT 5"
        )
        pattern_types = [{"type": r["pattern_type"], "count": r["cnt"]} for r in pattern_types_rows]

        # Get new runbooks this month
        new_runbooks_row = self.db.fetchone(
            "SELECT COUNT(*) as cnt FROM runbooks WHERE created_at >= ?",
            (month_ago,),
        )
        new_runbooks_this_month = new_runbooks_row["cnt"] if new_runbooks_row else 0

        return {
            "avg_quality_score": avg_quality_score,
            "quality_trend": quality_trend,
            "anti_patterns": anti_patterns,
            "learning": {
                "runbook_count": runbook_count,
                "success_rate": success_rate,
                "pattern_count": pattern_count,
                "pattern_types": pattern_types,
                "new_runbooks_this_month": new_runbooks_this_month,
            },
        }

    def close(self):
        self.db.close()
