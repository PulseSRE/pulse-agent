"""FastAPI app instance and lifespan management.

Protocol Version: 2 (see API_CONTRACT.md for full specification)

Exposes the SRE and Security agents over WebSocket for integration
with the OpenShift Pulse web UI. V2 adds /ws/monitor for autonomous scanning.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import uuid
from contextlib import asynccontextmanager
from importlib.metadata import version as pkg_version

import structlog
from fastapi import Depends, FastAPI, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from ..agent import ALL_TOOLS as SRE_ALL_TOOLS
from ..config import get_settings
from ..monitor import get_investigation_stats, is_autofix_paused
from ..security_agent import ALL_TOOLS as SEC_ALL_TOOLS
from .analytics_rest import recommendations_router
from .analytics_rest import router as analytics_router
from .auth import verify_token
from .changes_rest import router as changes_router
from .chat_rest import router as chat_router
from .debug_rest import router as debug_router
from .episode_rest import router as episode_router
from .eval_rest import router as eval_router
from .fix_rest import router as fix_router
from .inbox_rest import router as inbox_router
from .memory_rest import router as memory_router
from .metrics_rest import router as metrics_router
from .monitor_rest import router as monitor_router
from .scanner_rest import router as scanner_router
from .skill_rest import router as skill_router
from .tools_rest import router as tools_router
from .topology_rest import router as topology_router
from .views import router as views_router
from .ws_endpoints import websocket_auto_agent, websocket_monitor

logger = logging.getLogger("pulse_agent.api")

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")

_mcp_shutdown = threading.Event()


class CorrelationMiddleware(BaseHTTPMiddleware):
    """Injects a request ID into structlog context for every HTTP request."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        request_id_var.set(rid)
        structlog.contextvars.bind_contextvars(request_id=rid)
        try:
            response = await call_next(request)
            response.headers["x-request-id"] = rid
            return response
        finally:
            structlog.contextvars.unbind_contextvars("request_id")


