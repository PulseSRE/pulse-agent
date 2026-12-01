"""Playbooks: short procedures injected into the prompt for the kind of request.

Skills already ship reference documents (``skills/<name>/references/*.md``)
that the agent can pull with ``skill_load(name, reference=...)``. Smaller
models do not pull them: across the live Haiku 5.5 eval runs of 2026-11-30
the agent made no ``skill_search`` or ``skill_load`` call at all. So this
module pushes instead, like ``runbooks.select_runbooks`` does for incident
types: ``assemble_prompt`` adds at most one playbook (the shape of the
request: change-then-verify, a follow-up, which-node-or-pod, editing a
dashboard) and at most one skill reference document whose topic the request
names. ``skill_load`` stays available for models that use it.

A playbook is a procedure with a "done when", not a fact sheet: what the live
runs showed missing was finishing the job (re-reading after a write,
naming the node with its reason, keeping a correction), not knowledge.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("pulse_agent.playbooks")

_SKILLS_DIR = Path(__file__).parent / "skills"

# Characters, like select_runbooks' max_chars (2000).
MAX_PLAYBOOK_CHARS = 1400
MAX_REFERENCE_CHARS = 2000


@dataclass(frozen=True)
class Playbook:
    name: str
    modes: tuple[str, ...]
    patterns: tuple[str, ...]
    text: str


PLAYBOOKS: tuple[Playbook, ...] = (
    Playbook(
        name="change_then_verify",
        modes=("sre", "both"),
        patterns=(
            r"\broll ?back\b",
            r"\broll(?:ed|ing)? (?:it|them|this|that) back\b",
            r"\bscale\b",
            r"\brestart\b",
            r"\bredeploy\b",
            r"\b(?:verify|confirm|make sure|check)\b.*\b(?:worked|took|rolled|scaled|healthy|back)\b",
        ),
        text="""## Playbook: make a change, then verify it
1. Identify the target from one read (namespace, name, current state). If the user named it and a read shows it, act: a naming difference between a deployment and its container or ReplicaSet is not a conflict.
2. Make the change with the write tool for that kind (scale, rollback or restart of the workload). One write; no dry run first.
3. Read again after the write (pods, the workload's ready count, image or revision, events).
4. Report before → after, what the re-read shows, and whether it is done or still rolling out. If it did not take effect, say what the read shows and the next check.
Done when: the write was made and a read after it shows the result.""",
    ),
    Playbook(
        name="which_node_or_pod",
        modes=("sre", "both"),
        patterns=(
            r"\bdaemon ?sets?\b",
            r"\bevery node\b",
            r"\ball nodes\b",
            r"\bwhich (?:node|pod)s?\b",
            r"\bmissing\b.*\b(?:pod|node)s?\b",
            r"\bplacement\b",
        ),
        text="""## Playbook: which node or which pod
1. List the set: the DaemonSets (or workload) and the nodes.
2. List the pods with the node each runs on, and compare node by node. A ready count does not say which node is missing.
3. For each gap, read why: describe the node (taints, conditions such as MemoryPressure), events (FailedScheduling).
4. Report each gap as: node, missing workload, reason read from a tool (a taint the pod does not tolerate, pressure, scheduling), fix (a toleration, the node's condition).
Done when: every gap names a node and a reason a tool showed.""",
    ),
    Playbook(
        name="edit_dashboard",
        modes=("view_designer", "sre", "both"),
        patterns=(
            r"\b(?:clone|copy|duplicate)\b.*\b(?:dashboard|view)\b",
            r"\b(?:remove|delete|drop|add|replace|change|update|rename)\b.*\b(?:widget|chart|panel|card)\b",
            r"\b(?:dashboard|view)\b.*\b(?:remove|add|replace|change|update|rename)\b",
        ),
        text="""## Playbook: change an existing dashboard
1. Find the dashboard the user named (list_views / get_view). Work on that one; do not build a new one from scratch.
2. To keep the original, clone it first (clone_dashboard) and give the copy the name the user asked for.
3. Make each requested change on the copy with its own tool: remove_widget_from_view for a widget to drop, add_widget_to_view for one to add. Do every change the user listed.
4. Report the saved name and each change made. Never delete the original.
Done when: the named copy exists with every requested change.""",
    ),
    Playbook(
        name="follow_up",
        modes=("sre", "both", "view_designer"),
        patterns=(
            r"^\s*(?:and|also|what about|now|then|ok(?:ay)?|actually|no[,.!]|wait|instead)\b",
            r"\bI meant\b",
            r"\bthat'?s (?:wrong|not)\b",
            r"\bnot (?:that|this) one\b",
            r"\bthe (?:same|other) (?:one|pod|deployment|namespace)\b",
        ),
        text="""## Playbook: a follow-up or a correction
- Build on what this conversation already found; do not repeat discovery that already answered.
- If the user corrects you (another namespace, resource or premise), drop the earlier assumption, say what changes, and redo only the part it affects.
- Answer the new question first, with its evidence, then any context.
Done when: the new question is answered and nothing the user corrected is carried over.""",
    ),
)


# Skill reference documents, pushed when the request names their topic.
REFERENCE_TRIGGERS: dict[tuple[str, str], tuple[str, ...]] = {
    ("sre", "certificate-expiry"): (r"\bcert(?:ificate)?s?\b", r"\btls\b", r"\bssl\b", r"\bexpir"),
    ("sre", "node-pressure"): (
        r"\bevict",
        r"\b(?:memory|disk|pid) ?pressure\b",
        r"\bnode pressure\b",
    ),
}


def _hits(patterns: tuple[str, ...], text: str) -> int:
    return sum(1 for p in patterns if re.search(p, text, re.IGNORECASE))


def select_playbook(query: str, mode: str) -> str:
    """The one playbook whose patterns the request matches most, or ''."""
    if not query:
        return ""
    best: tuple[int, int, Playbook] | None = None
    for order, pb in enumerate(PLAYBOOKS):
        if mode not in pb.modes:
            continue
        n = _hits(pb.patterns, query)
        # Ties go to the earlier playbook: the list is ordered by how much a
        # missed step costs (an unverified write first).
        if n and (best is None or n > best[0]):
            best = (n, -order, pb)
    if best is None:
        return ""
    return best[2].text[:MAX_PLAYBOOK_CHARS]


def select_reference(query: str, mode: str) -> str:
    """A skill reference document the request names the topic of, or ''."""
    if not query:
        return ""
    for (skill, ref), patterns in REFERENCE_TRIGGERS.items():
        if mode not in (skill, "both") or not _hits(patterns, query):
            continue
        path = _SKILLS_DIR / skill / "references" / f"{ref}.md"
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            logger.debug("Reference %s/%s could not be read", skill, ref, exc_info=True)
            continue
        if len(text) > MAX_REFERENCE_CHARS:
            cut = text.rfind("\n", 0, MAX_REFERENCE_CHARS)
            text = (
                text[: cut if cut > 0 else MAX_REFERENCE_CHARS]
                + f'\n\n[Truncated. The rest: skill_load("{skill}", reference="{ref}").]'
            )
        return f"## Reference: {ref} (skill {skill})\n\n{text}"
    return ""


def select_guidance(query: str, mode: str) -> str:
    """Playbook and reference text for ``assemble_prompt``'s dynamic section."""
    parts = [p for p in (select_playbook(query, mode), select_reference(query, mode)) if p]
    return "\n\n".join(parts)
