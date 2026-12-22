"""WebSocket endpoint handlers for SRE, Security, Auto-agent, and Monitor."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, TypeVar

import structlog
from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from ..config import get_settings
from ..monitor import MonitorClient, get_cluster_monitor, get_fix_history
from ..orchestrator import build_orchestrated_config, classify_intent, fix_typos
from .agent_ws import (
    MAX_MESSAGE_SIZE,
    MAX_MESSAGES_PER_MINUTE,
    _cleanup_stale_pending,
    _make_receive_loop,
    _pending_confirms,
    _pending_nonces,
    _pending_timestamps,
    _run_agent_ws,
    _ws_alive,
)
from .auth import _get_current_user, _verify_ws_token, extract_user_token, user_token_missing
from .context import _apply_style_hint, _build_context_prefix

# Active monitor sessions — keyed by ws_id, used by /debug/memory
_active_monitor_sessions: dict[str, MonitorClient] = {}
# Active agent session count (for connection limiting)
_active_agent_count: int = 0

logger = logging.getLogger("pulse_agent.api")

_T = TypeVar("_T")


def _is_turn_start(message: dict) -> bool:
    """A message a person wrote, as opposed to a turn's tool results."""
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return True
    return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content or [])


def _persist_multi_skill_turn(session_id: str, content: str, full_response: str, *, is_first_turn: bool) -> None:
    """Save a multi-skill turn to chat history, as the single-skill path does.

    Every multi-skill branch used to `continue` straight past save_turn, so
    those turns vanished from resumed sessions and from search_conversations.
    """
    try:
        from ..chat_history import save_turn

        save_turn(session_id, content, full_response, is_first_turn=is_first_turn)
    except Exception:
        logger.debug("Failed to persist multi-skill turn", exc_info=True)


def _cap_messages(messages: list[dict], max_msgs: int) -> None:
    """Cap conversation history to prevent unbounded memory growth.

    The cut lands on the start of a turn. A plain last-N slice could keep a
    tool_result whose tool_use was dropped (the API rejects it) or open on an
    assistant message; either way every later request in the session failed.
    """
    if len(messages) <= max_msgs:
        return
    start = len(messages) - max_msgs
    while start < len(messages) and not _is_turn_start(messages[start]):
        start += 1
    messages[:] = messages[start:]


def _rollback_turn(messages: list[dict], turn_start: int) -> None:
    """Drop everything a failed turn added: its question, tool calls and results.

    Popping only the last message left a half-finished turn behind (an
    assistant tool_use with no result, or two user messages in a row), and
    every later message in the session failed on the same invalid history.
    """
    del messages[turn_start:]


async def _reject_without_user_token(websocket: WebSocket) -> bool:
    """Close an agent chat that arrived without the caller's own token.

    Chat tools read the cluster under ``user_token_context(user_token)``, which
    does nothing for ``None``: with token forwarding on, a client holding only
    the shared agent token would chat with the service account's read access.
    With forwarding off the service account is the design and nothing is closed.
    The monitor socket is not gated: it pushes the service account's findings
    by design.

    Accepted before closing: a close before accept is answered as an HTTP 403
    at the handshake, so the browser sees 1006 and never the 4001 or its
    reason. Called before the session is counted, so nothing to undo.
    """
    if user_token_missing(extract_user_token(websocket.headers)):
        await websocket.accept()
        await websocket.close(4001, "User access token required")
        return True
    return False


async def _check_agent_limit(websocket: WebSocket) -> bool:
    """Check agent connection limit. Returns True if over limit (caller should return)."""
    if _active_agent_count >= get_settings().server.max_agent_sessions:
        await websocket.close(4008, "Too many connections")
        return True
    return False


# Keywords that force a mode switch out of view_designer.
# Defined at module level to avoid set construction per message.
_HARD_SWITCH_SRE = {
    "crash",
    "oom",
    "pending",
    "drain",
    "cordon",
    "crashloop",
    "node not ready",
    "why are",
    "what's wrong",
}
from ..skill_router import is_authoring_request as _is_authoring_request
from ..skill_router import is_continuation as _is_continuation

_HARD_SWITCH_SEC = {"rbac", "scc", "vulnerability", "compliance", "privilege", "security audit"}


