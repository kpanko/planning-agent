"""A web chat that outlives its connection.

A phone drops the page's WebSocket whenever its screen turns off or
the user switches apps. The conversation, a running turn and any
unanswered approval prompt therefore belong to a ``ChatSession``,
which a new connection picks up again. Each session is also written
to the data directory, because the Fly machine stops when nobody is
connected.

There is one session per planning mode: the app has one user.
"""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
import uuid
from collections import deque
from collections.abc import AsyncIterable, Awaitable, Callable, Coroutine
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from fastapi import WebSocket
from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    PartStartEvent,
    ToolCallPart,
    ToolReturnPart,
)

from planning_context.storage import get_data_dir

from .agent import ConfirmFn, DebugFn
from .chat_model import VisibleText
from .config import USER_TZ
from .context import PlanningContext

logger = logging.getLogger("planning-agent")

# How long a dropped connection may stay away before the session's
# notes are written. A return after that carries on all the same.
GRACE_SECONDS = 60.0

# A session ends with its day, but not under someone who is still
# at it around midnight.
_MIN_IDLE = timedelta(hours=3)

# After a pause this long the model is told the time again.
_LONG_PAUSE = timedelta(minutes=30)

# The close code a page gets when another one takes its session.
TAKEN_OVER = 4001

INTERRUPTED = (
    "The app restarted before this call finished, so it may or may"
    " not have happened, and the user may not have answered its"
    " approval prompt. Check the current state before you try it"
    " again."
)

BuildCtxFn = Callable[[], PlanningContext]
CreateAgentFn = Callable[
    [ConfirmFn, DebugFn], Agent[PlanningContext, str]
]
# Writes a session's notes from its messages and id; says whether
# that worked.
FinishFn = Callable[[list[Any], str], Awaitable[bool]]

_sessions: dict[str, ChatSession] = {}
# Notes are written to files all sessions share, one at a time.
_notes_lock = asyncio.Lock()
# Keeps tasks nobody waits for from being garbage collected.
_background: set[asyncio.Task[None]] = set()


def _now() -> datetime:
    return datetime.now(ZoneInfo(USER_TZ))


@dataclass
class _Confirm:
    answer: asyncio.Future[bool]
    message: dict[str, Any]


