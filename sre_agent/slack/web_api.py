"""The few Slack Web API calls Pulse makes, over plain HTTPS.

Pulse needs four methods (post a message, post an ephemeral message, open a
DM, open a Socket Mode connection), so it calls them directly rather than
adding a Slack SDK to the image.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from typing import Any

from ..bearer_http import open_with_token
from ..config import get_settings

logger = logging.getLogger("pulse_agent.slack")

API = "https://slack.com/api/"
# Slack's limit for one message's text is 40,000 characters, but anything past
# a few thousand is unreadable in a thread; long answers are split.
MAX_MESSAGE_CHARS = 3500


class SlackAPIError(RuntimeError):
    def __init__(self, method: str, error: str):
        super().__init__(f"Slack {method} failed: {error}")
        self.method = method
        self.error = error


def _call_sync(method: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        API + method,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
    )
    try:
        with open_with_token(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise SlackAPIError(method, f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise SlackAPIError(method, type(e).__name__) from e
    if not body.get("ok"):
        raise SlackAPIError(method, str(body.get("error", "unknown_error")))
    return body


async def call(method: str, payload: dict[str, Any], *, app_level: bool = False) -> dict[str, Any]:
    cfg = get_settings().slack
    token = (cfg.app_token if app_level else cfg.bot_token).get_secret_value()
    if not token:
        raise SlackAPIError(method, "not_configured")
    return await asyncio.to_thread(_call_sync, method, token, payload)


def split_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split on paragraph, then line, boundaries; hard-cut only a single huge line."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    current = ""
    for para in text.split("\n"):
        candidate = f"{current}\n{para}" if current else para
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(para) > limit:
            chunks.append(para[:limit])
            para = para[limit:]
        current = para
    if current:
        chunks.append(current)
    return chunks


async def post_message(channel: str, text: str, *, thread_ts: str | None = None) -> str:
    """Post (split if long); returns the ts of the first message."""
    first = ""
    for chunk in split_text(text) or [""]:
        payload: dict[str, Any] = {"channel": channel, "text": chunk, "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        body = await call("chat.postMessage", payload)
        first = first or str(body.get("ts", ""))
    return first


async def replace_message(channel: str, ts: str, text: str, *, thread_ts: str | None = None) -> None:
    """Replace a placeholder with the answer; overflow goes in follow-up messages."""
    chunks = split_text(text) or [""]
    await call("chat.update", {"channel": channel, "ts": ts, "text": chunks[0]})
    for chunk in chunks[1:]:
        await post_message(channel, chunk, thread_ts=thread_ts)


async def post_ephemeral(channel: str, user: str, text: str, *, thread_ts: str | None = None) -> None:
    payload: dict[str, Any] = {"channel": channel, "user": user, "text": text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    await call("chat.postEphemeral", payload)


async def open_dm(user: str) -> str:
    body = await call("conversations.open", {"users": user})
    return body["channel"]["id"]


async def dm(user: str, text: str) -> None:
    await post_message(await open_dm(user), text)


async def open_socket_url() -> str:
    body = await call("apps.connections.open", {}, app_level=True)
    return body["url"]
