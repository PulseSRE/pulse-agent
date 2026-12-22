"""Slack Socket Mode: events over a websocket Pulse opens, so no public endpoint.

The protocol (https://api.slack.com/apis/socket-mode):
1. ``apps.connections.open`` with the app-level token returns a wss URL.
2. Slack sends envelopes: ``hello``, ``events_api`` (with ``envelope_id``),
   ``disconnect`` (reconnect soon).
3. Every envelope with an id is acknowledged at once with ``{"envelope_id"}``;
   otherwise Slack retries it. The work happens after the ack, in a task.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable, Coroutine
from typing import Any

from . import web_api

logger = logging.getLogger("pulse_agent.slack")

Handler = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]

MAX_BACKOFF_SECONDS = 60.0


async def handle_envelope(raw: str | bytes, ws: Any, handler: Handler, tasks: set[asyncio.Task]) -> bool:
    """Process one frame. Returns False when Slack asked us to reconnect."""
    try:
        envelope = json.loads(raw)
    except (TypeError, ValueError):
        return True
    envelope_id = envelope.get("envelope_id")
    if envelope_id:
        await ws.send(json.dumps({"envelope_id": envelope_id}))
    etype = envelope.get("type")
    if etype == "disconnect":
        return False
    if etype == "events_api" and isinstance(envelope.get("payload"), dict):
        task: asyncio.Task[None] = asyncio.create_task(handler(envelope["payload"]))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    return True


async def run(handler: Handler, *, connect: Callable[..., Any] | None = None) -> None:
    """Stay connected until cancelled, reconnecting with backoff."""
    import websockets

    connect = connect or websockets.connect
    tasks: set[asyncio.Task] = set()
    backoff = 1.0
    while True:
        try:
            url = await web_api.open_socket_url()
            async with connect(url, max_size=2**22, ping_interval=30) as ws:
                logger.info("Slack Socket Mode connected")
                backoff = 1.0
                async for raw in ws:
                    if not await handle_envelope(raw, ws, handler, tasks):
                        logger.info("Slack asked Pulse to reconnect")
                        break
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            raise
        except web_api.SlackAPIError as e:
            # invalid_auth / not_authed will not fix themselves; still retry
            # slowly so a token rotated in the Secret is picked up on restart.
            logger.error("Slack connection refused: %s", e.error)
            backoff = MAX_BACKOFF_SECONDS
        except Exception as e:
            logger.warning("Slack connection dropped: %s", type(e).__name__)
        await asyncio.sleep(backoff + random.uniform(0, backoff / 4))
        backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