class ChatSession:
    """One conversation: its messages, the turn being worked on and
    the page that shows it, if one is connected."""

    def __init__(
        self,
        mode: str,
        ctx: PlanningContext,
        create_agent: CreateAgentFn,
        finish: FinishFn | None,
    ) -> None:
        self.id = str(uuid.uuid4())
        self.mode = mode
        self.ctx = ctx
        # What the page shows: {"role": user|agent|error, "text"}.
        self.log: list[dict[str, str]] = []
        self.history: list[ModelMessage] = []
        self.last_active = _now()
        # How many of the messages the saved notes cover.
        self.noted = 0
        self.debug_enabled = False

        self._agent = create_agent(self._confirm, self._debug)
        self._finish = finish
        self._ws: WebSocket | None = None
        # Holds the log and what the page was sent in step.
        self._lock = asyncio.Lock()
        self._streaming = False
        self._confirms: dict[str, _Confirm] = {}
        # The prompts of turns still to come; None carries on with
        # the messages as they are.
        self._prompts: deque[str | None] = deque()
        self._prompted = asyncio.Event()
        self._in_turn = False
        self._turn_prompt: str | None = None
        self._turn_messages: list[ModelMessage] = []
        self._runner: asyncio.Task[None] | None = None
        self._grace: asyncio.Task[None] | None = None
        self._closed = False

    # -- The page ----------------------------------------------

    @property
    def busy(self) -> bool:
        return self._in_turn or bool(self._prompts)

    async def attach(self, ws: WebSocket) -> None:
        """Show the session on *ws*, in place of any other page."""
        if self._grace is not None:
            self._grace.cancel()
            self._grace = None
        if self._runner is None:
            self._runner = asyncio.create_task(self._run())
        async with self._lock:
            old, self._ws = self._ws, ws
            if self.log:
                await ws.send_json({
                    "type": "restore",
                    "log": self.log,
                    "streaming": self._streaming,
                    "busy": self.busy,
                    "confirms": [
                        c.message for c in self._confirms.values()
                    ],
                })
            await ws.send_json({
                "type": "debug_state",
                "enabled": self.debug_enabled,
            })
        if old is not None:
            _in_background(_close(old))

    def detach(self, ws: WebSocket) -> None:
        """*ws* is gone. A running turn goes on, and an approval
        prompt keeps waiting."""
        if self._ws is not ws:
            return
        self._ws = None
        if not self._closed:
            self._grace = asyncio.create_task(self._wind_down())

    async def _send(self, message: dict[str, Any]) -> None:
        """Send to the page, if there is one. Call with the lock
        held."""
        if self._ws is None:
            return
        try:
            await self._ws.send_json(message)
        except Exception:
            # The receiving side notices the lost page and detaches.
            logger.debug("Page is gone; message not sent")

    def _show(self, role: str, text: str) -> None:
        """Add *text* to the log. Agent text continues its bubble."""
        if role == "agent" and self._streaming:
            self.log[-1]["text"] += text
            return
        self.log.append({"role": role, "text": text})
        self._streaming = role == "agent"

    # -- What the user sends -----------------------------------

    async def say(self, text: str, message_id: str = "") -> None:
        """Queue a message. The page knows it by *message_id* when
        it asks whether the message arrived."""
        prompt = text
        if self.history and _now() - self.last_active > _LONG_PAUSE:
            prompt = (
                f"[It is now {_now():%A, %B %d, %I:%M %p}. Tasks and"
                " calendar may have changed since you last looked.]"
                f"\n\n{text}"
            )
        self.last_active = _now()
        async with self._lock:
            self._show("user", text)
            self.log[-1]["id"] = message_id
        self._ask(prompt)
        self.save()

    def _ask(self, prompt: str | None) -> None:
        self._prompts.append(prompt)
        self._prompted.set()

    def answer(self, confirm_id: str, approved: bool) -> None:
        confirm = self._confirms.pop(confirm_id, None)
        if confirm and not confirm.answer.done():
            confirm.answer.set_result(approved)

    # -- What the agent calls ----------------------------------

    async def _confirm(self, name: str, detail: str = "") -> bool:
        """Ask the user, however long the answer takes."""
        cid = str(uuid.uuid4())
        message = {
            "type": "confirm",
            "id": cid,
            "tool": name,
            "detail": detail,
        }
        answer = asyncio.get_running_loop().create_future()
        async with self._lock:
            self._confirms[cid] = _Confirm(answer, message)
            self._streaming = False
            await self._send(message)
        self.save()
        try:
            return await answer
        finally:
            self._confirms.pop(cid, None)

    async def _debug(self, event: str, data: dict[str, Any]) -> None:
        if not self.debug_enabled:
            return
        async with self._lock:
            await self._send(
                {"type": "debug", "event": event, **data}
            )

    # -- Turns -------------------------------------------------

    async def _run(self) -> None:
        while True:
            while not self._prompts:
                self._prompted.clear()
                await self._prompted.wait()
            prompt = self._prompts.popleft()
            self._in_turn = True
            self._turn_prompt = prompt
            try:
                await self._turn(prompt)
            finally:
                self._in_turn = False
                self._turn_messages = []

    async def _turn(self, prompt: str | None) -> None:
        end: dict[str, Any]
        with capture_run_messages() as messages:
            self._turn_messages = messages
            self.save()
            try:
                result = await self._agent.run(
                    prompt,
                    deps=self.ctx,
                    message_history=self.history,
                    event_stream_handler=self._stream,
                )
                self.history = result.all_messages()
                end = {"type": "message_done"}
            except Exception as exc:
                logger.exception("agent.run failed")
                await self._debug(
                    "exception",
                    {"traceback": traceback.format_exc()},
                )
                end = {
                    "type": "error",
                    "content": f"{type(exc).__name__}: {exc}",
                }
        self.last_active = _now()
        async with self._lock:
            if end["type"] == "error":
                self._show("error", end["content"])
            self._streaming = False
            self._in_turn = False
            self._turn_messages = []
            # Saved first: what the page is told is done stays done.
            self.save()
            await self._send(end)

    async def _stream(
        self, _run_ctx: Any, events: AsyncIterable[Any],
    ) -> None:
        visible = VisibleText()
        async for event in events:
            if isinstance(event, PartStartEvent) and isinstance(
                event.part, ToolCallPart
            ):
                async with self._lock:
                    self._streaming = False
                    await self._send({"type": "tool_start"})
            elif text := visible.feed(event):
                async with self._lock:
                    self._show("agent", text)
                    await self._send(
                        {"type": "chunk", "content": text}
                    )

    # -- The end -----------------------------------------------

    def expired(self) -> bool:
        now = _now()
        return (
            self.last_active.date() < now.date()
            and now - self.last_active > _MIN_IDLE
        )

    async def _wind_down(self) -> None:
        """Write the notes once the page has stayed away."""
        await asyncio.sleep(GRACE_SECONDS)
        while self.busy and not self._confirms:
            await asyncio.sleep(1)
        # From here on a returning page must not cancel this.
        self._grace = None
        await self._write_notes()

    async def _write_notes(self) -> None:
        if self._finish is None:
            return
        async with _notes_lock:
            count = len(self.history)
            if count <= self.noted:
                return
            if await self._finish(list(self.history), self.id):
                self.noted = count
                if not self._closed:
                    self.save()

    def discard(self) -> None:
        """End the session for good, to make room for a new one."""
        self._closed = True
        for task in (self._runner, self._grace):
            if task is not None:
                task.cancel()
        _path(self.mode).unlink(missing_ok=True)
        ws, self._ws = self._ws, None
        if ws is not None:
            _in_background(_close(ws))
        _in_background(self._write_notes())

    # -- On disk -----------------------------------------------

    def save(self) -> None:
        """Write the session to disk. Losing the copy must not stop
        the chat, so a failure is only logged."""
        if self._closed:
            return
        try:
            turn: dict[str, Any] | None = None
            if self._in_turn:
                turn = {
                    "prompt": self._turn_prompt,
                    "messages": _dump(self._turn_messages),
                }
            text = json.dumps({
                "id": self.id,
                "ctx": asdict(self.ctx),
                "log": self.log,
                "history": _dump(self.history),
                "last_active": self.last_active.isoformat(),
                "noted": self.noted,
                "turn": turn,
                "prompts": list(self._prompts),
            })
            path = _path(self.mode)
            new = path.with_suffix(".new")
            new.write_text(text, encoding="utf-8")
            new.replace(path)
        except Exception:
            logger.warning("Chat session not saved", exc_info=True)

    def _restore(self, data: dict[str, Any]) -> None:
        self.id = str(data["id"])
        self.log = data["log"]
        self.history = _load(data["history"])
        self.last_active = datetime.fromisoformat(
            data["last_active"]
        )
        self.noted = int(data["noted"])
        turn = cast(dict[str, Any] | None, data["turn"])
        if turn is not None:
            messages = _load(turn["messages"])
            if len(messages) <= len(self.history):
                # Stopped before the model answered: ask again.
                self._ask(turn["prompt"])
            else:
                self.history = _close_open_calls(messages)
                if isinstance(self.history[-1], ModelRequest):
                    self._ask(None)
        for prompt in data["prompts"]:
            self._ask(prompt)


