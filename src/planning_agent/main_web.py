"""FastAPI web interface for the planning agent."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import logfire

from fastapi import Depends, FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from .chat_session import BuildCtxFn, CreateAgentFn, open_session
from .config import DEBUG_MODE
from . import config
from .main_nightly import run_nightly
from .auth import (
    build_auth_url,
    check_allowed_email,
    exchange_code,
    get_session,
    is_calendar_state,
    require_session,
    save_credentials,
    set_session,
    set_state_cookie,
    set_verifier_cookie,
    verify_email,
    verify_state_cookie,
    get_verifier_cookie,
)
from .context import (
    CALENDAR_NEEDS_RECONNECT,
    CALENDAR_NOT_CONNECTED,
)
from .extraction import run_extraction
from .notes_mcp import PATH as MCP_PATH, notes_mcp
from .replan_today import build_today_context, create_today_agent
from .settings_api import router as settings_router
from .sunday_review import build_sunday_context, create_sunday_agent
from .version import GIT_COMMIT

logger = logging.getLogger("planning-agent")

_STATIC = Path(__file__).parent / "static"

logfire.configure(
    service_name="planning-agent",
    send_to_logfire="if-token-present",
)
logfire.instrument_pydantic_ai()


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncGenerator[None]:
    async with notes_mcp.lifespan():
        yield


app = FastAPI(title="Planning Agent", lifespan=_lifespan)
logfire.instrument_fastapi(app)
app.include_router(settings_router)
app.router.routes.append(Route(MCP_PATH, endpoint=notes_mcp))


# ---------------------------------------------------------------------------
# Health check (no auth required)
# ---------------------------------------------------------------------------

@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({
        "status": "ok",
        "version": GIT_COMMIT,
    })


# ---------------------------------------------------------------------------
# Internal: nightly replan trigger (bearer-token auth)
# ---------------------------------------------------------------------------

@app.post("/internal/nightly-replan")
async def internal_nightly_replan(
    request: Request,
    dry_run: bool = False,
) -> JSONResponse:
    """Trigger the nightly replan job.

    Auth: Bearer token in `Authorization` header, compared
    against the `NIGHTLY_REPLAN_TOKEN` env var via constant-time
    comparison. Intended to be called by a Fly scheduled Machine.
    """
    import secrets

    expected = config.NIGHTLY_REPLAN_TOKEN
    if not expected:
        return JSONResponse(
            {"error": "nightly replan disabled"},
            status_code=503,
        )

    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(
        token, expected,
    ):
        return JSONResponse(
            {"error": "unauthorized"}, status_code=401,
        )

    try:
        moves = await run_nightly(dry_run=dry_run)
    except Exception as exc:
        logger.exception("nightly replan failed")
        return JSONResponse(
            {"error": f"{type(exc).__name__}: {exc}"},
            status_code=500,
        )

    return JSONResponse({
        "ok": True,
        "dry_run": dry_run,
        "moved": len(moves),
        "moves": [
            {"task_id": tid, "content": content,
             "target_day": day.isoformat()}
            for tid, content, day in moves
        ],
    })


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
async def login_page() -> str:
    return (_STATIC / "login.html").read_text(
        encoding="utf-8"
    )


@app.get("/login/google")
async def login_google() -> Response:
    return _to_google(calendar=False)


@app.get("/calendar/connect")
async def calendar_connect(
    _: str = Depends(require_session),
) -> Response:
    """Ask Google for calendar access (requires login)."""
    return _to_google(calendar=True)


def _to_google(calendar: bool) -> Response:
    auth_url, state, verifier = build_auth_url(calendar)
    response = RedirectResponse(
        url=auth_url, status_code=303
    )
    set_state_cookie(response, state)
    set_verifier_cookie(response, verifier)
    return response


@app.get("/oauth/callback")
async def oauth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
) -> Response:
    if error or not code:
        return RedirectResponse(
            url="/login?error=1", status_code=303
        )

    try:
        verify_state_cookie(request, state)
        verifier = get_verifier_cookie(request)
        creds = exchange_code(code, state, verifier)
        email = verify_email(creds)
        check_allowed_email(email)
        if is_calendar_state(state):
            save_credentials(creds)
    except Exception:
        logger.exception("OAuth callback failed")
        return RedirectResponse(
            url="/login?error=1", status_code=303
        )

    response = RedirectResponse(url="/", status_code=303)
    set_session(response, email)
    return response


@app.get("/logout")
async def logout() -> Response:
    response = RedirectResponse(
        url="/login", status_code=303
    )
    response.delete_cookie("pa_session")
    return response


# ---------------------------------------------------------------------------
# Chat UI
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index(
    _: str = Depends(require_session),
) -> str:
    """Serve the chat UI (requires login)."""
    html = (_STATIC / "index.html").read_text(
        encoding="utf-8"
    )
    return html.replace(
        'id="version-label"',
        f'id="version-label" data-v="{GIT_COMMIT}"',
    )


@app.get("/today", response_class=HTMLResponse)
async def today_page(
    _: str = Depends(require_session),
) -> str:
    """Serve the on-demand re-plan-today UI (requires login)."""
    html = (_STATIC / "today.html").read_text(
        encoding="utf-8"
    )
    return html.replace(
        'id="version-label"',
        f'id="version-label" data-v="{GIT_COMMIT}"',
    )


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(
    _: str = Depends(require_session),
) -> str:
    """Serve the settings UI (requires login)."""
    html = (_STATIC / "settings.html").read_text(
        encoding="utf-8"
    )
    return html.replace(
        'id="version-label"',
        f'id="version-label" data-v="{GIT_COMMIT}"',
    )


async def _run_session(
    ws: WebSocket,
    mode: str,
    build_ctx: BuildCtxFn,
    create_agent_fn: CreateAgentFn,
    run_extraction_on_close: bool,
) -> None:
    """Connect a page to its planning mode's chat session.

    The session (see ``chat_session``) outlives the connection; this
    only passes on what the page sends. ``?new=1`` starts a new one.
    Auth and ``ws.accept()`` must be handled by the route
    before calling this.
    """
    try:
        session = open_session(
            mode,
            start_new=ws.query_params.get("new") == "1",
            build_ctx=build_ctx,
            create_agent=create_agent_fn,
            finish=end_session if run_extraction_on_close else None,
        )
    except Exception as exc:
        logger.exception(
            "context build failed; closing socket"
        )
        try:
            await ws.send_json({
                "type": "error",
                "content": f"Could not load context: {exc}",
            })
        finally:
            await ws.close(code=1011)
        return

    try:
        if session.ctx.calendar_snapshot in (
            CALENDAR_NEEDS_RECONNECT,
            CALENDAR_NOT_CONNECTED,
        ):
            await ws.send_json({
                "type": "calendar_reconnect",
                "url": "/calendar/connect",
            })
        session.debug_enabled = DEBUG_MODE
        await session.attach(ws)
        while True:
            data = await ws.receive_json()
            msg_type = data.get("type")
            if msg_type == "chat":
                await session.say(
                    data.get("content", ""),
                    str(data.get("id", "")),
                )
            elif msg_type == "confirm_response":
                session.answer(
                    data.get("id", ""),
                    bool(data.get("approved")),
                )
            elif msg_type == "set_debug":
                session.debug_enabled = bool(data.get("enabled"))
            elif msg_type == "ping":
                await ws.send_json({"type": "pong"})
    except (WebSocketDisconnect, RuntimeError):
        # RuntimeError: the page was already closed when we read
        # from it or wrote to it.
        logger.info("Page disconnected")
    finally:
        session.detach(ws)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    """Handle a Sunday review chat session over WebSocket.

    Message protocol (JSON):

    Client → Server:
      {"type": "chat", "content": "...", "id": "..."}
      {"type": "confirm_response",
       "id": "...", "approved": true|false}
      {"type": "ping"}

    Server → Client:
      {"type": "restore", "log": [{"role", "text"}],
       "streaming": bool, "busy": bool, "confirms": [...]}
      {"type": "debug_state", "enabled": bool}  (ready to chat)
      {"type": "chunk", "content": "..."}
      {"type": "message_done"}
      {"type": "confirm",
       "id": "...", "tool": "...", "detail": "..."}
      {"type": "error", "content": "..."}
    """
    email = get_session(ws)  # type: ignore[arg-type]
    if not email:
        await ws.close(code=4403)
        return

    await ws.accept()
    await _run_session(
        ws,
        "week",
        build_sunday_context,
        create_sunday_agent,
        run_extraction_on_close=True,
    )


@app.websocket("/ws/today")
async def websocket_today_endpoint(ws: WebSocket) -> None:
    """Handle an on-demand re-plan-today chat session.

    Same protocol as /ws but with the narrow today context,
    the today-mode agent, and no post-session extraction.
    """
    email = get_session(ws)  # type: ignore[arg-type]
    if not email:
        await ws.close(code=4403)
        return

    await ws.accept()
    await _run_session(
        ws,
        "today",
        build_today_context,
        create_today_agent,
        run_extraction_on_close=False,
    )


async def end_session(
    history: list[Any],
    session_id: str | None = None,
) -> bool:
    """Run post-session cleanup: extract memories if the
    session had any messages. Returns False if that failed.

    A session that went on after its notes were written gets them
    written again: *session_id* lets the new ones replace the old.
    """
    if not history:
        logger.info(
            "Session ended with no messages,"
            " skipping extraction"
        )
        return True
    logger.info("Session ended, triggering extraction")
    result = await run_extraction(history, session_id=session_id)
    return result is not None


def _setup_logging() -> None:
    """Configure the planning-agent logger for the web
    server. Writes to stderr so fly.io captures it."""
    import sys

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    ))
    pa_logger = logging.getLogger("planning-agent")
    pa_logger.addHandler(handler)
    pa_logger.setLevel(logging.INFO)


def main() -> None:
    """Entry point for the planning-agent-web command."""
    import uvicorn

    _setup_logging()
    uvicorn.run(
        "planning_agent.main_web:app",
        host="0.0.0.0",
        port=8080,
        reload=False,
    )
