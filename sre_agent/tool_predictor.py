"""Adaptive tool selection engine — learns which tools to offer per query.

Three-tier prediction:
1. TF-IDF token scoring (hot path, zero cost, sub-ms)
2. LLM picker (cold-start fallback; its picks are not learned as hits)
3. Chain bigrams + co-occurrence (mid-turn expansion)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from itertools import combinations

logger = logging.getLogger("pulse_agent.tool_predictor")

_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "in",
        "my",
        "me",
        "can",
        "you",
        "please",
        "what",
        "is",
        "are",
        "do",
        "how",
        "this",
        "that",
        "it",
        "for",
        "to",
        "of",
        "and",
        "or",
        "show",
        "tell",
        "get",
        "why",
        "with",
        "all",
        "about",
        "i",
        "need",
        "want",
        "help",
        "check",
        "look",
        "at",
        "on",
        "from",
        "be",
        "been",
        "being",
        "has",
        "have",
        "had",
        "was",
        "were",
        "will",
        "would",
        "could",
        "should",
        "does",
        "did",
        "just",
        "also",
        "some",
        "if",
        "so",
        "but",
        "not",
        "no",
        "there",
        "their",
        "they",
        "them",
        "its",
        "any",
        "more",
        "very",
        "too",
        "into",
        "up",
        "out",
    }
)

_TOKEN_REGEX = re.compile(r"[^a-z0-9_-]+")


def extract_tokens(query: str) -> list[str]:
    """Tokenize query into meaningful tokens for TF-IDF tool prediction.

    Rules:
    - Lowercase input
    - Split on whitespace + punctuation using regex [^a-z0-9_-]+
    - Drop stopwords
    - Keep K8s compound terms intact (e.g., "crashloopbackoff")
    - Generate bigrams from consecutive non-stopword tokens
    - Deduplicate tokens
    - Return empty list for empty/whitespace-only input

    Args:
        query: User query string

    Returns:
        List of unique tokens (unigrams + bigrams)
    """
    if not query or not query.strip():
        return []

    # Lowercase and split
    normalized = query.lower()
    unigrams = [token for token in _TOKEN_REGEX.split(normalized) if token]

    # Filter stopwords
    filtered = [token for token in unigrams if token not in _STOPWORDS]

    # Generate bigrams from consecutive non-stopword tokens
    bigrams = []
    for i in range(len(filtered) - 1):
        bigrams.append(f"{filtered[i]} {filtered[i + 1]}")

    # Combine and deduplicate
    all_tokens = filtered + bigrams
    return list(dict.fromkeys(all_tokens))  # Preserves order while deduplicating


def _get_db():
    """Get database connection. Separate function for easy mocking."""
    from .repositories import get_tool_usage_repo

    return get_tool_usage_repo().db


def learn(
    *,
    query: str,
    tools_called: list[str],
    tools_offered: list[str],
) -> None:
    """Record a completed turn to update predictions and co-occurrence.

    Fire-and-forget: swallows all exceptions.
    """
    if not tools_called:
        return

    try:
        db = _get_db()
        tokens = extract_tokens(query)
        if not tokens:
            return

        called_set = set(tools_called)
        not_called = set(tools_offered) - called_set

        # Positive signals: tokens x tools_called
        for token in tokens:
            for tool in tools_called:
                db.execute(
                    "INSERT INTO tool_predictions (token, tool_name, score, hit_count, miss_count, last_seen) "
                    "VALUES (%s, %s, 1.0, 1, 0, NOW()) "
                    "ON CONFLICT (token, tool_name) DO UPDATE SET "
                    "score = tool_predictions.score + 1.0, "
                    "hit_count = tool_predictions.hit_count + 1, "
                    "last_seen = NOW()",
                    (token, tool),
                )

        # Negative signals: tokens x tools_not_called
        for token in tokens:
            for tool in not_called:
                db.execute(
                    "INSERT INTO tool_predictions (token, tool_name, score, hit_count, miss_count, last_seen) "
                    "VALUES (%s, %s, 0.0, 0, 1, NOW()) "
                    "ON CONFLICT (token, tool_name) DO UPDATE SET "
                    # Not last_seen: that marks when a pairing last proved
                    # useful. Refreshing it on misses meant a pairing that
                    # only ever missed was never old enough to prune.
                    "miss_count = tool_predictions.miss_count + 1",
                    (token, tool),
                )

        # Co-occurrence: pairs of tools called together
        for tool_a, tool_b in combinations(sorted(tools_called), 2):
            db.execute(
                "INSERT INTO tool_cooccurrence (tool_a, tool_b, frequency) "
                "VALUES (%s, %s, 1) "
                "ON CONFLICT (tool_a, tool_b) DO UPDATE SET "
                "frequency = tool_cooccurrence.frequency + 1",
                (tool_a, tool_b),
            )

        db.commit()
    except Exception:
        logger.debug("Failed to record tool predictions", exc_info=True)


_CONFIDENCE_THRESHOLD = 5  # min total hit_count to trust TF-IDF


@dataclass
class PredictionResult:
    """Result of tool prediction."""

    tools: list[str] = field(default_factory=list)
    confidence: str = "low"  # "high" or "low"
    source: str = "none"  # "tfidf", "llm", "category", "none"


def predict_tools(query: str, *, top_k: int = 10) -> PredictionResult:
    """Predict which tools are most relevant for a query using TF-IDF scoring.

    Returns a PredictionResult with the predicted tool names and confidence level.
    """
    tokens = extract_tokens(query)
    if not tokens:
        return PredictionResult()

    try:
        db = _get_db()
    except Exception:
        return PredictionResult()

    placeholders = ", ".join(["%s"] * len(tokens))

    try:
        rows = db.fetchall(
            f"SELECT tool_name, "
            f"SUM(score - miss_count * 0.3) AS total_score, "
            f"SUM(hit_count) AS total_hits "
            f"FROM tool_predictions "
            f"WHERE token IN ({placeholders}) "
            f"GROUP BY tool_name "
            f"HAVING SUM(score - miss_count * 0.3) > 0 "
            f"ORDER BY total_score DESC "
            f"LIMIT %s",
            (*tokens, top_k),
        )
    except Exception:
        logger.debug("TF-IDF lookup failed", exc_info=True)
        return PredictionResult()

    if not rows:
        return PredictionResult()

    max_hits = max(r["total_hits"] for r in rows)
    if max_hits < _CONFIDENCE_THRESHOLD:
        return PredictionResult(confidence="low")

    predicted = list(dict.fromkeys(r["tool_name"] for r in rows))

    # Co-occurrence expansion
    predicted_set = set(predicted)
    expanded = _expand_cooccurrence(db, predicted, top_k)
    final = predicted + [t for t in expanded if t not in predicted_set]

    return PredictionResult(tools=final[: top_k + 5], confidence="high", source="tfidf")


def _expand_cooccurrence(db, tools: list[str], limit: int = 5) -> list[str]:
    """Find tools that frequently co-occur with the predicted set."""
    if not tools:
        return []

    placeholders = ", ".join(["%s"] * len(tools))
    try:
        # Pairs are stored once, alphabetically (tool_a < tool_b). Expanding
        # only from tool_a meant a partner that sorts first was never found.
        rows = db.fetchall(
            f"SELECT partner, SUM(frequency) AS frequency FROM ("
            f"  SELECT tool_b AS partner, frequency FROM tool_cooccurrence WHERE tool_a IN ({placeholders})"
            f"  UNION ALL"
            f"  SELECT tool_a AS partner, frequency FROM tool_cooccurrence WHERE tool_b IN ({placeholders})"
            f") pairs WHERE partner NOT IN ({placeholders}) "
            f"GROUP BY partner "
            f"ORDER BY frequency DESC LIMIT %s",
            (*tools, *tools, *tools, limit),
        )
        return [r["partner"] for r in rows]
    except Exception:
        return []


def llm_pick_tools(
    *,
    query: str,
    tool_names: list[str],
    top_k: int = 10,
) -> list[str]:
    """Use Haiku to pick the most relevant tools for a query.

    Sends only tool names (~200 tokens), not full schemas.
    Returns validated tool names (filtered against tool_names).
    """
    try:
        from .agent import borrow_client
        from .config import configured_model

        with borrow_client() as client:
            tool_list = ", ".join(tool_names)

            response = client.messages.create(
                model=configured_model(),
                max_tokens=200,
                messages=[{"role": "user", "content": query}],
                system=(
                    f"You are a tool selector. Given a user query about Kubernetes/OpenShift, "
                    f"pick the {top_k} most relevant tools from this list:\n{tool_list}\n\n"
                    f"Reply with ONLY comma-separated tool names, nothing else."
                ),
            )

        raw = next((b.text for b in response.content if getattr(b, "text", None) is not None), "").strip()
        valid_set = set(tool_names)
        picked = [t.strip() for t in raw.split(",") if t.strip() in valid_set]
        return picked[:top_k]

    except Exception:
        logger.debug("LLM tool picker failed", exc_info=True)
        return []


# What adaptive selection guarantees regardless of what it predicts. This is a
# deliberately smaller set than skill_loader.ALWAYS_INCLUDE, which only scopes the
# candidate pool — anything that must survive prediction has to be named here too,
# or it is filtered straight back out. See test_discovery_tools_survive_selection.
ALWAYS_INCLUDE_SLIM = {
    "list_pods",
    "get_events",
    "namespace_summary",
    # The progressive-disclosure index. If the agent is not offered these it
    # cannot discover that a better-suited skill exists, which is the entire
    # mechanism — so they are guaranteed rather than predicted.
    "skill_search",
    "skill_load",
}

_MIN_TOOL_SET_SIZE = 8

# Words too common in tool names to say what a request is about.
_GENERIC_NAME_STEMS = frozenset(
    {
        "get",
        "list",
        "describe",
        "create",
        "delete",
        "update",
        "check",
        "find",
        "show",
        "run",
        "set",
        "scan",
        "search",
        "cluster",
        "resource",
        "all",
        "summary",
        "status",
        "audit",
        "record",
        "report",
    }
)
_MAX_NAMED_TOOLS = 6


def _write_tool_names() -> set[str]:
    """Every known write tool. The registry fills as tool modules import, so it
    is joined with the agent's curated write set, which is always complete."""
    from .tool_registry import WRITE_TOOL_NAMES

    names = set(WRITE_TOOL_NAMES)
    try:
        from .agent import WRITE_TOOLS

        names |= set(WRITE_TOOLS)
    except ImportError:
        pass
    return names