def _close_open_calls(
    messages: list[ModelMessage],
) -> list[ModelMessage]:
    """Answer the tool calls a restart cut off, so that the model
    can go on without any of them running twice."""
    last = messages[-1]
    if not isinstance(last, ModelResponse) or not last.tool_calls:
        return messages
    return [
        *messages,
        ModelRequest(parts=[
            ToolReturnPart(
                tool_name=call.tool_name,
                content=INTERRUPTED,
                tool_call_id=call.tool_call_id,
            )
            for call in last.tool_calls
        ]),
    ]


def _dump(messages: list[ModelMessage]) -> Any:
    return ModelMessagesTypeAdapter.dump_python(
        messages, mode="json",
    )


def _load(data: Any) -> list[ModelMessage]:
    return ModelMessagesTypeAdapter.validate_python(data)


def _in_background(work: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(work)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _close(ws: WebSocket) -> None:
    """Close a page's connection. A phone that is gone never answers
    the goodbye, so the page that replaces it must not wait for
    this."""
    try:
        await ws.close(code=TAKEN_OVER)
    except Exception:
        logger.debug("Old page was already gone")


def _path(mode: str) -> Path:
    """The session's file, in a folder the data directory's git
    history leaves out: it holds whole conversations."""
    folder = get_data_dir() / "sessions"
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    return folder / f"{mode}.json"


def _from_disk(
    mode: str,
    create_agent: CreateAgentFn,
    finish: FinishFn | None,
) -> ChatSession | None:
    try:
        path = _path(mode)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        session = ChatSession(
            mode,
            PlanningContext(**data["ctx"]),
            create_agent,
            finish,
        )
        session._restore(data)  # pyright: ignore[reportPrivateUsage]
        return session
    except Exception:
        logger.warning("Saved chat not readable", exc_info=True)
        return None


def open_session(
    mode: str,
    *,
    start_new: bool,
    build_ctx: BuildCtxFn,
    create_agent: CreateAgentFn,
    finish: FinishFn | None,
) -> ChatSession:
    """The mode's session to go on with, or a new one if the user
    asks for it, nothing was said yet or the old one's day is over.

    Must not wait for anything on the way: two pages can connect at
    once."""
    session = _sessions.get(mode) or _from_disk(
        mode, create_agent, finish,
    )
    if session is not None:
        if session.log and not start_new and not session.expired():
            _sessions[mode] = session
            return session
        _sessions.pop(mode, None)
        session.discard()
    session = ChatSession(mode, build_ctx(), create_agent, finish)
    _sessions[mode] = session
    return session
