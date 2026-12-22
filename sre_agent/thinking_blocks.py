"""Keep saved thinking blocks valid for the request that sends them back.

Each thinking block's signature covers everything that came before it: the
system prompt, the tools and every earlier message. If any of that differs in a
later request, the API answers 400 "Invalid `signature` in `thinking` block. The
block is bound to a different conversation" and the turn fails.

Pulse changes that prefix on purpose. Each chat message gets its own system
prompt and tools (skill routing, cluster context, shared findings), and long
turns shorten old tool results and drop old screenshots. The blocks this
invalidates are removed. Removing a run of thinking blocks from either end is
allowed; removing one from the middle is not, so everything after the change goes.

https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks
"""

from __future__ import annotations

from typing import Any

_THINKING = ("thinking", "redacted_thinking")


def _is_thinking(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") in _THINKING


def drop_thinking(messages: list[dict], start: int = 0) -> int:
    """Remove every thinking block at or after ``start``. Returns how many went.

    Mutates ``messages`` in place: callers rely on the list they passed in
    accumulating the turn. A message left with no content is removed, since the
    API rejects an empty one.
    """
    dropped = 0
    kept: list[dict] = []
    for index, message in enumerate(messages):
        content = message.get("content")
        if index < start or message.get("role") != "assistant" or not isinstance(content, list):
            kept.append(message)
            continue
        remaining = [b for b in content if not _is_thinking(b)]
        if len(remaining) == len(content):
            kept.append(message)
            continue
        dropped += len(content) - len(remaining)
        if remaining:
            kept.append({**message, "content": remaining})
    if dropped:
        messages[:] = kept
    return dropped


def is_binding_error(error: Exception) -> bool:
    """Whether the API refused a request because a thinking block no longer fits it."""
    text = str(error)
    return getattr(error, "status_code", None) == 400 and "thinking" in text and "bound to a different" in text
