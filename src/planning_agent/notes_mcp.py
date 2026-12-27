"""The user's planning notes, served to Claude over MCP at ``/mcp``.

The tools are those of ``planning_context.server``, which reads and
writes the same files as the chat here. The notes are private, so
every request needs the key made on the Settings page. Only the key's
hash is kept, in the data directory.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from planning_context.server import server
from planning_context.storage import get_data_dir, read_json, write_json

PATH = "/mcp"


def _key_path() -> Path:
    """The key's file, in a folder the data directory's git history
    leaves out, so that restoring old notes cannot bring back a key
    that was turned off."""
    folder = get_data_dir() / "mcp"
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    return folder / "key.json"


def _digest(key: str) -> str:
    # The key is 32 random bytes, so a plain hash cannot be guessed.
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _stored() -> dict[str, str]:
    """The key's record; empty, as if there were no key, when the
    file is missing or damaged."""
    try:
        data = read_json(_key_path())
    except UnicodeDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)}


def create_key() -> str:
    """Make a new key in place of the old one. This is the only time
    it can be read."""
    key = secrets.token_urlsafe(32)
    write_json(
        _key_path(),
        {
            "sha256": _digest(key),
            "created": datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            ),
        },
    )
    return key


def remove_key() -> None:
    _key_path().unlink(missing_ok=True)


def key_created() -> str | None:
    """When the key in use was made; None when there is none."""
    return _stored().get("created")


def key_matches(authorization: str) -> bool:
    expected = _stored().get("sha256")
    scheme, _, key = authorization.partition(" ")
    if not expected or scheme.lower() != "bearer":
        return False
    return secrets.compare_digest(_digest(key.strip()), expected)


class NotesMcp:
    """The MCP server behind its key. FastMCP's app needs its own
    lifespan running, and serves one run only, so a new one is made
    each time the web app starts."""

    def __init__(self) -> None:
        self._app: ASGIApp | None = None

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        app = server.http_app(
            path=PATH,
            stateless_http=True,
            json_response=True,
            # The key guards every request; there is no cookie that a
            # page elsewhere could make a browser send.
            host_origin_protection=False,
        )
        async with app.router.lifespan_context(app):
            self._app = app
            try:
                yield
            finally:
                self._app = None

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        header = Request(scope).headers.get("authorization", "")
        if not key_matches(header):
            refusal = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await refusal(scope, receive, send)
            return
        if self._app is None:
            raise RuntimeError("the MCP server has not started")
        await self._app(scope, receive, send)


notes_mcp = NotesMcp()