def _tools_named_by(query: str, tool_names) -> list[str]:
    """Tools whose name shares a specific word with *query* ("rbac" -> scan_rbac_risks).

    Prediction and the model's pick vary from run to run; a tool the request
    names should not. Generic verbs and nouns ("get", "cluster", "audit") are
    ignored, so "audit the cluster" adds nothing. Read tools only: a write is
    never offered because a word matched. At most _MAX_NAMED_TOOLS, in name
    order, so the result is the same on every run.
    """
    writes = _write_tool_names()
    stems = {t.rstrip("s") for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) > 2}
    stems -= _GENERIC_NAME_STEMS
    if not stems:
        return []
    hits = []
    for name in sorted(tool_names):
        if name in writes:
            continue
        name_stems = {t.rstrip("s") for t in name.lower().split("_") if len(t) > 2} - _GENERIC_NAME_STEMS
        if name_stems & stems:
            hits.append(name)
    return hits[:_MAX_NAMED_TOOLS]


def select_tools_adaptive(
    query: str,
    *,
    all_tool_map: dict,
    fallback_categories: list[str] | None = None,
) -> tuple[list[dict], dict, list[str]]:
    """Adaptive tool selection: TF-IDF -> LLM -> category fallback.

    Returns (tool_defs, tool_map, offered_names) — same signature as select_tools().
    """
    from .skill_loader import TOOL_CATEGORIES

    # Phase 1: TF-IDF prediction
    result = predict_tools(query)

    if result.confidence == "high" and result.tools:
        tool_names = set(result.tools)
        source = "tfidf"
    else:
        # Phase 2: LLM fallback
        llm_tools = llm_pick_tools(
            query=query,
            tool_names=list(all_tool_map.keys()),
        )
        if llm_tools:
            tool_names = set(llm_tools)
            source = "llm"

            # No bootstrapping from these picks. Recording a guess as a hit made
            # the predictor learn its own guesses: five of them and TF-IDF went
            # "high confidence" on tools nobody had called, and every other
            # tool took a miss per token. It learns from record_turn, which
            # sees what the model actually called.
        else:
            # Phase 3: Category fallback
            tool_names = set()
            for cat_name in fallback_categories or []:
                cat = TOOL_CATEGORIES.get(cat_name, {})
                tool_names.update(cat.get("tools", []))
            source = "category"

    # Always include slim set
    tool_names.update(ALWAYS_INCLUDE_SLIM)

    # And the tools the request names. An LLM pick for "Audit RBAC" sometimes
    # left out every RBAC tool, and the agent then said it could not audit.
    tool_names.update(_tools_named_by(query, all_tool_map.keys()))

    # Enforce minimum set size by padding from categories
    if len(tool_names) < _MIN_TOOL_SET_SIZE and fallback_categories:
        for cat_name in fallback_categories:
            cat = TOOL_CATEGORIES.get(cat_name, {})
            tool_names.update(cat.get("tools", []))
            if len(tool_names) >= _MIN_TOOL_SET_SIZE:
                break

    # Build final tool map — only include tools that actually exist in the registry
    tool_map = {n: t for n, t in all_tool_map.items() if n in tool_names}
    tool_defs = [t.to_dict() for t in tool_map.values()]
    offered = list(tool_map.keys())

    logger.info(
        "Adaptive tool selection: source=%s, predicted=%d, final=%d (query: %.50s)",
        source,
        len(result.tools) if result.tools else 0,
        len(tool_map),
        query,
    )

    return tool_defs, tool_map, offered


def decay_scores(*, factor: float = 0.95, prune_days: int = 30) -> None:
    """Fade old evidence so predictions follow current use, and prune dead pairings.

    Score, hits and misses all decay together, so a burst of misses long ago
    stops burying a tool and the confidence threshold reflects recent hits.
    Run daily by the flywheel.
    """
    try:
        db = _get_db()
        db.execute(
            "UPDATE tool_predictions SET score = score * %s, hit_count = hit_count * %s, miss_count = miss_count * %s",
            (factor, factor, factor),
        )
        db.execute(
            "DELETE FROM tool_predictions WHERE last_seen < NOW() - INTERVAL '%s days' "
            "OR (score < 0.05 AND miss_count < 0.05)",
            (prune_days,),
        )
        db.commit()
        logger.info("Decayed prediction scores by %.2f, pruned entries older than %d days", factor, prune_days)
    except Exception:
        logger.debug("Failed to decay prediction scores", exc_info=True)
