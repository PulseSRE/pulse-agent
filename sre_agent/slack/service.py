"""Starting and stopping Pulse in Slack with the agent (docs/SLACK.md)."""

from __future__ import annotations

import asyncio
import logging

from ..config import get_settings

logger = logging.getLogger("pulse_agent.slack")


def config_problems() -> list[str]:
    """What is missing for Slack chat to run, in words an admin can act on."""
    from .crypto import key_problem

    cfg = get_settings().slack
    problems = []
    if not cfg.bot_token.get_secret_value():
        problems.append("PULSE_AGENT_SLACK_BOT_TOKEN (xoxb-…) is not set")
    if not cfg.app_token.get_secret_value():
        problems.append("PULSE_AGENT_SLACK_APP_TOKEN (xapp-…, for Socket Mode) is not set")
    if not cfg.auth_url:
        problems.append("PULSE_AGENT_SLACK_AUTH_URL (the sign-in Route) is not set")
    if not cfg.client_id:
        problems.append("PULSE_AGENT_SLACK_CLIENT_ID is not set")
    if cfg.auth_mode == "oidc" and not cfg.oidc_issuer:
        problems.append("PULSE_AGENT_SLACK_OIDC_ISSUER is required with auth mode oidc")
    key = key_problem()
    if key:
        problems.append(key)
    if not get_settings().agent.token_forwarding:
        # With forwarding off, tools ignore the person's token and read as the
        # service account: everyone in Slack would get its view.
        problems.append("PULSE_AGENT_TOKEN_FORWARDING is off, so answers would not use each person's permissions")
    return problems


def start() -> list[asyncio.Task]:
    """Start the sign-in pages and the Socket Mode connection, if enabled and configured."""
    cfg = get_settings().slack
    if not cfg.enabled:
        return []
    problems = config_problems()
    if problems:
        logger.error("Slack chat is enabled but not started: %s", "; ".join(problems))
        return []

    from . import auth_app, chat, socket_mode

    tasks = [
        asyncio.create_task(auth_app.serve(cfg.auth_port), name="slack-auth-pages"),
        asyncio.create_task(socket_mode.run(chat.handle), name="slack-socket-mode"),
    ]
    logger.info(
        "Slack chat started (sign-in on port %d, auth mode %s, %d allowed channel(s))",
        cfg.auth_port,
        cfg.auth_mode,
        len(cfg.allowed_channel_ids()),
    )
    return tasks


async def stop(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except (asyncio.CancelledError, TimeoutError, Exception):
            pass
