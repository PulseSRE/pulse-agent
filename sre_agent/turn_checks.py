"""Turn checks: steer the agent from tool results and check the turn is finished.

Rules written into a skill prompt are read once, at the top, and a small model
follows them unevenly: in the live Haiku 5.5 evals it reported failed reads as
if they showed a healthy cluster, and answered after a change without reading
the result back. Two mechanisms work where prompt text did not:

* Guidance in the tool result. A failed read and an applied write each get one
  line appended to what the tool returned, where the model is already looking.
* A completion check. When the model ends its turn after a change it never
  read back, the loop gives it one more turn to do that. Only once per turn,
  so a model that disagrees still answers.

Both are deterministic and cost nothing when they do not apply. Off with
``PULSE_AGENT_TURN_CHECKS=false``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Writes whose result is their own output or is not a cluster object to read
# back: no note and no completion check.
NO_READ_BACK = frozenset(
    {
        "create_skill",
        "create_skill_from_template",
        "edit_skill",
        "delete_skill",
        "propose_git_change",
        "test_connectivity",
        "exec_command",
    }
)

FAILED_READ_NOTE = (
    "[Pulse] This read failed, so it is not evidence either way. Do not report the resource as healthy "
    "from it. If the answer depends on it, try another read; otherwise say what is unverified and what "
    "would confirm it."
)

VERIFY_NUDGE = (
    "[Pulse] You changed {target} but have not read it back. Read it now (its pods, ready count, image or "
    "revision, and recent events), then answer with what the read shows: done, still rolling out, or "
    "not taken effect."
)


def _write_target(tool_name: str, tool_input: dict[str, Any] | None) -> str:
    args = tool_input or {}
    name = str(args.get("name") or args.get("deployment") or args.get("resource_name") or "").strip()
    namespace = str(args.get("namespace") or "").strip()
    kind = str(args.get("kind") or "").strip()
    if not kind and tool_name.endswith("_deployment"):
        kind = "Deployment"
    if name:
        ref = f"{namespace}/{name}" if namespace else name
        return f"{kind} {ref}".strip()
    return f"the resource {tool_name} changed"


def applied_write_note(tool_name: str, tool_input: dict[str, Any] | None) -> str:
    return (
        f"[Pulse] Change applied to {_write_target(tool_name, tool_input)}. "
        "Before answering, read it back to confirm it took effect."
    )


def with_note(content: Any, note: str) -> Any:
    """Append ``note`` to a tool result's content (a string or a list of blocks)."""
    if not note:
        return content
    if isinstance(content, str):
        return f"{content}\n\n{note}"
    if isinstance(content, list):
        return [*content, {"type": "text", "text": note}]
    return content


@dataclass
class TurnChecks:
    """What this turn's tool calls established, and whether it may end."""

    enabled: bool = True
    # The latest applied write not yet followed by a successful read.
    unverified_write: tuple[str, dict[str, Any]] | None = None
    nudged: bool = False
    notes_added: int = 0
    nudges: list[str] = field(default_factory=list)

    def note_for(self, tool_name: str, tool_input: dict[str, Any] | None, *, is_write: bool, ok: bool) -> str:
        """Record a finished call; return the line to append to its result, or ''."""
        if not self.enabled:
            return ""
        if is_write:
            if ok and tool_name not in NO_READ_BACK:
                self.unverified_write = (tool_name, dict(tool_input or {}))
                self.notes_added += 1
                return applied_write_note(tool_name, tool_input)
            return ""
        if ok:
            # Any successful read after the change counts: the model chooses
            # which read shows the result (pods, the workload, events).
            self.unverified_write = None
            return ""
        self.notes_added += 1
        return FAILED_READ_NOTE

    def completion_nudge(self) -> str:
        """The message that sends the turn back once, or '' when it may end."""
        if not self.enabled or self.nudged or self.unverified_write is None:
            return ""
        self.nudged = True
        name, args = self.unverified_write
        message = VERIFY_NUDGE.format(target=_write_target(name, args))
        self.nudges.append(message)
        return message
