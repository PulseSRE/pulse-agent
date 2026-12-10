"""The sign-in pages, served on their own port (docs/SLACK.md).

These are the only agent pages a browser reaches without oauth-proxy, so they
live in a separate app on a separate port: the Route the operator creates
points at this port, and nothing else the agent serves is reachable through
it. Three paths: ``start``, ``callback`` and ``healthz``.
"""

from __future__ import annotations

import html
import logging

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from . import signin
from .auth_backends import CALLBACK_PATH, SignInError

logger = logging.getLogger("pulse_agent.slack")

app = FastAPI(title="Pulse Slack sign-in", docs_url=None, redoc_url=None, openapi_url=None)

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>{title}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1.5rem;color:#1b1d21}}
h1{{font-size:1.25rem;margin:0 0 .5rem}}p{{margin:.25rem 0;color:#454951}}</style></head>
<body><h1>{title}</h1><p>{body}</p></body></html>"""

# The page carries a sign-in code in its URL: don't let it be cached, framed
# or leaked through the Referer header.
_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        _PAGE.format(title=html.escape(title), body=html.escape(body)), status_code=status, headers=_HEADERS
    )


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    return "ok"


@app.get(signin.START_PATH)
async def start(s: str = Query("", max_length=128)):
    if not s:
        return _page("Sign-in link incomplete", "Ask Pulse in Slack for a new sign-in link.", 400)
    try:
        url = await signin.start_redirect(s)
    except SignInError as e:
        return _page("Can't sign in", str(e), 400)
    return RedirectResponse(url, status_code=302, headers=_HEADERS)


@app.get(CALLBACK_PATH)
async def callback(
    state: str = Query("", max_length=128),
    code: str = Query("", max_length=4096),
    error: str = Query("", max_length=200),
):
    if error:
        # The person cancelled, or the login server refused. Leave the link
        # unspent: they can try the same link again until it expires.
        return _page("Sign-in cancelled", f"The login server said: {error}. You can close this tab.", 400)
    if not state or not code:
        return _page("Sign-in incomplete", "Ask Pulse in Slack for a new sign-in link.", 400)
    try:
        identity = await signin.complete(state, code)
    except SignInError as e:
        return _page("Can't sign in", str(e), 400)
    except Exception:
        logger.exception("Slack sign-in failed")
        return _page("Can't sign in", "Something went wrong on Pulse's side. Ask Pulse in Slack for a new link.", 500)

    try:
        from .web_api import dm

        await dm(identity.slack_user_id, f"{signin.describe(identity)} Ask me anything about the cluster.")
    except Exception as e:
        # Signed in either way; the page says so.
        logger.warning("Could not DM Slack user after sign-in: %s", type(e).__name__)
    return _page("You're signed in", f"Pulse will act as {identity.username} in Slack. You can close this tab.")


async def serve(port: int) -> None:
    """Run the sign-in pages until cancelled (started from the API lifespan)."""
    import uvicorn

    config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning", access_log=False)
    await _quiet_server_class()(config).serve()


def _quiet_server_class():
    import contextlib

    import uvicorn

    class QuietServer(uvicorn.Server):
        """A second uvicorn in the same process must not take over SIGINT/SIGTERM."""

        @contextlib.contextmanager
        def capture_signals(self):
            yield

    return QuietServer
