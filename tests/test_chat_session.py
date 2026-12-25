"""A chat session survives the loss of its page and of the app."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    FunctionModel,
)

from planning_agent import chat_session
from planning_agent.agent import ConfirmFn, DebugFn
from planning_agent.chat_session import ChatSession, open_session
from planning_agent.context import PlanningContext
from planning_context import conversations

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _own_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("PLANNING_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chat_session, "_sessions", {})
    monkeypatch.setattr(chat_session, "_notes_lock", asyncio.Lock())
    monkeypatch.setattr(chat_session, "GRACE_SECONDS", 0.01)


def _context() -> PlanningContext:
    return PlanningContext(
        is_lazy=False,
        values_doc="",
        recent_conversations=[],
        todoist_snapshot="",
        calendar_snapshot="",
        current_datetime="",
        day_type="work",
        inbox_project="",
        n_overdue=0,
        n_upcoming=0,
        n_conversations=0,
        fuzzy_due_soon="",
    )


class Page:
    """The page's end of a connection."""

    def __init__(self) -> None:
        self.got: list[dict[str, Any]] = []
        self.closed: int | None = None

    async def send_json(self, data: dict[str, Any]) -> None:
        self.got.append(data)

    async def close(self, code: int = 1000) -> None:
        self.closed = code

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [m for m in self.got if m["type"] == kind]

    async def wait(self, kind: str) -> dict[str, Any]:
        async with asyncio.timeout(5):
            while not self.of(kind):
                await asyncio.sleep(0.005)
        return self.of(kind)[-1]