async def _connect_mcp_with_retry(skills: dict, *, initial_backoff: float = 30, max_backoff: float = 300) -> None:
    """Connect each skill's MCP server, retrying the ones that fail until they connect.

    connect_mcp_server's own retries span ~26s, which covers a sidecar that is
    merely slow. It does not cover an MCP server that is still crash-looping,
    or one rescheduled by a node drain, and startup used to be the only attempt
    ever made: the failure was cached and the agent reported "Connection
    refused" against a server that had been healthy for an hour. Recovering
    needed a pod restart, which is not something an operator-managed stack
    should ask for. Keep retrying the ones that failed, backing off so a
    genuinely absent server costs one log line every few minutes rather than a
    hot loop.

    This covers a connection that fails from the start. A connection that
    succeeded and later drops is not retried here.
    """
    import asyncio

    from ..mcp_client import connect_skill_mcp
    from ..skill_loader import revalidate_skills

    pending = [s for s in skills.values() if (s.path / "mcp.yaml").exists()]
    backoff = initial_backoff
    while pending and not _mcp_shutdown.is_set():
        still_failing = []
        for skill in pending:
            if _mcp_shutdown.is_set():
                break
            try:
                conn = await asyncio.to_thread(connect_skill_mcp, skill.name, skill.path, builtin=skill.builtin)
                if _mcp_shutdown.is_set():
                    break
                if conn and conn.connected:
                    logger.info("MCP connected for skill '%s': %d tools", skill.name, len(conn.tools))
                elif conn:
                    logger.warning("MCP failed for skill '%s': %s", skill.name, conn.error)
                    still_failing.append(skill)
            except Exception as e:
                logger.warning("MCP init failed for skill '%s': %s", skill.name, e)
                still_failing.append(skill)

        revalidate_skills()

        pending = still_failing
        if not pending or _mcp_shutdown.is_set():
            break
        logger.info(
            "MCP retry for %d skill(s) in %ds: %s",
            len(pending),
            backoff,
            ", ".join(s.name for s in pending),
        )
        # Wait on the shutdown event rather than sleeping, so shutdown is not
        # delayed by up to `backoff` seconds. _mcp_shutdown is a
        # threading.Event (it is set from non-async teardown), so its blocking
        # wait goes to a worker thread; it returns True when set and False on
        # timeout.
        if await asyncio.to_thread(_mcp_shutdown.wait, backoff):
            break
        backoff = min(backoff * 2, max_backoff)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Verify k8s connectivity and auth config on startup."""
    from ..logging_config import configure_logging

    configure_logging()
    from ..logging_config import install_token_redaction

    install_token_redaction()
    # Ensure pulse_agent loggers are at INFO so monitor scan output is visible
    logging.getLogger("pulse_agent").setLevel(logging.INFO)

    if not get_settings().server.ws_token:
        logger.critical(
            "PULSE_AGENT_WS_TOKEN is not set. All WebSocket and REST requests will be rejected "
            "(4001 / 503) until it is set."
        )
    if get_settings().agent.dev_user:
        logger.warning(
            "PULSE_AGENT_DEV_USER is set to '%s'. This is a local-development fallback used only "
            "when no OAuth proxy identity headers are present; it must not be set in a deployment "
            "behind oauth-proxy.",
            get_settings().agent.dev_user,
        )
    try:
        from ..k8s_client import get_core_client

        get_core_client().list_namespace(limit=1)
        logger.info("Connected to cluster")
    except Exception:
        logger.warning("Cannot connect to cluster -- tools may fail")
    # Populate tool registry (ensures all @beta_tool modules are imported)
    from ..tool_discovery import discover_tools

    _tools = discover_tools()
    logger.info("Discovered %d tools in registry", len(_tools))

    import asyncio

    _mcp_shutdown.clear()
    mcp_task = None
    try:
        # Replay persisted skills onto disk before loading. Runtime-created and
        # scaffolded skills live on the container's overlay filesystem, so
        # without this every restart silently discards them (see skill_store).
        try:
            from ..eval_store import hydrate_evals_dirs
            from ..plan_store import hydrate_plans_dir
            from ..skill_store import hydrate_skills_dir

            hydrate_skills_dir()
            hydrate_plans_dir()
            # Into the writable evals dir — hydrating into the package dir
            # fails with EACCES on every boot under the cluster's arbitrary
            # UID, so nothing persisted was ever restored there.
            hydrate_evals_dirs()
        except Exception:
            logger.warning("Could not restore persisted artifacts", exc_info=True)

        from ..skill_loader import load_skills

        skills = load_skills()
        logger.info("Loaded %d skill packages", len(skills))

        # Durable plan execution worker — inert without a configured host.
        temporal_shutdown = None
        temporal_task = None
        if get_settings().temporal.host:
            from ..temporal.worker import run_worker

            temporal_shutdown = asyncio.Event()
            temporal_task = asyncio.create_task(run_worker(temporal_shutdown))

        # Connect MCP servers in background (non-blocking — sidecar may take 15-30s)
        mcp_task = asyncio.create_task(_connect_mcp_with_retry(skills))
    except Exception as e:
        logger.warning("Skill loading failed: %s", e)

    # Initialize memory system if enabled
    if get_settings().agent.memory:
        try:
            from ..memory import MemoryManager, set_manager

            manager = MemoryManager()
            set_manager(manager)
            logger.info("Memory system initialized")
        except Exception as e:
            logger.warning("Memory system init failed: %s", e)

    # Sweep inbox items stuck in agent_reviewing from previous run
    try:
        from ..inbox import sweep_stale_items

        swept = sweep_stale_items()
        if swept:
            logger.info("Swept %d stale inbox items back to 'new'", swept)
    except Exception:
        logger.debug("Inbox startup sweep failed", exc_info=True)

    # Event loop health watchdog — logs when the loop is blocked
    async def _event_loop_watchdog():
        while True:
            start = asyncio.get_running_loop().time()
            await asyncio.sleep(5)
            lag = asyncio.get_running_loop().time() - start - 5.0
            if lag > 0.5:
                logger.warning("Event loop lag: %.2fs", lag)

    watchdog_task = asyncio.create_task(_event_loop_watchdog())

    # Start the cluster monitor here, not when a browser connects.
    #
    # It used to start inside the /ws/monitor handler, which meant the agent
    # scanned the cluster only while somebody had the UI open. Scan history on
    # a live cluster shows exactly that shape: bursts a minute apart while
    # someone was looking, then hours of nothing. An overnight incident was
    # therefore only partly observed, and every claim about autonomous or
    # overnight monitoring was untrue whenever the tab was closed.
    #
    # The WS handler still starts it if it somehow is not running, so a
    # connecting client never waits on this.
    monitor_task = None
    try:
        from ..monitor import get_cluster_monitor

        _monitor = await get_cluster_monitor()
        if not _monitor.running:
            monitor_task = asyncio.create_task(_monitor.run_loop())
            logger.info("Monitor scan loop started (interval %ds)", _monitor.scan_interval)
    except Exception:
        logger.exception("Monitor scan loop failed to start — the cluster is not being scanned")

    # Pulse in Slack (docs/SLACK.md): off unless PULSE_AGENT_SLACK_ENABLED.
    slack_tasks: list[asyncio.Task] = []
    try:
        from ..slack import service as slack_service

        slack_tasks = slack_service.start()
    except Exception:
        logger.exception("Slack chat failed to start")

    yield

    if slack_tasks:
        from ..slack import service as slack_service

        await slack_service.stop(slack_tasks)
    watchdog_task.cancel()
    if monitor_task is not None and not monitor_task.done():
        monitor_task.cancel()

    # Signal MCP background loop to stop, then disconnect, then cancel the task
    if temporal_shutdown is not None:
        temporal_shutdown.set()
    if temporal_task is not None:
        temporal_task.cancel()

    _mcp_shutdown.set()
    try:
        from ..mcp_client import disconnect_all

        disconnect_all()
    except Exception:
        logger.debug("MCP disconnect cleanup failed", exc_info=True)

    if mcp_task is not None and not mcp_task.done():
        mcp_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(mcp_task), timeout=5.0)
        except (asyncio.CancelledError, TimeoutError):
            pass

    # Stop monitor scan loop gracefully
    try:
        from ..monitor.cluster_monitor import _cluster_monitor

        if _cluster_monitor is not None:
            _cluster_monitor.running = False
            for task in _cluster_monitor._investigation_tasks:
                if not task.done():
                    task.cancel()
            logger.info("Monitor scan loop stopped")
    except Exception:
        logger.debug("Monitor shutdown failed", exc_info=True)

    try:
        from ..async_db import reset_async_database
        from ..async_k8s import close_async_clients

        await reset_async_database()
        await close_async_clients()
    except Exception:
        logger.debug("Async cleanup failed", exc_info=True)


def _get_agent_version() -> str:
    try:
        return pkg_version("openshift-sre-agent")
    except Exception:
        return "dev"


app = FastAPI(title="Pulse Agent API", version=_get_agent_version(), lifespan=lifespan)
app.add_middleware(CorrelationMiddleware)

from ..observability import BUILD_INFO

BUILD_INFO.info({"version": _get_agent_version()})

PROTOCOL_VERSION = "2"

# Include REST routers
app.include_router(tools_router)
app.include_router(monitor_router)
app.include_router(scanner_router)
app.include_router(fix_router)
app.include_router(memory_router)
app.include_router(eval_router)
app.include_router(views_router)
app.include_router(chat_router)
app.include_router(skill_router)
app.include_router(analytics_router)
app.include_router(recommendations_router)
app.include_router(topology_router)
app.include_router(metrics_router)
app.include_router(inbox_router)
app.include_router(episode_router)
app.include_router(changes_router)
app.include_router(debug_router)

from .rbac_history_rest import router as rbac_history_router
from .readiness_rest import router as readiness_router

app.include_router(readiness_router)
app.include_router(rbac_history_router)

# Prometheus scrape endpoint. Mounted AFTER the routers on purpose: a Starlette
# Mount matches on path prefix, so mounting "/metrics" first swallowed every
# /metrics/* REST route registered later -- /metrics/fix-success-rate,
# /metrics/response-latency and /metrics/eval-trend all reached the scrape app
# instead, returning exposition text with a 200 and skipping FastAPI's query
# validation entirely. Registering the routers first lets those exact paths win
# while "/metrics" itself still falls through to the mount, so the
# ServiceMonitor scrape target is unchanged.
from prometheus_client import make_asgi_app as _make_metrics_app

app.mount("/metrics", _make_metrics_app())

# Register WebSocket endpoints
# /ws/agent — ORCA-routed chat (routes to any of 7 skills)
# /ws/monitor — background scanner push (findings, predictions, actions)
app.websocket("/ws/agent")(websocket_auto_agent)
app.websocket("/ws/monitor")(websocket_monitor)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/version")
async def version():
    """API protocol version. UI checks this on connect to detect mismatches."""
    from ..skill_loader import list_skills

    return {
        "protocol": PROTOCOL_VERSION,
        "agent": _get_agent_version(),
        "tools": len(__import__("sre_agent.tool_registry", fromlist=["TOOL_REGISTRY"]).TOOL_REGISTRY)
        or len(SRE_ALL_TOOLS) + len(SEC_ALL_TOOLS),
        "skills": len(list_skills()),
        "features": ["component_specs", "ws_token_auth", "rate_limiting", "monitor", "fix_history", "predictions"],
    }


@app.get("/health")
async def health(_auth=Depends(verify_token)):
    from ..agent import _circuit_breaker
    from ..db import get_database
    from ..error_tracker import get_tracker

    tracker = get_tracker()
    summary = tracker.get_summary()

    try:
        db_healthy = get_database().health_check()
    except Exception:
        db_healthy = False

    degraded = _circuit_breaker.is_open or not db_healthy
    return {
        "status": "degraded" if degraded else "ok",
        "database": "ok" if db_healthy else "unavailable",
        "circuit_breaker": {
            "state": _circuit_breaker.state,
            "failure_count": _circuit_breaker.failure_count,
            "recovery_timeout": _circuit_breaker.recovery_timeout,
        },
        "errors": {
            "total": summary["total"],
            "by_category": summary["by_category"],
            "recent": tracker.get_recent(limit=5),
        },
        "investigations": get_investigation_stats(),
        "autofix_paused": is_autofix_paused(),
    }
