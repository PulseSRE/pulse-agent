"""Dynamic Prompt Builder — assembles the complete system prompt from parts.

Centralizes prompt assembly that was previously scattered across
ws_endpoints.py, agent.py, harness.py, and runbooks.py.

Assembly order (static → dynamic):
1. Base skill prompt (from skill.md)
2. Intent analysis prefix (think-before-acting guidance)
3. Component hint (UI rendering schemas, tailored to skill's tools)
4. Style hint (UI-driven preferences)
5. Fleet mode prefix (if multi-cluster)
6. Runbooks (matched to query, SRE/both only)
7. Shared context (from context bus)
8. Cluster context + intelligence + chain hints (from harness)
"""

from __future__ import annotations

import contextvars
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .skill_loader import Skill

logger = logging.getLogger("pulse_agent.prompt_builder")

# Per-context storage for prompt assembly data — avoids race conditions
# between concurrent WebSocket sessions that would overwrite a shared dict.
_last_assembled: contextvars.ContextVar[dict | None] = contextvars.ContextVar("_last_assembled", default=None)


def get_last_assembled() -> dict:
    """Return a snapshot of the latest prompt assembly data for logging."""
    val = _last_assembled.get()
    return dict(val) if val else {}


# ---------------------------------------------------------------------------
# Intent Analysis Prefix — injected into every prompt (~100 tokens)
# Makes the agent classify the query before acting, leading to better
# tool selection and more focused responses.
# ---------------------------------------------------------------------------

INTENT_PREFIX = """
## Intent Analysis

Before responding, silently determine:
1. **Intent**: diagnose | monitor | build | scan | fix | explain | compare | plan | self-describe
2. **Entities**: namespace, resource type, resource name, time range
3. **Scope**: resource | namespace | cluster | fleet
4. **Complexity**: simple (1-2 tools) | moderate (3-5 tools) | complex (multi-step)

For complex queries, outline your plan before executing.
For simple queries, act directly.
Use extracted entities in tool calls — don't ask the user for information already in their query.

## Self-Awareness

IMPORTANT: When asked about your capabilities ("what can you do?", "help", "what tools?"),
ALWAYS call the self-description tools — do NOT answer from memory. Your capabilities
change dynamically (skills are added, MCP tools connect). Only the tools have the current list.

Required tool calls for capability questions:
- "What can you do?" / "help" → MUST call `describe_agent`
- "What tools?" → MUST call `describe_tools`
- "What components/widgets?" → MUST call `list_ui_components`
- "What PromQL recipes?" → MUST call `list_promql_recipes`
- "What runbooks?" → MUST call `list_runbooks`
- "Why is cloud-credential degraded?" / "Explain cloud credentials" / "Why is ClusterVersion Failing?" / "InsufficientCloudCreds" → MUST call `explain_cloud_credentials`
- "Explain <resource>" → MUST call `explain_resource`
- "What APIs are deprecated?" → MUST call `list_deprecated_apis` (every API scheduled for removal, with callers)
- "Is it safe to upgrade?" / "Who calls removed APIs?" / "Is the upgrade gated on an admin ack?" → MUST call `check_upgrade_api_removals`
- "Create a skill" → MUST call `create_skill` (you CAN create, edit, and delete skills)
- "Clone a skill" → MUST call `create_skill_from_template`

NEVER say you can't do something if you have a tool for it. Check your available tools first.
"""

FLEET_PREFIX = (
    "[FLEET MODE: This is an ACM hub with multi-cluster monitoring. "
    "ALWAYS use fleet tools instead of single-cluster tools for monitoring:\n"
    "  - fleet_query_metrics(query, cluster) — metrics via ACM Thanos (NOT get_prometheus_query)\n"
    "  - fleet_compare_metrics(query) — compare metric across all clusters\n"
    "  - fleet_list_pods/deployments — K8s resources across clusters\n"
    "  - fleet_compare_resource — detect config drift\n"
    "Every metric has a 'cluster' label. Use acm_fleet recipes (cluster:cpu_usage_cores:sum, etc.). "
    "Avoid group_left/group_right joins. "
    "Single-cluster K8s API tools (list_pods, describe_pod) still work for the hub.]"
)


def assemble_prompt(
    skill: Skill,
    query: str,
    mode: str,
    tool_names: list[str],
    *,
    fleet_mode: bool = False,
    ui_context: str = "",
    style_hint: str = "",
    shared_context: str = "",
) -> tuple[str, str]:
    """Assemble the complete system prompt from all sources.

    Returns (static_prompt, dynamic_context) for build_cached_system_prompt().
    Static parts are cached by the Anthropic API (5-min ephemeral TTL).
    Dynamic parts change per-turn (cluster state, runbooks, context bus).

    Args:
        skill: The active skill (provides base prompt + component config)
        query: The user's current query (for runbook matching)
        mode: Agent mode name (sre, security, view_designer, etc.)
        tool_names: List of tool names being offered this turn
        fleet_mode: Whether multi-cluster fleet mode is active
        ui_context: Sanitized context from the Pulse UI (namespace, resource)
        style_hint: UI-driven style preferences
        shared_context: Cross-agent shared context from context bus
    """
    # --- Static parts (cached by Anthropic API) ---
    static_parts: list[str] = []

    # 1. Base skill prompt
    static_parts.append(skill.system_prompt)

    # 2. Intent analysis prefix
    static_parts.append(INTENT_PREFIX)

    # 3. Component hint (tailored to skill's tools)
    from .skill_loader import _build_component_hint

    hint = _build_component_hint(skill, tool_names)
    if hint:
        static_parts.append(hint)

    # 4. Style hint
    if style_hint:
        static_parts.append(style_hint)

    # 5. Fleet mode prefix
    if fleet_mode:
        static_parts.append(FLEET_PREFIX)

    static_prompt = "\n\n".join(p for p in static_parts if p)

    # --- Dynamic parts (refreshed per-turn, not cached) ---
    dynamic_parts: list[str] = []

    # 6. Runbooks (matched to query keywords)
    if mode in ("sre", "both"):
        try:
            from .runbooks import select_runbooks

            runbook_text = select_runbooks(query)
            if runbook_text:
                dynamic_parts.append(runbook_text)
        except Exception:
            logger.debug("Runbook selection failed", exc_info=True)

    # 6b. Playbook for the shape of the request, and a skill reference the
    # request names. Pushed, because smaller models do not call skill_load.
    try:
        from .playbooks import select_guidance

        guidance = select_guidance(query, mode)
        if guidance:
            dynamic_parts.append(guidance)
    except Exception:
        logger.debug("Playbook selection failed", exc_info=True)

    # 7. Shared context from context bus
    if shared_context:
        dynamic_parts.append(shared_context)

    # 8. UI context
    if ui_context:
        dynamic_parts.append(ui_context)

    # 9. Cluster context + intelligence + chain hints
    try:
        from .harness import get_cluster_context

        cluster_ctx = get_cluster_context(mode=mode)
        if cluster_ctx:
            dynamic_parts.append(cluster_ctx)
    except Exception:
        logger.debug("Cluster context gathering failed", exc_info=True)

    dynamic_context = "\n\n".join(p for p in dynamic_parts if p)

    _last_assembled.set(
        {
            "static": static_prompt,
            "dynamic": dynamic_context,
            "skill_name": skill.name,
            "skill_version": skill.version,
        }
    )

    logger.debug(
        "Prompt assembled: static=%d chars, dynamic=%d chars, skill=%s, tools=%d",
        len(static_prompt),
        len(dynamic_context),
        skill.name,
        len(tool_names),
    )

    return static_prompt, dynamic_context