class World:
    """An agent whose one tool asks first, and what became of it."""

    def __init__(self) -> None:
        self.moved: list[str] = []
        self.requests: list[list[ModelMessage]] = []
        self.finished: list[tuple[int, str]] = []
        self.finish_works = True

    def create_agent(
        self, confirm: ConfirmFn, debug: DebugFn,
    ) -> Agent[PlanningContext, str]:
        async def reply(
            messages: list[ModelMessage], info: AgentInfo,
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            self.requests.append(list(messages))
            part = messages[-1].parts[-1]
            if isinstance(part, ToolReturnPart):
                yield f"Tool said: {part.content}"
            elif (
                isinstance(part, UserPromptPart)
                and "move" in str(part.content)
            ):
                yield "I suggest moving it."
                yield {0: DeltaToolCall(
                    name="move", json_args='{"task": "Rake leaves"}',
                    tool_call_id="call-1",
                )}
            else:
                yield "Here is "
                yield "a plan."

        agent: Agent[PlanningContext, str] = Agent(
            FunctionModel(stream_function=reply),
            system_prompt="Plan.",
            deps_type=PlanningContext,
        )

        @agent.tool_plain
        async def move(task: str) -> str:  # pyright: ignore[reportUnusedFunction]
            if not await confirm("move", task):
                return "Cancelled by user."
            self.moved.append(task)
            return "Moved."

        return agent

    async def finish(self, history: list[Any], sid: str) -> bool:
        self.finished.append((len(history), sid))
        return self.finish_works

    async def open(self, start_new: bool = False) -> ChatSession:
        return open_session(
            "week",
            start_new=start_new,
            build_ctx=_context,
            create_agent=self.create_agent,
            finish=self.finish,
        )


async def _connect(session: ChatSession) -> Page:
    page = Page()
    await session.attach(page)  # type: ignore[arg-type]
    return page


def _drop(session: ChatSession, page: Page) -> None:
    session.detach(page)  # type: ignore[arg-type]


def _restart_app() -> None:
    """The machine stopped: only the file is left."""
    for session in chat_session._sessions.values():
        session._closed = True
        for task in (session._runner, session._grace):
            if task:
                task.cancel()
    chat_session._sessions.clear()


async def test_new_page_is_not_sent_an_empty_chat():
    page = await _connect(await World().open())
    assert [m["type"] for m in page.got] == ["debug_state"]


async def test_returning_page_gets_the_chat_back():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan my week", "m1")
    await page.wait("message_done")
    _drop(session, page)

    again = await world.open()
    assert again is session
    page = await _connect(again)
    assert page.got[0] == {
        "type": "restore",
        "log": [
            {"role": "user", "text": "Plan my week", "id": "m1"},
            {"role": "agent", "text": "Here is a plan."},
        ],
        "streaming": False,
        "busy": False,
        "confirms": [],
    }
    await again.say("Go on")
    await page.wait("message_done")
    # The model still has the first exchange.
    assert len(world.requests[-1]) == 3


async def test_a_question_waits_for_the_page_to_come_back():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("move it")
    asked = await page.wait("confirm")
    _drop(session, page)
    await asyncio.sleep(0.05)
    assert world.moved == []

    page = await _connect(await world.open())
    assert page.got[0]["confirms"] == [asked]
    assert page.got[0]["busy"]
    session.answer(asked["id"], True)
    await page.wait("message_done")
    assert world.moved == ["Rake leaves"]
    assert session.log[-1]["text"] == "Tool said: Moved."


async def test_a_turn_finishes_without_a_page():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan")
    _drop(session, page)
    async with asyncio.timeout(5):
        while not session.history:
            await asyncio.sleep(0.005)
    page = await _connect(session)
    assert page.got[0]["log"][-1]["text"] == "Here is a plan."


async def test_the_chat_survives_a_restart():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan")
    await page.wait("message_done")
    await asyncio.sleep(0.02)
    _restart_app()

    again = await world.open()
    assert again is not session
    assert again.id == session.id
    assert again.history == session.history
    page = await _connect(again)
    assert not page.got[0]["busy"]
    assert len(page.got[0]["log"]) == 2


async def test_a_restart_never_runs_the_waiting_call_by_itself():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("move it")
    await page.wait("confirm")
    _restart_app()

    again = await world.open()
    page = await _connect(again)
    await page.wait("message_done")
    assert world.moved == []
    # The model hears that the call is open, and goes on from there.
    last = world.requests[-1][-1]
    assert isinstance(last, ModelRequest)
    part = last.parts[-1]
    assert isinstance(part, ToolReturnPart)
    assert part.tool_call_id == "call-1"
    assert part.content == chat_session.INTERRUPTED
    assert not again.busy


async def test_a_restart_before_the_answer_asks_the_model_again():
    world = World()
    session = await world.open()
    session.log.append({"role": "user", "text": "Plan"})
    session._in_turn = True
    session._turn_prompt = "Plan"
    session.save()
    _restart_app()

    page = await _connect(await world.open())
    await page.wait("message_done")
    part = world.requests[-1][-1].parts[-1]
    assert isinstance(part, UserPromptPart)
    assert part.content == "Plan"


async def test_a_message_sent_during_a_turn_survives_a_restart():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("move it")
    await page.wait("confirm")
    await session.say("And then plan")
    _restart_app()

    again = await world.open()
    page = await _connect(again)
    async with asyncio.timeout(5):
        while len(page.of("message_done")) < 2:
            await asyncio.sleep(0.005)
    part = world.requests[-1][-1].parts[-1]
    assert isinstance(part, UserPromptPart)
    assert part.content == "And then plan"


async def test_a_new_page_does_not_wait_for_a_dead_one():
    class DeadPage(Page):
        async def close(self, code: int = 1000) -> None:
            await asyncio.sleep(3600)

    session = await World().open()
    await session.attach(DeadPage())  # type: ignore[arg-type]
    async with asyncio.timeout(1):
        await _connect(session)


async def test_an_idle_page_does_not_keep_yesterday_alive(
    monkeypatch: pytest.MonkeyPatch,
):
    session = await World().open()
    page = await _connect(session)
    now = chat_session._now() + timedelta(days=1)
    monkeypatch.setattr(chat_session, "_now", lambda: now)
    _drop(session, page)
    assert session.expired()


async def test_a_damaged_file_starts_a_new_chat(tmp_path: Path):
    path = chat_session._path("week")
    path.write_text("{", encoding="utf-8")
    session = await World().open()
    assert session.log == []


async def test_saved_chats_stay_out_of_the_data_history(
    tmp_path: Path,
):
    session = await World().open()
    session.save()
    folder = tmp_path / "sessions"
    assert (folder / "week.json").exists()
    assert (folder / ".gitignore").read_text() == "*\n"


async def test_another_page_takes_over():
    session = await World().open()
    first = await _connect(session)
    second = await _connect(session)
    await asyncio.sleep(0)
    assert first.closed == chat_session.TAKEN_OVER
    # The first page's disconnect does not detach the second.
    _drop(session, first)
    await session.say("Plan")
    await second.wait("message_done")
    assert not first.of("message_done")


async def test_starting_over():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan")
    await page.wait("message_done")

    new = await world.open(start_new=True)
    assert new is not session
    assert new.log == []
    await asyncio.sleep(0.05)
    assert page.closed == chat_session.TAKEN_OVER
    assert world.finished == [(2, session.id)]


async def test_yesterdays_chat_is_over_but_not_around_midnight(
    monkeypatch: pytest.MonkeyPatch,
):
    session = await World().open()
    start = chat_session._now().replace(hour=23, minute=50)
    session.last_active = start
    now = start
    monkeypatch.setattr(chat_session, "_now", lambda: now)
    assert not session.expired()
    now = start + timedelta(minutes=20)
    assert not session.expired()
    now = start + timedelta(hours=8)
    assert session.expired()


async def test_notes_are_written_once_the_page_stays_away():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan")
    await page.wait("message_done")
    assert world.finished == []

    _drop(session, page)
    await asyncio.sleep(0.05)
    assert world.finished == [(2, session.id)]
    # Nothing new was said: they are not written again.
    page = await _connect(session)
    _drop(session, page)
    await asyncio.sleep(0.05)
    assert len(world.finished) == 1
    # Something was: they are, under the same id.
    page = await _connect(session)
    await session.say("More")
    await page.wait("message_done")
    _drop(session, page)
    await asyncio.sleep(0.05)
    assert world.finished[1:] == [(4, session.id)]


async def test_notes_of_two_sessions_are_written_one_at_a_time():
    world = World()
    running = 0

    async def slow(history: list[Any], sid: str) -> bool:
        nonlocal running
        running += 1
        assert running == 1
        await asyncio.sleep(0.03)
        running -= 1
        return await World.finish(world, history, sid)

    world.finish = slow  # type: ignore[method-assign]
    for _ in range(2):
        session = await world.open(start_new=True)
        page = await _connect(session)
        await session.say("Plan")
        await page.wait("message_done")
    await world.open(start_new=True)
    await asyncio.sleep(0.15)
    assert len(world.finished) == 2


async def test_failed_notes_are_tried_again():
    world = World()
    world.finish_works = False
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan")
    await page.wait("message_done")
    for _ in range(2):
        _drop(session, page)
        await asyncio.sleep(0.05)
        page = await _connect(session)
    assert len(world.finished) == 2


async def test_the_model_hears_the_time_after_a_long_pause():
    world = World()
    session = await world.open()
    page = await _connect(session)
    await session.say("Plan")
    await page.wait("message_done")
    session.last_active -= timedelta(hours=1)
    page.got.clear()
    await session.say("Go on")
    await page.wait("message_done")
    part = world.requests[-1][-1].parts[-1]
    assert isinstance(part, UserPromptPart)
    assert str(part.content).startswith("[It is now ")
    assert session.log[-2]["text"] == "Go on"


def test_a_sessions_summary_is_replaced_not_added(
    tmp_path: Path,
):
    conversations.save_summary("other")
    conversations.save_summary("first", "s1")
    # Filed days ago, with newer days since.
    folder = tmp_path / "conversations"
    (path,) = folder.glob("*.json")
    path = path.rename(folder / "2020-01-01.json")
    for day in ("2020-01-02", "2020-01-03", "2020-01-04"):
        (folder / f"{day}.json").write_text(
            f'{{"date": "{day}", "entries": []}}'
        )
    conversations.save_summary("second", "s1")
    assert "second" in path.read_text()
    assert "first" not in path.read_text()
    assert len(list(folder.glob("*.json"))) == 4
