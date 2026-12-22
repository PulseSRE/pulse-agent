"""Monitor notifications formatted for a Slack incoming webhook.

The monitor's webhook (``monitor/webhook.py``) sends three events: an episode
opening, a fix proposed, and a critical finding no episode explains. Slack
incoming webhooks need ``text`` and ``blocks``, not that JSON, so this turns
each event into a Slack message with a link into Pulse.

Everything shown comes from the cluster (titles, summaries, resource names),
so it is escaped: Slack reads ``<...>`` as links and mentions, and a pod named
or an alert worded to contain ``<!channel>`` must not page a whole channel.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from typing import Any

from ..config import get_settings

logger = logging.getLogger("pulse_agent.slack")

_MAX_SUMMARY = 600
_MAX_RESOURCES = 5
_SEVERITY = {"critical": ":red_circle: Critical", "warning": ":large_orange_circle: Warning"}


def escape(text: Any) -> str:
    """Escape Slack mrkdwn control characters (Slack's own rule: &, < and >)."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _clip(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _resources(resources: Any) -> str:
    names = []
    for r in (resources or [])[:_MAX_RESOURCES]:
        if isinstance(r, dict):
            kind, ns, name = r.get("kind", ""), r.get("namespace", ""), r.get("name", "")
            names.append(f"{kind} {ns + '/' if ns else ''}{name}".strip())
        else:
            names.append(str(r))
    more = len(resources or []) - _MAX_RESOURCES
    text = ", ".join(escape(n) for n in names if n)
    return text + (f" and {more} more" if more > 0 else "")


def _link(path: str, label: str) -> str | None:
    base = get_settings().slack.pulse_url.rstrip("/")
    if not base:
        return None
    return f"<{base}{path}|{label}>"


def format_event(event: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """The Slack message for one monitor event, or None for an unknown event."""
    if event == "episode_opened":
        heading = f"{_SEVERITY.get(body.get('severity', ''), 'Episode')}: {escape(_clip(body.get('cause'), 150))}"
        lead = "A new incident started. Related findings are grouped under it."
        summary = body.get("summary")
    elif event == "fix_proposed":
        heading = f":wrench: Fix waiting for approval: {escape(_clip(body.get('title'), 150))}"
        lead = "Pulse proposed a fix and nobody was connected to approve it."
        summary = body.get("proposal")
    elif event == "finding":
        heading = f"{_SEVERITY.get(body.get('severity', ''), 'Finding')}: {escape(_clip(body.get('title'), 150))}"
        lead = ""
        summary = body.get("summary")
    else:
        return None

    lines = [f"*{heading}*"]
    if lead:
        lines.append(lead)
    if summary:
        lines.append(escape(_clip(summary, _MAX_SUMMARY)))
    resources = _resources(body.get("resources"))
    if resources:
        lines.append(f"Affects: {resources}")
    link = _link("/inbox", "Open in Pulse")
    if link:
        lines.append(link)

    text = "\n".join(lines)
    # ``text`` is what notifications and screen readers show; the section
    # block is what the channel shows. Same words in both.
    return {"text": text, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}


def _send(url: str, message: dict[str, Any]) -> None:
    req = urllib.request.Request(url, data=json.dumps(message).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


async def post_event(event: str, body: dict[str, Any]) -> None:
    """Send one monitor event to the Slack webhook. Never raises."""
    url = get_settings().slack.webhook_url.get_secret_value()
    if not url:
        return
    message = format_event(event, body)
    if message is None:
        return
    try:
        await asyncio.to_thread(_send, url, message)
    except Exception as e:
        # The webhook URL is itself a credential: log the event, never the URL.
        logger.error("Slack notification failed (%s): %s", event, type(e).__name__)