def _describe_agent_error(exc: Exception) -> tuple[str, list[str]]:
    """What to tell the person when a turn failed, and what they can do.

    Goes by the error's status, not by words in its text: a search for "rate"
    called every message containing "generate" or "migrate" a rate limit.
    """
    name = type(exc).__name__
    text = str(exc)[:200]
    status = getattr(exc, "status_code", None)
    if "DefaultCredentialsError" in name or status == 401 or "credentials" in text.lower():
        return (
            "AI backend credentials are missing or invalid. Check ANTHROPIC_API_KEY or the Vertex AI service account.",
            ["Verify the GCP service account key is mounted", "Or set ANTHROPIC_API_KEY as an alternative"],
        )
    if status == 429:
        return "AI API rate limit reached. Please wait a moment and try again.", ["Wait 30 seconds before retrying"]
    if "credit balance is too low" in text:
        return "The AI account is out of API credits.", ["Add credits in the Anthropic Console, under Plans & Billing"]
    return (f"Agent error: {name} — {text}" if text else f"Agent error: {name}"), [
        "Try again",
        "Check agent logs for details",
    ]


async def _off_loop(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Run a blocking call on a worker thread, keeping the context variables it sets.

    The chat handler reads the database and the cluster several times per turn;
    done on the event loop, one slow call froze every other session's stream.
    ``asyncio.to_thread`` alone would lose what the call records for later
    (routing stores its selection in a context variable).
    """
    context = contextvars.copy_context()
    result = await asyncio.get_running_loop().run_in_executor(None, functools.partial(context.run, fn, *args, **kwargs))
    current = contextvars.copy_context()
    for var, value in context.items():
        if var not in current or current[var] is not value:
            var.set(value)
    return result


@dataclass
class _Turn:
    """One message in an auto-routed chat, and what was decided about it."""

    content: str
    number: int
    fleet: bool = False
    intent: str = "sre"
    skill: Any = None
    secondary: Any = None
    namespace: str = ""


async def _classify_message(content: str) -> tuple[str, bool, Any, Any]:
    """Route a message: ``(intent, is_strong, skill, secondary_skill)``.

    Multi-skill routing first, then one skill, then keywords.
    """
    try:
        from ..skill_loader import classify_query_multi

        skill, secondary = await _off_loop(classify_query_multi, content)
        return skill.name, True, skill, secondary
    except Exception:
        logger.debug("Multi-skill routing failed; trying one skill", exc_info=True)
    try:
        from ..skill_loader import classify_query

        skill = await _off_loop(classify_query, content)
        return skill.name, True, skill, None
    except Exception:
        logger.debug("Skill routing failed; using keywords", exc_info=True)
    intent, is_strong = classify_intent(content)
    return intent, is_strong, None, None


def _settle_intent(content: str, intent: str, is_strong: bool, last_mode: str) -> str:
    """The skill that serves this message, given the one the thread last used."""
    q_lower = content.lower()
    # An explicit authoring imperative counts as a hard switch: "Create
    # a skill called X ... It should check Y" carries an incidental
    # "It" that read as a continuation and pinned the turn to whatever
    # specialist the thread last used — a skill with no create_skill
    # tool, which then apologised and pasted markdown instead.
    has_hard_switch = (
        any(kw in q_lower for kw in _HARD_SWITCH_SRE)
        or any(kw in q_lower for kw in _HARD_SWITCH_SEC)
        or _is_authoring_request(content)
    )

    if last_mode == "view_designer" and intent != "view_designer":
        # Break out of view_designer for:
        # 1. Unambiguous SRE/Security keywords
        # 2. Non-conflicting custom skills (postmortem, capacity_planner)
        # Never switch to a conflicting skill (plan_builder) mid-session.
        has_hard_sre = any(kw in q_lower for kw in _HARD_SWITCH_SRE)
        has_hard_sec = any(kw in q_lower for kw in _HARD_SWITCH_SEC)
        try:
            from ..skill_loader import get_skill

            current = get_skill(last_mode)
            is_conflicting = current and intent in (current.conflicts_with or [])
        except Exception:
            is_conflicting = False
        is_custom_skill = intent not in ("sre", "security", "view_designer", "both") and not is_conflicting
        if not has_hard_sre and not has_hard_sec and not is_custom_skill:
            intent = "view_designer"
    elif last_mode == "security" and intent == "sre" and not is_strong:
        pass  # Let it switch to SRE
    elif last_mode and _is_continuation(content) and not has_hard_switch:
        # A follow-up referring back to the conversation stays with the
        # skill already serving it. Switching specialists mid-thread on an
        # incidental clause leaves the new skill disowning actions the
        # conversation already took.
        #
        # But a skill's own declared handoff wins over stickiness: "build
        # me a dashboard of these findings" refers back to the data while
        # asking for a capability the current skill does not have.
        try:
            from ..skill_loader import check_handoff, get_skill

            _current = get_skill(last_mode)
            if _current is None or not check_handoff(_current, content):
                intent = last_mode
        except Exception:
            logger.debug("Handoff check during continuation failed", exc_info=True)
            intent = last_mode
    elif last_mode and last_mode == intent:
        pass  # Same skill — no switch needed
    elif last_mode and last_mode not in ("sre", "security", "view_designer", "both"):
        # Custom skill sticky mode — check if skill declares handoff
        try:
            from ..skill_loader import check_handoff, get_skill

            current = get_skill(last_mode)
            if current and not check_handoff(current, content):
                # No handoff triggered — stay in current skill
                intent = last_mode
        except Exception:
            logger.debug("Skill handoff check failed", exc_info=True)
    return intent


def _turn_prompt(turn: _Turn, base_prompt: str, tools: list[str], style_hint: str, shared_context: str):
    """The system prompt for a turn, as cache blocks."""
    from ..harness import build_cached_system_prompt

    intent, content = turn.intent, turn.content
    try:
        from ..prompt_builder import assemble_prompt as _assemble
        from ..skill_loader import get_skill as _get_skill_for_ws

        _ws_skill = _get_skill_for_ws(intent)
        if _ws_skill:
            static, dynamic = _assemble(
                _ws_skill,
                content,
                intent,
                tools,
                fleet_mode=turn.fleet,
                style_hint=style_hint,
                shared_context=shared_context,
            )
            return build_cached_system_prompt(static, dynamic)
        else:
            # Fallback: manual assembly for legacy modes
            _static = base_prompt + style_hint
            _dynamic = shared_context or ""
            if intent in ("sre", "both"):
                try:
                    from ..runbooks import select_runbooks

                    _dynamic += "\n\n" + select_runbooks(content)
                except Exception:
                    logger.debug("Runbook selection failed for auto-agent", exc_info=True)
            return build_cached_system_prompt(_static, _dynamic)
    except Exception:
        # Safe fallback
        _static = base_prompt + style_hint
        return build_cached_system_prompt(_static, shared_context or "")


class _AutoChat:
    """An open auto-routed chat: its history, its person, and how a message is answered."""

    def __init__(self, websocket: WebSocket, session_id: str, user: str, user_token: str | None):
        self.websocket = websocket
        self.session_id = session_id
        self.user = user
        self.user_token = user_token
        self.messages: list[dict] = []
        self.last_mode = "sre"

    async def answer(self, data: dict, content: str, number: int) -> None:
        """Route one message, run it, and send the reply."""
        # Fix common typos before classification and tool selection
        content = fix_typos(content)
        turn = _Turn(content=content, number=number, fleet=data.get("fleet", False))
        # Fleet mode -- prefix content with fleet context
        if turn.fleet:
            from ..prompt_builder import FLEET_PREFIX

            turn.content = FLEET_PREFIX + "\n\n" + turn.content

        intent, is_strong, turn.skill, turn.secondary = await _classify_message(turn.content)
        turn.intent = _settle_intent(turn.content, intent, is_strong, self.last_mode)
        config = await _off_loop(build_orchestrated_config, turn.intent, query=turn.content)
        self.last_mode = turn.intent
        logger.info("Auto-agent classified intent=%s strong=%s for session=%s", turn.intent, is_strong, self.session_id)

        # Context from Pulse UI -- sanitize and prefix
        turn.content = (_build_context_prefix(data) or "") + turn.content
        turn_start = len(self.messages)
        self.messages.append({"role": "user", "content": turn.content})

        from ..context_bus import get_context_bus

        ns_match = re.search(r"Namespace:\s*'?([a-zA-Z0-9\-._]+)'?", turn.content)
        if ns_match:
            turn.namespace = ns_match.group(1)
        shared_context = await _off_loop(
            get_context_bus().build_context_prompt, namespace=turn.namespace, viewer=self.user
        )
        system = _turn_prompt(
            turn, config["system_prompt"], list(config["tool_map"].keys()), _apply_style_hint(data), shared_context
        )

        if turn.secondary and get_settings().routing.multi_skill and _model_reachable():
            try:
                await self._answer_with_two_skills(turn)
                return
            except Exception:
                logger.warning("Multi-skill execution failed, falling back to single-skill", exc_info=True)
                # It may have failed after recording a reply; the next request
                # has to end with the person's message.
                _rollback_turn(self.messages, turn_start)
                self.messages.append({"role": "user", "content": turn.content})

        try:
            await self._answer_with_one_skill(turn, system, config)
        except Exception as exc:
            logger.exception("Agent error")
            _rollback_turn(self.messages, turn_start)
            detail, suggestions = _describe_agent_error(exc)
            await self._try_send(
                {
                    "type": "error",
                    "message": detail,
                    "category": "server",
                    "suggestions": suggestions,
                    "operation": "",
                }
            )

    async def _try_send(self, payload: dict) -> None:
        """Send to a client that may already be gone."""
        try:
            await self.websocket.send_json(payload)
        except Exception:
            logger.debug("Client disconnected before %s message (auto-agent)", payload.get("type"), exc_info=True)

    def _remember_reply(self, reply: str) -> None:
        self.messages.append({"role": "assistant", "content": reply})
        _cap_messages(self.messages, get_settings().server.max_conversation_messages)

    async def _publish(self, turn: _Turn, source: str, category: str, text: str, details: dict) -> None:
        """Share what was found with this person's other agents."""
        from ..context_bus import ContextEntry, get_context_bus

        if not text:
            return
        await _off_loop(
            get_context_bus().publish,
            ContextEntry(
                source=source,
                category=category,
                summary=text[:200],
                details=details,
                namespace=turn.namespace,
                owner=self.user,
            ),
        )

    async def _answer_with_two_skills(self, turn: _Turn) -> None:
        """Run two skills side by side and merge what they say."""
        names = [turn.intent, turn.secondary.name]
        await self.websocket.send_json({"type": "multi_skill_start", "skills": names})

        from ..plan_runtime import run_parallel_skills

        result = await run_parallel_skills(
            primary=turn.skill,
            secondary=turn.secondary,
            query=turn.content,
            messages=self.messages,
            client=None,
            websocket=self.websocket,
            session_id=self.session_id,
            user_token=self.user_token,
            current_user=self.user,
        )

        from ..skill_selector import get_last_selection_result

        selection = get_last_selection_result()
        if selection:
            result.primary_confidence = selection.fused_scores.get(turn.intent, 0.0)
            result.secondary_confidence = selection.fused_scores.get(turn.secondary.name, 0.0)

        first, second = result.primary_output.strip(), result.secondary_output.strip()
        if not first or not second:
            await self._send_partial_result(turn, first, second)
            return

        await self.websocket.send_json({"type": "skill_progress", "skill": "synthesis", "status": "running"})
        synthesis = await self._synthesize(turn, result)
        reply = synthesis.unified_response
        await self._save_two_skill_reply(turn, reply)

        # Forward buffered components from both skills
        for comp in result.primary_components + result.secondary_components:
            await self._try_send({"type": "component", "spec": comp, "tool": "parallel"})

        await self._publish(turn, "sre_agent", "diagnosis", result.primary_output, {"mode": turn.intent})
        await self._publish(
            turn,
            "security_agent" if turn.secondary.name == "security" else "sre_agent",
            "diagnosis",
            result.secondary_output,
            {"mode": turn.secondary.name},
        )

        def tokens(kind: str) -> int:
            return result.primary_tokens.get(kind, 0) + result.secondary_tokens.get(kind, 0)

        await self.websocket.send_json(
            {
                "type": "done",
                "full_response": reply,
                "skill_name": turn.intent,
                "duration_ms": result.duration_ms,
                "input_tokens": tokens("input_tokens"),
                "output_tokens": tokens("output_tokens"),
                "multi_skill": {"skills": names, "conflicts": [asdict(c) for c in synthesis.conflicts]},
            }
        )

    async def _synthesize(self, turn: _Turn, result):
        from ..agent import borrow_async_client
        from ..synthesis import synthesize_parallel_outputs

        async def on_text(text: str) -> None:
            await self._try_send({"type": "text_delta", "text": text})

        async with borrow_async_client() as client:
            return await synthesize_parallel_outputs(result, turn.content, client, on_text_delta=on_text)

    async def _save_two_skill_reply(self, turn: _Turn, reply: str) -> None:
        self._remember_reply(reply)
        await _off_loop(
            _persist_multi_skill_turn, self.session_id, turn.content, reply, is_first_turn=(turn.number == 1)
        )

    async def _send_partial_result(self, turn: _Turn, first: str, second: str) -> None:
        """One skill or both came back empty: say so instead of merging."""
        done: dict[str, Any] = {"type": "done"}
        if not first and not second:
            logger.warning("Both skill outputs empty — skipping synthesis")
            reply = "Both skills returned empty results. Please try rephrasing your query."
            done["skill_name"] = turn.intent
        else:
            names = [turn.intent, turn.secondary.name]
            answered, empty = names if first else reversed(names)
            logger.warning("Skill '%s' returned empty output — using '%s' only", empty, answered)
            reply = f"*Note: {empty} skill did not return results.*\n\n{first or second}"
            done["skill_name"] = answered
            done["multi_skill"] = {"skills": names, "empty_skill": empty}
        done["full_response"] = reply
        await self._save_two_skill_reply(turn, reply)
        await self.websocket.send_json({"type": "text_delta", "text": reply})
        await self.websocket.send_json(done)

    async def _answer_with_one_skill(self, turn: _Turn, system, config: dict) -> None:
        result = await _run_agent_ws(
            self.websocket,
            self.messages,
            system,
            config["tool_defs"],
            config["tool_map"],
            config["write_tools"],
            self.session_id,
            current_user=self.user,
            mode=turn.intent,
            turn_number=turn.number,
            user_query=turn.content,
            user_token=self.user_token,
        )
        # Unpack response + metadata tuple
        reply, meta = result if isinstance(result, tuple) else (result, {})
        self._remember_reply(reply)

        # Persist messages to chat history (single commit)
        try:
            from ..chat_history import save_turn

            await _off_loop(save_turn, self.session_id, turn.content, reply, is_first_turn=(turn.number == 1))
        except Exception:
            logger.debug("Failed to persist chat messages", exc_info=True)

        await self._publish(
            turn,
            "sre_agent" if turn.intent == "sre" else "security_agent",
            "user_resolution" if "resolved" in reply.lower() else "diagnosis",
            reply,
            {"mode": turn.intent, "full_length": len(reply)},
        )
        await self._try_send(
            {
                "type": "done",
                "full_response": reply,
                "skill_name": turn.intent,
                "tool_count": meta.get("tool_count", 0),
                "duration_ms": meta.get("duration_ms", 0),
                "input_tokens": meta.get("input_tokens", 0),
                "output_tokens": meta.get("output_tokens", 0),
            }
        )
        await self._record_skill_use(turn, meta)

    async def _record_skill_use(self, turn: _Turn, meta: dict) -> None:
        """Record the skill invocation for analytics (with tool/token data)."""
        try:
            from ..skill_analytics import record_skill_invocation
            from ..skill_loader import get_skill

            skill = get_skill(turn.intent)
            await _off_loop(
                record_skill_invocation,
                session_id=self.session_id,
                user_id=self.user or "anonymous",
                skill_name=turn.intent,
                skill_version=skill.version if skill else 0,
                query_summary=turn.content[:200],
                tools_called=meta.get("tools_called"),
                duration_ms=meta.get("duration_ms", 0),
                input_tokens=meta.get("input_tokens", 0),
                output_tokens=meta.get("output_tokens", 0),
            )
        except Exception:
            logger.debug("Failed to record skill invocation", exc_info=True)


def _model_reachable() -> bool:
    """Whether the circuit breaker lets a two-skill run start."""
    try:
        from ..agent import _circuit_breaker

        if _circuit_breaker and not _circuit_breaker.allow_request():
            logger.info("Circuit breaker OPEN — degrading to single-skill")
            return False
    except Exception:
        logger.debug("Circuit breaker check failed", exc_info=True)
    return True


async def websocket_auto_agent(websocket: WebSocket):
    """Unified agent endpoint -- auto-routes between SRE and Security based on query intent."""
    # Token authentication -- same pattern as /ws/agent
    client_token = _verify_ws_token(websocket)
    if not client_token:
        await websocket.close(4001, "Unauthorized")
        return
    if await _reject_without_user_token(websocket):
        return

    if await _check_agent_limit(websocket):
        return

    await websocket.accept()
    global _active_agent_count
    _active_agent_count += 1
    session_id = str(uuid.uuid4())
    _ws_alive[session_id] = True
    message_timestamps: list[float] = []

    # Extract user OAuth token for forwarding to K8s API
    user_token = extract_user_token(websocket.headers)

    # Extract user identity for view tools
    try:
        ws_user = await _off_loop(
            _get_current_user,
            x_forwarded_access_token=websocket.headers.get("x-forwarded-access-token"),
            x_forwarded_user=websocket.headers.get("x-forwarded-user"),
        )
    except HTTPException:
        logger.warning("WebSocket session %s: no valid user token, view operations will be unavailable", session_id)
        ws_user = "anonymous"

    structlog.contextvars.bind_contextvars(user=ws_user)
    from ..request_context import set_current_user

    set_current_user(ws_user)

    # Persist chat session
    try:
        from ..chat_history import create_session

        await _off_loop(create_session, session_id, ws_user, "auto")
    except Exception:
        logger.debug("Failed to create chat session record", exc_info=True)

    # Message queue for incoming messages while agent is running
    chat = _AutoChat(websocket, session_id, ws_user, user_token)
    incoming: asyncio.Queue = asyncio.Queue()
    _receive_loop = _make_receive_loop(websocket, session_id, chat.messages, incoming)
    receive_task = asyncio.create_task(_receive_loop())
    turn_counter = 0

    try:
        while True:
            data = await incoming.get()
            if data is None:
                break  # Client disconnected

            msg_type = data.get("type")
            if msg_type != "message":
                continue

            turn_counter += 1

            # Rate limiting
            now = time.time()
            message_timestamps[:] = [t for t in message_timestamps if now - t < 60]
            if len(message_timestamps) >= MAX_MESSAGES_PER_MINUTE:
                await websocket.send_json({"type": "error", "message": "Rate limited. Max 10 messages per minute."})
                continue
            message_timestamps.append(now)

            content = data.get("content", "").strip()
            content = content[:8000]
            if not content:
                continue
            await chat.answer(data, content, turn_counter)

    except Exception:
        logger.exception("WebSocket error")
    finally:
        receive_task.cancel()
        try:
            await receive_task
        except asyncio.CancelledError:
            pass
        # Cancel any pending confirmation future so agent thread unblocks immediately
        future = _pending_confirms.pop(session_id, None)
        if future and not future.done():
            future.cancel()
        _pending_nonces.pop(session_id, None)
        _pending_timestamps.pop(session_id, None)
        _ws_alive.pop(session_id, None)
        _active_agent_count = max(0, _active_agent_count - 1)
        structlog.contextvars.unbind_contextvars("session_id", "user", "endpoint")


# -- Protocol v2: /ws/monitor -----------------------------------------------


async def websocket_monitor(websocket: WebSocket):
    """WebSocket endpoint for autonomous cluster monitoring (Protocol v2).

    Server pushes: finding, prediction, action_report, monitor_status
    Client sends: subscribe_monitor, action_response, get_fix_history
    """
    # Token authentication
    client_token = _verify_ws_token(websocket)
    if not client_token:
        await websocket.close(4001, "Unauthorized")
        return

    # Connection limit
    if len(_active_monitor_sessions) >= get_settings().server.max_monitor_clients:
        await websocket.close(4008, "Too many monitor connections")
        return

    await websocket.accept()
    structlog.contextvars.bind_contextvars(endpoint="monitor")
    logger.info("Monitor client connected")

    # Wait for subscribe_monitor message to get config
    # Server-side trust level cap: client cannot escalate beyond this
    max_trust_level = get_settings().monitor.max_trust_level
    trust_level = 1
    auto_fix_categories: list[str] = []

    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        data = json.loads(raw)
        if data.get("type") == "subscribe_monitor":
            requested_trust = data.get("trustLevel", 1)
            # Clamp to server-configured maximum -- client cannot escalate
            try:
                trust_level = max(0, min(int(requested_trust), max_trust_level))
            except (ValueError, TypeError):
                logger.warning("Invalid trust level %r, defaulting to 1", requested_trust)
                trust_level = 1
            auto_fix_categories = [
                str(c) for c in (data.get("autoFixCategories") or []) if isinstance(c, str) and len(c) < 64
            ]
            logger.info(
                "Monitor subscribed: trust=%d (requested=%s, max=%d) categories=%s",
                trust_level,
                requested_trust,
                max_trust_level,
                auto_fix_categories,
            )
    except (TimeoutError, Exception):
        logger.debug("Monitor subscribe handshake failed, using defaults", exc_info=True)

    try:
        monitor_user: str | None = await _off_loop(
            _get_current_user,
            x_forwarded_access_token=websocket.headers.get("x-forwarded-access-token"),
            x_forwarded_user=websocket.headers.get("x-forwarded-user"),
        )
    except HTTPException:
        monitor_user = None  # may watch, may not answer proposals

    client = MonitorClient(websocket, trust_level, auto_fix_categories, user=monitor_user)
    ws_id = str(uuid.uuid4())
    _ws_alive[ws_id] = True
    _active_monitor_sessions[ws_id] = client

    # Get or create the singleton ClusterMonitor and subscribe this client
    monitor = await get_cluster_monitor()
    await monitor.subscribe(client)

    # Normally running since startup; this covers a loop that failed to start.
    monitor.ensure_running()

    # Listen for client messages (with rate limiting)
    message_timestamps: list[float] = []

    try:
        while True:
            raw = await websocket.receive_text()

            # Opportunistic cleanup of stale pending confirms
            _cleanup_stale_pending()

            # H6: message size check (matching the agent WS pattern)
            if len(raw) > MAX_MESSAGE_SIZE:
                await websocket.send_json({"type": "error", "message": "Message too large"})
                continue

            # Rate limiting (same as /ws/agent)
            now = time.time()
            message_timestamps[:] = [t for t in message_timestamps if now - t < 60]
            if len(message_timestamps) >= MAX_MESSAGES_PER_MINUTE:
                await websocket.send_json({"type": "error", "message": "Rate limited. Max 10 messages per minute."})
                continue
            message_timestamps.append(now)

            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "Invalid JSON"})
                continue

            msg_type = data.get("type")

            if msg_type == "trigger_scan":
                # H1: check scan lock before creating a new task to prevent overlapping scans
                if monitor._scan_lock.locked():
                    logger.info("Manual scan skipped -- scan already in progress")
                    await websocket.send_json({"type": "error", "message": "Scan already in progress"})
                else:
                    logger.info("Manual scan triggered by client")
                    asyncio.create_task(monitor.run_scan())

            elif msg_type == "action_response":
                action_id = data.get("actionId", "")
                if not isinstance(action_id, str) or len(action_id) > 200:
                    continue
                approved = data.get("approved", False)
                if not isinstance(approved, bool):
                    await websocket.send_json({"type": "error", "message": "approved must be a boolean"})
                    continue
                if not client.can_approve:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "message": "This session cannot answer fix proposals: it needs a signed-in user "
                            "and ask-first trust (level 2 or higher).",
                        }
                    )
                    continue
                handled = client.resolve_action_response(action_id, approved)
                logger.info("Action response: id=%s approved=%s handled=%s", action_id, approved, handled)
                if handled:
                    from ..inbox import record_interaction

                    await _off_loop(
                        record_interaction,
                        actor=client.user or "monitor_user",
                        interaction_type="approve_fix" if approved else "reject_fix",
                        action_id=action_id,
                        decision="approved" if approved else "rejected",
                    )

            elif msg_type == "set_disabled_scanners":
                scanner_ids = data.get("scannerIds", [])
                if isinstance(scanner_ids, list):
                    client.disabled_scanners = {str(s) for s in scanner_ids if isinstance(s, str) and len(s) < 64}
                    logger.info("Disabled scanners updated: %s", client.disabled_scanners)
                    await websocket.send_json(
                        {"type": "ack", "message": f"Disabled {len(client.disabled_scanners)} scanners"}
                    )

            elif msg_type == "get_fix_history":
                filters = data.get("filters")
                try:
                    page = int(data.get("page", 1))
                except (TypeError, ValueError):
                    page = 1
                result = await _off_loop(get_fix_history, page=page, filters=filters)
                await websocket.send_json({"type": "fix_history", **result})

    except WebSocketDisconnect:
        logger.info("Monitor client disconnected")
    except Exception as e:
        logger.error("Monitor WebSocket error: %s", e)
    finally:
        await monitor.unsubscribe(client)
        # The scan loop is the server's, not this client's: it keeps running with
        # no browser connected. Stopping it here when the last tab closed left
        # the cluster unwatched until someone opened Pulse again.
        _ws_alive.pop(ws_id, None)
        structlog.contextvars.unbind_contextvars("session_id", "user", "endpoint")
        _active_monitor_sessions.pop(ws_id, None)
